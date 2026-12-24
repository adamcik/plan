import datetime
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pydantic
import pytest
import requests

from django.db import connections, transaction
from django.test import override_settings

from plan.common.models import Course, Exam, Lecture, Semester, Student, Subscription
from plan.scrape import capture, fetch, importing, records, snapshot
from plan.scrape.ntnu import capture as ntnu
from plan.scrape.test_capture import OpaqueCapture
from plan.scrape.test_ntnu_capture import (
    full_snapshot,
    install_source,
    source_course,
    source_schedule,
)

pytestmark = pytest.mark.django_db


def new_capture(monkeypatch, path, **source_options):
    install_source(monkeypatch, **source_options)
    semester = snapshot.Semester(year=2026, type="spring")
    capture.run_capture(ntnu.Capture(semester), semester, path)
    return capture.load_snapshot(path, require_complete=False)


def test_full_offline_normalization_import_and_replay(monkeypatch, tmp_path):
    archived = full_snapshot(monkeypatch, tmp_path)

    def no_network(*args, **kwargs):
        pytest.fail("replay must not acquire data")

    monkeypatch.setattr("plan.scrape.fetch.session.send", no_network)
    importing.import_snapshot(archived, create=True)
    semester = Semester.objects.get()
    lecture = Lecture.objects.get()
    assert list(lecture.weeks.values_list("number", flat=True)) == [12, 13]
    assert lecture.rooms.get().url.startswith("http")
    assert Exam.objects.get().exam_date.isoformat() == "2026-05-20"
    first_version = semester.version
    stats = importing.import_snapshot(archived)
    semester.refresh_from_db()
    assert semester.version == first_version
    assert Lecture.objects.get().pk == lecture.pk
    assert all(
        row["created"] == row["updated"] == row["deleted"] == 0
        for row in stats.values()
    )


def test_dry_run_rolls_back_every_operational_write(monkeypatch, tmp_path):
    stats = importing.import_snapshot(
        full_snapshot(monkeypatch, tmp_path), create=True, dry_run=True
    )
    assert stats["courses"]["created"] == stats["lectures"]["created"] == 1
    assert not Semester.objects.exists()
    assert not Course.objects.exists()
    assert not Lecture.objects.exists()


def test_large_deletion_rolls_back_course_changes(monkeypatch, tmp_path):
    importing.import_snapshot(
        full_snapshot(monkeypatch, tmp_path / "first"), create=True
    )
    changed_course = dict(source_course(), courseName="Must roll back")
    newer = new_capture(
        monkeypatch,
        tmp_path / "newer",
        course_rows=[changed_course],
        schedule={"schedules": []},
    )
    with pytest.raises(importing.SnapshotImportError, match="deletion of 1/1"):
        importing.import_snapshot(newer)
    assert Course.objects.get().name == "TDT4100"
    stats = importing.import_snapshot(newer, max_delete_percent=100)
    assert not Lecture.objects.exists()
    assert stats["lectures"]["final"] == 0


def test_user_exclusions_prevent_destructive_rematching(monkeypatch, tmp_path):
    importing.import_snapshot(
        full_snapshot(monkeypatch, tmp_path / "first"), create=True
    )
    subscription = Subscription.objects.create(
        student=Student.objects.create(slug="user"), course=Course.objects.get()
    )
    lecture = Lecture.objects.get()
    subscription.exclude.add(lecture)
    newer = new_capture(monkeypatch, tmp_path / "newer", schedule={"schedules": []})
    with pytest.raises(importing.SnapshotImportError, match="user exclusions"):
        importing.import_snapshot(newer, max_delete_percent=100)
    assert subscription.exclude.get().pk == lecture.pk


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", ["retire", "delete", "rematch"])
def test_committed_preference_after_planning_aborts_import(
    monkeypatch, tmp_path, change
):
    importing.import_snapshot(
        full_snapshot(monkeypatch, tmp_path / "first"), create=True
    )
    lecture = Lecture.objects.get()
    student = Student.objects.create(slug="concurrent")
    schedule = {"schedules": []}
    if change == "rematch":
        schedule = source_schedule()
        for activity in schedule["schedules"]:
            activity.update(title="Replacement", studyProgramKeys=["OTHER"])

    newer = new_capture(
        monkeypatch,
        tmp_path / "newer",
        course_rows=[source_course("NEW1001" if change == "retire" else "TDT4100")],
        schedule=schedule,
    )
    protect = importing._protect_preferences

    def save_preference():
        try:
            subscription = Subscription.objects.create(
                student_id=student.pk, course_id=lecture.course_id
            )
            if change != "retire":
                subscription.exclude.add(lecture.pk)
        finally:
            connections.close_all()

    def after_planning(*args):
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(save_preference).result(timeout=10)
        protect(*args)

    monkeypatch.setattr(importing, "_protect_preferences", after_planning)
    with pytest.raises(importing.SnapshotImportError, match="preferences changed"):
        importing.import_snapshot(newer, max_delete_percent=100)
    assert Lecture.objects.filter(pk=lecture.pk).exists()
    subscription = Subscription.objects.get(student=student)
    assert subscription.course_id == lecture.course_id
    if change != "retire":
        assert subscription.exclude.filter(pk=lecture.pk).exists()
        assert subscription.exclude.get().title == lecture.title


