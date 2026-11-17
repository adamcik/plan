"""Offline reconciliation with one transaction and explicit deletion limits.

Lecture matching deliberately uses the existing recurring-lecture heuristic,
not unproven NTNU activity identities. If matching would remove a lecture with
user exclusions, reject the entire import instead of losing that preference.
"""

import copy
import datetime
import html
import logging
import math
from collections import Counter

from django.conf import settings
from django.db import OperationalError, connection, transaction
from django.utils import timezone
from django.utils.module_loading import import_string

from plan.common.models import Course, Lecture, Semester, Subscription
from plan.common.snapshot import bump_semester_freshness
from plan.scrape import base, capture, records, snapshot, utils
from plan.scrape.models import SnapshotImportRun


class SnapshotImportError(ValueError):
    pass


def load_for_import(path, *, dry_run=False):
    try:
        return capture.load_snapshot(path)
    except snapshot.SnapshotValidationError as error:
        if not dry_run and error.manifest is not None:
            _audit_run(
                error.manifest,
                "",
                status=SnapshotImportRun.Status.FAILED,
                error=f"verification: {error}",
                finished_at=timezone.now(),
            )
        raise


def import_snapshot(
    artifact: snapshot.Snapshot, *, create=False, dry_run=False, max_delete_percent=10
):
    manifest = artifact.manifest
    content_hash = artifact.content_digest
    run = None if dry_run else _audit_run(manifest, content_hash)
    stage = "decoding"
    try:
        decoded = _decode_snapshot(artifact)
        stage = "reconciliation"
        return _import_snapshot(
            manifest,
            decoded,
            create=create,
            dry_run=dry_run,
            max_delete_percent=max_delete_percent,
            run=run,
            content_hash=content_hash,
        )
    except Exception as error:
        if run is not None:
            SnapshotImportRun.objects.filter(pk=run.pk).update(
                status=SnapshotImportRun.Status.FAILED,
                error=f"{stage}: {error}",
                finished_at=timezone.now(),
            )

        raise


def _audit_run(
    manifest, content_hash, *, status=SnapshotImportRun.Status.RUNNING, **outcome
):
    return SnapshotImportRun.objects.create(
        snapshot_id=manifest.snapshot_id,
        content_sha256=content_hash,
        source_name=manifest.source.name,
        source_format_version=manifest.source.format_version,
        year=manifest.semester.year,
        type=manifest.semester.type,
        schema_version=manifest.schema_version,
        captured_at=manifest.started_at,
        status=status,
        **outcome,
    )


