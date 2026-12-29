"""Reconcile an offline observation with one semester's operational data.

The roster scopes examinations and lectures independently: an unavailable
timetable preserves lectures without suppressing exam updates. Selected
courses missing from the roster retain their events. Plan deletions before
applying any so course cascades cannot bypass event limits or user choices.
"""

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
    """Decode before locking the semester, then commit success with the data.

    Start the audit outside reconciliation so failures survive rollback. Dry
    runs leave no audit. Capture start establishes freshness: resuming an older
    observation must not let it supersede a newer one.
    """
    manifest = artifact.manifest
    content_hash = artifact.content_digest
    run = None if dry_run else _audit_run(manifest, content_hash)
    stage = "decoding"
    try:
        decoded = _decode_snapshot(artifact)
        stage = "reconciliation"
        return _import_snapshot(
            artifact,
            decoded,
            create=create,
            dry_run=dry_run,
            max_delete_percent=max_delete_percent,
            run=run,
            content_hash=content_hash,
        )
    except Exception as error:
        if run is not None:
            # Cache invalidation may fail after commit. Propagate that error
            # without revoking the committed success or its freshness watermark.
            SnapshotImportRun.objects.filter(
                pk=run.pk, status=SnapshotImportRun.Status.RUNNING
            ).update(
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
    artifact, decoded, *, create, dry_run, max_delete_percent, run, content_hash
):
    manifest = artifact.manifest
    if not math.isfinite(max_delete_percent) or not 0 <= max_delete_percent <= 100:
        raise SnapshotImportError("max-delete-percent must be between 0 and 100")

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

        other_hashes = set(
            SnapshotImportRun.objects.filter(
                snapshot_id=manifest.snapshot_id,
                status=SnapshotImportRun.Status.SUCCEEDED,
            )
            .exclude(content_sha256=content_hash)
            .values_list("content_sha256", flat=True)
        )
        if other_hashes and not other_hashes <= artifact.legacy_digests():
            raise SnapshotImportError(
                "snapshot ID was already imported with different content"
            )

        courses = _Courses(semester, decoded.courses, max_delete_percent)
        changed = courses.run()
        by_identity = {}
        for course in Course.objects.filter(semester=semester):
            key = (course.code, course.version)
            if key in by_identity:
                raise SnapshotImportError(f"ambiguous course identity: {key}")
            by_identity[key] = course
        roster = {row.identity: by_identity[row.identity] for row in decoded.courses}
        unavailable = {
            course.identity for course in decoded.unavailable_lecture_courses
        }
        lecture_course_ids = [
            course.pk for key, course in roster.items() if key not in unavailable
        ]
        # Include children of retiring courses in both original counts and
        # deletion plans. Otherwise a course cascade bypasses both event limits.
        retiring = courses.pending_deletions
        lectures = _Lectures(
            semester,
            decoded.lectures,
            max_delete_percent,
            roster,
            lecture_course_ids + retiring,
        )
        examinations = _Examinations(
            semester,
            decoded.examinations,
            max_delete_percent,
            roster,
            [course.pk for course in roster.values()] + retiring,
        )
        changed = lectures.run() or changed
        changed = examinations.run() or changed

        _protect_preferences(
            retiring, lectures.pending_deletions + lectures.ambiguous_matches
        )
        # Delete children explicitly before their parents can cascade.
        lectures.apply_deletions()
        examinations.apply_deletions()
        courses.apply_deletions()

        if changed and not dry_run:
            bump_semester_freshness(semester)

        if dry_run:
            transaction.set_rollback(True)

        stats = {
            "courses": dict(courses.stats),
            "lectures": dict(lectures.stats),
            "examinations": dict(examinations.stats),
        }
        observed = {row.course.identity for row in decoded.lectures}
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

    # A late exclusion can follow a rematch even when nothing is deleted.
    # Fence only the final check, not the long reconciliation. Waiting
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
            "user preferences changed during import; review deletions and rematches"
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
    """Reuse scraper matching and persistence while deferring deletion.

    Scraper.run marks observed rows by import time, then passes unmatched
    rows to delete(). Keep those IDs until every entity has been checked
    against its original count and the final preference check has passed.
    """

    def __init__(self, semester, rows, max_delete_percent):
        super().__init__(semester)
        self.rows = rows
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


class _Courses(_GuardedImport, base.CourseScraper):
    extra_fields = (*base.CourseScraper.extra_fields, "syllabus")

    def scrape(self):
        for row in self.rows:
            yield row.model_dump(
                exclude={"syllabus"} if row.syllabus is None else set()
            )

    def prepare_delete(self):
        return super().prepare_delete().filter(subscription__isnull=True)


class _CourseRelatedImport(_GuardedImport):
    def __init__(self, semester, rows, max_delete_percent, roster, course_ids):
        super().__init__(semester, rows, max_delete_percent)
        self.roster = roster
        self.course_ids = course_ids

    def queryset(self):
        # Retained selected courses absent from the source are outside the
        # authoritative import scope, including their lectures and examinations.
        queryset = super().queryset()
        return queryset.filter(course_id__in=self.course_ids)

    def scrape(self):
        for row in self.rows:
            record = row.model_dump(exclude={"course"})
            record["course"] = self.roster[row.course.identity]
            yield record


class _Lectures(_CourseRelatedImport, base.LectureScraper):
    """Preserve recurring lecture identities without transferring exclusions.

    Source activities lack a proven stable recurring identity. A heuristic
    match can avoid replacing a row, but room alone can earn a match and
    does not establish that the student meant to exclude the new group.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ambiguous_matches = []

    def update_existing(self, lecture, data, defaults):
        changes = super().update_existing(lecture, data, defaults)
        # Reuse the persistence diff rather than rereading every relation for
        # every lecture. Adding previously unreported staff is not a rematch.
        old_title, new_title = changes.get("title", (None, None))
        old_staff, new_staff = changes.get("lecturers", (set(), set()))
        if (
            (old_title or None) != (new_title or None)
            or {"groups", "weeks", "rooms"}.intersection(changes)
            or old_staff - new_staff
        ):
            if lecture.excluded_from.exists():
                raise SnapshotImportError(
                    "ambiguous lecture match with user exclusions"
                )
            self.ambiguous_matches.append(lecture.pk)

        return changes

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
    def scrape(self):
        for record in super().scrape():
            record["exam_date"] = record.pop("date")
            yield record