@pytest.mark.django_db(transaction=True)
def test_active_preference_edit_rejects_deletion_without_waiting(monkeypatch, tmp_path):
    importing.import_snapshot(
        full_snapshot(monkeypatch, tmp_path / "first"), create=True
    )
    subscription = Subscription.objects.create(
        student=Student.objects.create(slug="busy"),
        course=Course.objects.get(),
        alias="before",
    )
    newer = new_capture(monkeypatch, tmp_path / "newer", schedule={"schedules": []})
    ready, release = Event(), Event()
    protect = importing._protect_preferences

    def edit():
        try:
            with transaction.atomic():
                Subscription.objects.filter(pk=subscription.pk).update(alias="after")
                ready.set()
                assert release.wait(timeout=15)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = []

        def after_planning(*args):
            pending.append(executor.submit(edit))
            assert ready.wait(timeout=10)
            protect(*args)

        monkeypatch.setattr(importing, "_protect_preferences", after_planning)
        try:
            with pytest.raises(
                importing.SnapshotImportError, match="preferences are being edited"
            ):
                importing.import_snapshot(newer, max_delete_percent=100)
            assert Lecture.objects.count() == 1
        finally:
            release.set()
        for future in pending:
            future.result(timeout=10)
    subscription.refresh_from_db()
    assert subscription.alias == "after"


@pytest.mark.parametrize("field", ["studyProgramKeys", "disiplin", "rooms", "staff"])
@pytest.mark.parametrize("members", ["", "MAAR", {}, None, [123], [""]])
def test_malformed_activity_arrays_fail_before_normalization(
    monkeypatch, tmp_path, field, members
):
    payload = source_schedule()
    for activity in payload["schedules"]:
        activity[field] = members
    archived = new_capture(monkeypatch, tmp_path, schedule=payload)
    with pytest.raises(importing.SnapshotImportError):
        importing.import_snapshot(archived, create=True)
    assert not Semester.objects.exists()


@pytest.mark.parametrize(
    "search,detail,expected",
    [
        ("<html>Maintenance</html>", None, "https://example.test/preserved"),
        (
            '<div class="curriculum-search-result" data-id="abc"><a>NTNU</a></div>',
            "<html>Maintenance</html>",
            "https://example.test/preserved",
        ),
        (
            '<div class="curriculum-search-result" data-id="abc"><a>NTNU</a></div>',
            '<a href="/pensum/tdt4100-books">Books</a>',
            "https://www.akademika.no/pensum/tdt4100-books",
        ),
    ],
)
def test_syllabus_requires_positive_evidence_before_replacing_url(
    monkeypatch, tmp_path, search, detail, expected
):
    importing.import_snapshot(
        full_snapshot(monkeypatch, tmp_path / "first"), create=True
    )
    Course.objects.update(syllabus="https://example.test/preserved")
    install_source(monkeypatch)
    send = fetch.session.send

    def source(request, **kwargs):
        if "akademika.no" not in request.url:
            return send(request, **kwargs)
        response = requests.Response()
        response.status_code = 200
        response.encoding = "utf-8"
        response._content = (search if "/search" in request.url else detail).encode()
        return response

    monkeypatch.setattr(fetch.session, "send", source)
    semester = snapshot.Semester(year=2026, type="spring")
    capture.run_capture(
        ntnu.Capture(
            semester, jobs=["courses", "lectures", "examinations", "syllabus"]
        ),
        semester,
        tmp_path / "newer",
    )
    importing.import_snapshot(capture.load_snapshot(tmp_path / "newer"))
    assert Course.objects.get().syllabus == expected