def _import_snapshot(
    manifest, decoded, *, create, dry_run, max_delete_percent, run, content_hash
):
    if not math.isfinite(max_delete_percent) or not 0 <= max_delete_percent <= 100:
        raise SnapshotImportError("max-delete-percent must be between 0 and 100")

    data = decoded.model_dump(mode="json")
    sections = {
        name: {"status": "complete", "records": data[name]}
        for name in ("courses", "lectures", "examinations")
    }

    with transaction.atomic():
        semester_data = decoded.semester.model_dump()
        if create:
            Semester.objects.get_or_create(**semester_data)

        try:
            semester = Semester.objects.select_for_update().get(**semester_data)
        except Semester.DoesNotExist as error:
            raise SnapshotImportError(
                "semester does not exist; pass --create"
            ) from error

        previous = SnapshotImportRun.objects.filter(
            **semester_data, status=SnapshotImportRun.Status.SUCCEEDED
        )
        latest = previous.order_by("-captured_at").first()
        if latest is not None and manifest.started_at < latest.captured_at:
            raise SnapshotImportError(
                "snapshot is older than the latest successful import"
            )

        if (
            SnapshotImportRun.objects.filter(
                snapshot_id=manifest.snapshot_id,
                status=SnapshotImportRun.Status.SUCCEEDED,
            )
            .exclude(content_sha256=content_hash)
            .exists()
        ):
            raise SnapshotImportError(
                "snapshot ID was already imported with different content"
            )

        importers = [_Courses(semester, sections["courses"], max_delete_percent)]
        changed = importers[0].run()

        course_ids = [
            Course.objects.get(
                semester=semester, code=record["code"], version=record["version"]
            ).pk
            for record in sections["courses"]["records"]
        ]
        unavailable = {
            (course.code, course.version)
            for course in decoded.unavailable_lecture_courses
        }
        lecture_course_ids = [
            course_id
            for course_id, record in zip(
                course_ids, sections["courses"]["records"], strict=True
            )
            if (record["code"], record["version"]) not in unavailable
        ]
        # Include children of retiring courses in both original counts and
        # deletion plans. Otherwise a course cascade bypasses both event limits.
        retiring = importers[0].pending_deletions
        importers.extend(
            [
                _Lectures(
                    semester,
                    sections["lectures"],
                    max_delete_percent,
                    lecture_course_ids + retiring,
                ),
                _Examinations(
                    semester,
                    sections["examinations"],
                    max_delete_percent,
                    course_ids + retiring,
                ),
            ]
        )
        for importer in importers[1:]:
            changed = importer.run() or changed

        _protect_preferences(
            importers[0].pending_deletions, importers[1].pending_deletions
        )
        for importer in reversed(importers):
            importer.apply_deletions()

        if changed and not dry_run:
            bump_semester_freshness(semester)

        if dry_run:
            transaction.set_rollback(True)

        stats = {
            type(importer).__name__.lstrip("_").lower(): dict(importer.stats)
            for importer in importers
        }
        observed = {(row.course.code, row.course.version) for row in decoded.lectures}
        stats["lectures"].update(
            available_courses=len(lecture_course_ids),
            empty_courses=len(lecture_course_ids) - len(observed),
            unavailable_course_count=len(decoded.unavailable_lecture_courses),
            unavailable_by_reason=dict(
                Counter(course.reason for course in decoded.unavailable_lecture_courses)
            ),
            unavailable_courses=[
                course.model_dump() for course in decoded.unavailable_lecture_courses
            ],
        )

        if run is not None:
            SnapshotImportRun.objects.filter(pk=run.pk).update(
                status=SnapshotImportRun.Status.SUCCEEDED,
                diff=stats,
                finished_at=timezone.now(),
            )

        return stats


def _protect_preferences(course_ids, lecture_ids):
    if not course_ids and not lecture_ids:
        return

    # Fence only the final deletion phase, not the long reconciliation. Waiting
    # on an in-flight edit risks deadlocking against rows the importer updated;
    # fail fast instead. Recheck after acquiring the fence to see committed edits.
    tables = (Subscription._meta.db_table, Subscription.exclude.through._meta.db_table)
    names = ", ".join(connection.ops.quote_name(table) for table in sorted(tables))
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"LOCK TABLE {names} IN SHARE ROW EXCLUSIVE MODE NOWAIT")
    except OperationalError as error:
        if getattr(error.__cause__, "pgcode", None) == "55P03":
            raise SnapshotImportError(
                "preferences are being edited; retry import"
            ) from error
        raise

    if (
        Course.objects.filter(pk__in=course_ids, subscription__isnull=False).exists()
        or Lecture.objects.filter(
            pk__in=lecture_ids, excluded_from__isnull=False
        ).exists()
    ):
        raise SnapshotImportError(
            "user preferences changed during import; retry after reviewing deletions"
        )


def _decode_snapshot(artifact: snapshot.Snapshot) -> records.SemesterRecords:
    if artifact.manifest.status != snapshot.RunStatus.COMPLETE:
        raise SnapshotImportError("snapshot acquisition is not complete")

    registry = getattr(settings, "TIMETABLE_SNAPSHOT_DECODERS", {})
    name = artifact.manifest.source.name
    if name not in registry:
        raise SnapshotImportError(f"no offline decoder registered for source: {name}")

    try:
        decoded = import_string(registry[name])().decode(artifact)
        if (
            not isinstance(decoded, records.SemesterRecords)
            or decoded.semester != artifact.manifest.semester
        ):
            raise ValueError("decoder returned records for a different semester")

        return decoded
    except (ValueError, TypeError, KeyError, ImportError, AttributeError) as error:
        raise SnapshotImportError(f"cannot decode source snapshot: {error}") from error