@pytest.mark.parametrize("entity", ["lectures", "examinations"])
def test_course_cascades_count_against_original_event_limits(
    monkeypatch, tmp_path, entity
):
    importing.import_snapshot(
        full_snapshot(monkeypatch, tmp_path / "first"), create=True
    )
    if entity == "examinations":
        Lecture.objects.all().delete()
    rows = [dict(source_course(f"TEST{i}"), exam=[]) for i in range(9)]
    Course.objects.bulk_create(
        [
            Course(semester=Semester.objects.get(), code=row["courseCode"], version="1")
            for row in rows
        ]
    )
    newer = new_capture(
        monkeypatch, tmp_path / "newer", course_rows=rows, schedule={"schedules": []}
    )

    with pytest.raises(
        importing.SnapshotImportError, match=rf"(?i){entity}: deletion of 1/1"
    ):
        importing.import_snapshot(newer)
    assert Course.objects.count() == 10
    assert Exam.objects.count() == 1

    preview = importing.import_snapshot(newer, max_delete_percent=100, dry_run=True)
    assert Course.objects.count() == 10
    assert preview[entity]["initial"] == preview[entity]["deleted"] == 1
    assert preview[entity]["final"] == 0
    assert importing.import_snapshot(newer, max_delete_percent=100) == preview
    assert not Exam.objects.exists()
    assert not Lecture.objects.exists()


def test_exclusion_cannot_move_to_replacement_in_same_room(monkeypatch, tmp_path):
    importing.import_snapshot(
        full_snapshot(monkeypatch, tmp_path / "first"), create=True
    )
    lecture = Lecture.objects.get()
    subscription = Subscription.objects.create(
        student=Student.objects.create(slug="excluded"), course=lecture.course
    )
    subscription.exclude.add(lecture)
    replacement = source_schedule()
    for activity in replacement["schedules"]:
        activity.update(
            title="Replacement",
            studyProgramKeys=["OTHER"],
            week=22,
            staff=[{"name": "Other"}],
        )
    newer = new_capture(monkeypatch, tmp_path / "newer", schedule=replacement)

    with pytest.raises(importing.SnapshotImportError, match="user exclusions"):
        importing.import_snapshot(newer, max_delete_percent=100)
    assert subscription.exclude.get().title == lecture.title
    assert set(lecture.weeks.values_list("number", flat=True)) == {12, 13}


@pytest.mark.parametrize(
    "exam",
    [{}, "", [{}], [{"season": "SPRING"}], [{"date": "2026-05-20", "season": "TYPO"}]],
)
def test_malformed_exams_never_authorize_deletion(monkeypatch, tmp_path, exam):
    importing.import_snapshot(
        full_snapshot(monkeypatch, tmp_path / "first"), create=True
    )
    newer = new_capture(
        monkeypatch, tmp_path / "newer", course_rows=[dict(source_course(), exam=exam)]
    )
    with pytest.raises(importing.SnapshotImportError):
        importing.import_snapshot(newer, max_delete_percent=100)
    assert Exam.objects.count() == 1


@pytest.mark.parametrize("term", [None, "", "2026_UNKNOWN", 2026])
def test_invalid_term_is_not_another_semester(monkeypatch, tmp_path, term):
    payload = source_schedule()
    payload["schedules"].append({"artermin": term})
    archived = new_capture(monkeypatch, tmp_path, schedule=payload)
    with pytest.raises(importing.SnapshotImportError):
        importing.import_snapshot(archived, create=True)
    assert not Semester.objects.exists()


def test_selected_absent_course_and_its_events_are_retained(monkeypatch, tmp_path):
    importing.import_snapshot(
        full_snapshot(monkeypatch, tmp_path / "first"), create=True
    )
    subscription = Subscription.objects.create(
        student=Student.objects.create(slug="user"), course=Course.objects.get()
    )
    newer = new_capture(
        monkeypatch, tmp_path / "newer", course_rows=[source_course("NEW1001")]
    )
    importing.import_snapshot(newer)
    assert Course.objects.count() == 2
    assert Lecture.objects.filter(course=subscription.course).exists()
    assert Exam.objects.filter(course=subscription.course).exists()


@pytest.mark.parametrize(
    "source_options,match",
    [
        ({"malformed": True}, "schedules array"),
        ({"fail_schedule": True}, "not complete"),
        ({"course_rows": []}, "empty complete"),
    ],
)
def test_uninterpretable_or_incomplete_source_cannot_write(
    monkeypatch, tmp_path, source_options, match
):
    archived = new_capture(monkeypatch, tmp_path, **source_options)
    with pytest.raises(importing.SnapshotImportError, match=match):
        importing.import_snapshot(archived, create=True)
    assert not Semester.objects.exists()