class _GuardedImport:
    def __init__(self, semester, section, max_delete_percent):
        super().__init__(semester)
        self.section = section
        self.max_delete_percent = max_delete_percent
        self.pending_deletions = []

    def log_stats(self):
        self.stats["final"] = self.queryset().count() - self.stats["deleted"]
        logging.getLogger(__name__).info("Snapshot import diff: %s", self.stats)

    def delete(self, queryset):
        self.pending_deletions = list(queryset.values_list("pk", flat=True))
        count = len(self.pending_deletions)
        initial = self.stats["initial"]
        if count and (not initial or count * 100 > initial * self.max_delete_percent):
            raise SnapshotImportError(
                f"{type(self).__name__.lstrip('_')}: deletion of {count}/{initial} exceeds max-delete-percent={self.max_delete_percent}"
            )

        self.stats["deleted"] = count

    def apply_deletions(self):
        if self.pending_deletions:
            self.queryset().filter(pk__in=self.pending_deletions).delete()

    def prepare_delete(self):
        if self.section["status"] != "complete":
            return self.queryset().none()

        return super().prepare_delete()


class _Courses(_GuardedImport, base.CourseScraper):
    extra_fields = (*base.CourseScraper.extra_fields, "syllabus")

    def scrape(self):
        for record in copy.deepcopy(self.section["records"]):
            if record.get("syllabus") is None:
                record.pop("syllabus", None)
            yield record

    def prepare_delete(self):
        return super().prepare_delete().filter(subscription__isnull=True)


class _CourseRelatedImport(_GuardedImport):
    def __init__(self, semester, section, max_delete_percent, course_ids):
        super().__init__(semester, section, max_delete_percent)
        self.course_ids = course_ids

    def queryset(self):
        # Retained selected courses absent from the source are outside the
        # authoritative import scope, including their lectures and examinations.
        queryset = super().queryset()
        return queryset.filter(course_id__in=self.course_ids)

    def scrape(self):
        for record in copy.deepcopy(self.section["records"]):
            reference = record.pop("course")
            course = Course.objects.get(semester=self.semester, **reference)
            record["course"] = course
            yield self.convert(record)

    def convert(self, record):
        return record


class _Lectures(_CourseRelatedImport, base.LectureScraper):
    def save(self, data, kwargs):
        lecture, created = super().save(data, kwargs)
        if created or not lecture.excluded_from.exists():
            return lecture, created

        # The legacy heuristic can match on room alone. An exclusion must
        # stay attached to the same teaching group, even with a 100% limit.
        if (
            (lecture.title or None) != (data["title"] or None)
            or set(lecture.groups.all()) != set(data["groups"])
            or set(lecture.weeks.values_list("number", flat=True)) != set(data["weeks"])
            or set(lecture.rooms.all()) != set(data["rooms"])
            or not set(lecture.lecturers.all()).issubset(data["lecturers"])
        ):
            raise SnapshotImportError("ambiguous lecture match with user exclusions")

        return lecture, created

    def convert(self, record):
        record["start"] = datetime.time.fromisoformat(record["start"])
        record["end"] = datetime.time.fromisoformat(record["end"])
        return record

    def room(self, code, name, url):
        if url and "&amp;" in url:
            url = html.unescape(url)

        room = super().room(code, name, url)
        # The legacy helper omits URLs on creation. Set it in the same run so
        # replay is idempotent rather than requiring a second import to converge.
        if utils.valid_url(url) and room.url != url:
            self.update_room(room, {"url": url})

        return room

    def delete(self, queryset):
        if queryset.filter(excluded_from__isnull=False).exists():
            raise SnapshotImportError(
                "import would delete a lecture with user exclusions"
            )

        super().delete(queryset)


class _Examinations(_CourseRelatedImport, base.ExamScraper):
    def convert(self, record):
        record["exam_date"] = datetime.date.fromisoformat(record.pop("date"))
        return record