def test_domain_validation_happens_only_during_offline_decode(monkeypatch, tmp_path):
    payload = source_schedule()
    payload["schedules"][0]["week"] = 0
    archived = new_capture(monkeypatch, tmp_path, schedule=payload)
    assert archived.manifest.status == snapshot.RunStatus.COMPLETE
    assert archived.results[-1].payload.data == payload
    with pytest.raises(importing.SnapshotImportError):
        importing.import_snapshot(archived, create=True)
    assert not Semester.objects.exists()


def test_complete_envelope_cannot_hide_missing_source_pages(monkeypatch, tmp_path):
    archived = full_snapshot(monkeypatch, tmp_path)
    archived.manifest.results.pop(1)
    (tmp_path / capture.MANIFEST_NAME).write_text(archived.manifest.model_dump_json())
    with pytest.raises(
        importing.SnapshotImportError, match="missing successful archived"
    ):
        importing.import_snapshot(capture.load_snapshot(tmp_path), create=True)
    assert not Semester.objects.exists()


def test_partial_job_selection_is_not_authoritative_for_import(monkeypatch, tmp_path):
    install_source(monkeypatch)
    semester = snapshot.Semester(year=2026, type="spring")
    capture.run_capture(ntnu.Capture(semester, jobs=["lectures"]), semester, tmp_path)
    with pytest.raises(importing.SnapshotImportError, match="requires courses"):
        importing.import_snapshot(capture.load_snapshot(tmp_path), create=True)
    assert not Semester.objects.exists()


class ExampleDecoder:
    def decode(self, archived):
        return records.SemesterRecords(
            semester=archived.manifest.semester,
            courses=[
                records.CourseRecord(
                    code=code.upper(), version=None, name=code, url="", locations=[]
                )
                for code in archived.results[0].payload.data
            ],
            lectures=[],
            examinations=[],
        )


@override_settings(
    TIMETABLE_SNAPSHOT_DECODERS={
        "opaque-example": "plan.scrape.test_snapshot_import.ExampleDecoder"
    }
)
def test_registered_decoder_supports_another_capture_format(tmp_path):
    semester = snapshot.Semester(year=2030, type="spring")
    capture.run_capture(OpaqueCapture(), semester, tmp_path)
    importing.import_snapshot(capture.load_snapshot(tmp_path), create=True)
    assert set(Course.objects.values_list("code", flat=True)) == {"A", "B"}


def test_unavailable_schedule_retains_existing_lectures_and_preferences(
    monkeypatch, tmp_path
):
    importing.import_snapshot(
        full_snapshot(monkeypatch, tmp_path / "first"), create=True
    )
    lecture = Lecture.objects.get()
    subscription = Subscription.objects.create(
        student=Student.objects.create(slug="retained"), course=lecture.course
    )
    subscription.exclude.add(lecture)
    before = set(lecture.weeks.values_list("number", flat=True))

    newer = new_capture(monkeypatch, tmp_path / "newer", schedule={})
    stats = importing.import_snapshot(newer, max_delete_percent=100)

    assert Lecture.objects.get().pk == lecture.pk
    assert subscription.exclude.get().pk == lecture.pk
    assert set(lecture.weeks.values_list("number", flat=True)) == before
    assert Exam.objects.count() == 1
    assert stats["lectures"]["unavailable_courses"] == [
        {"code": "TDT4100", "version": "1", "reason": "empty_response"}
    ]
    assert stats["lectures"]["available_courses"] == 0
    assert stats["lectures"]["deleted"] == 0


def test_explicit_empty_schedule_is_authoritative(monkeypatch, tmp_path):
    importing.import_snapshot(
        full_snapshot(monkeypatch, tmp_path / "first"), create=True
    )
    newer = new_capture(monkeypatch, tmp_path / "newer", schedule={"schedules": []})

    stats = importing.import_snapshot(newer, max_delete_percent=100)

    assert not Lecture.objects.exists()
    assert stats["lectures"]["available_courses"] == 1
    assert stats["lectures"]["empty_courses"] == 1
    assert stats["lectures"]["unavailable_courses"] == []


def test_unavailable_schedule_does_not_suppress_examination_updates(
    monkeypatch, tmp_path
):
    importing.import_snapshot(
        full_snapshot(monkeypatch, tmp_path / "first"), create=True
    )
    changed = source_course()
    changed["exam"] = [{"date": "2026-05-21", "season": "SPRING"}]
    newer = new_capture(
        monkeypatch, tmp_path / "newer", course_rows=[changed], schedule={}
    )

    importing.import_snapshot(newer, max_delete_percent=100)

    assert Exam.objects.get().exam_date.isoformat() == "2026-05-21"
    assert Lecture.objects.count() == 1


def test_different_semester_preserves_entire_course(monkeypatch, tmp_path):
    importing.import_snapshot(
        full_snapshot(monkeypatch, tmp_path / "first"), create=True
    )
    lecture = Lecture.objects.get()
    payload = source_schedule()
    for activity in payload["schedules"]:
        activity["artermin"] = "2025_HØST"

    newer = new_capture(monkeypatch, tmp_path / "newer", schedule=payload)
    stats = importing.import_snapshot(newer, max_delete_percent=100)

    assert Lecture.objects.get().pk == lecture.pk
    assert stats["lectures"]["unavailable_courses"][0]["reason"] == "different_semester"
    assert stats["lectures"]["deleted"] == 0


@pytest.mark.parametrize("day", [5, 6])
def test_weekend_lectures_are_imported_alongside_weekdays(monkeypatch, tmp_path, day):
    payload = source_schedule()
    weekend = json.loads(json.dumps(payload["schedules"]))
    for activity in weekend:
        weekday = datetime.datetime.fromtimestamp(
            activity["from"] / 1000, tz=datetime.UTC
        ).weekday()
        shift = ((day - weekday) % 7) * 86400000
        activity["from"] += shift
        activity["to"] += shift
    payload["schedules"].extend(weekend)
    archived = new_capture(monkeypatch, tmp_path, schedule=payload)

    stats = importing.import_snapshot(archived, create=True)
    semester = Semester.objects.get()
    version = semester.version

    assert set(Lecture.objects.values_list("day", flat=True)) == {1, day}
    assert stats["lectures"]["unavailable_courses"] == []
    replay = importing.import_snapshot(archived)
    semester.refresh_from_db()
    assert (
        replay["lectures"]["created"]
        == replay["lectures"]["updated"]
        == replay["lectures"]["deleted"]
        == 0
    )
    assert semester.version == version


@pytest.mark.parametrize(
    "identity",
    [{"code": "UNKNOWN", "version": "1"}, {"code": "TDT4100", "version": "1"}],
)
def test_coverage_cannot_contradict_roster_or_lecture_observations(
    monkeypatch, tmp_path, identity
):
    decoded = importing._decode_snapshot(full_snapshot(monkeypatch, tmp_path))
    data = decoded.model_dump(mode="json")
    data["unavailable_lecture_courses"] = [{**identity, "reason": "empty_response"}]

    with pytest.raises(pydantic.ValidationError):
        records.SemesterRecords.model_validate_json(json.dumps(data))


def test_unavailable_course_does_not_block_other_course_updates(monkeypatch, tmp_path):
    rows = [source_course(), source_course("TDT9999")]
    first = new_capture(monkeypatch, tmp_path / "first", course_rows=rows)
    importing.import_snapshot(first, create=True)
    available = Lecture.objects.get(course__code="TDT4100")
    retained = Lecture.objects.get(course__code="TDT9999")
    original_title = retained.title
    payload = source_schedule()
    for activity in payload["schedules"]:
        activity["title"] = "Refreshed teaching"

    install_source(monkeypatch, course_rows=rows, schedule=payload)
    send = fetch.session.send

    def source(request, **kwargs):
        response = send(request, **kwargs)
        if "TDT9999" in request.url:
            response._content = b"{}"
        return response

    monkeypatch.setattr(fetch.session, "send", source)
    selection = snapshot.Semester(year=2026, type="spring")
    capture.run_capture(ntnu.Capture(selection), selection, tmp_path / "newer")
    stats = importing.import_snapshot(
        capture.load_snapshot(tmp_path / "newer"), max_delete_percent=100
    )

    available.refresh_from_db()
    retained.refresh_from_db()
    assert available.title == "Refreshed teaching"
    assert retained.title == original_title
    assert stats["lectures"]["updated"] == 1
    assert stats["lectures"]["available_courses"] == 1
    assert stats["lectures"]["unavailable_course_count"] == 1


def test_html_escaped_room_urls_converge_on_first_import(monkeypatch, tmp_path):
    payload = source_schedule()
    canonical = payload["schedules"][0]["rooms"][0]["url"]
    for activity in payload["schedules"]:
        for room in activity["rooms"]:
            room["url"] = room["url"].replace("&", "&amp;")

    archived = new_capture(monkeypatch, tmp_path, schedule=payload)
    importing.import_snapshot(archived, create=True)
    semester = Semester.objects.get()
    version = semester.version

    assert Lecture.objects.get().rooms.get().url == canonical
    stats = importing.import_snapshot(archived)
    semester.refresh_from_db()

    assert stats["lectures"]["rooms"] == 0
    assert semester.version == version
