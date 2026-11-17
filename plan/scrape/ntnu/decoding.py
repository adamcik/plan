"""Interpret archived NTNU source responses without acquiring new data.

Request discovery is replayed against the archive to establish completeness;
missing pages or per-course responses cannot silently authorize deletion.
"""

import datetime
import json
from typing import Annotated, Literal

import lxml.etree
import lxml.html
import pydantic

from plan.common.models import Course
from plan.scrape import records, snapshot
from plan.scrape.ntnu import _requests, capture, web


class Decoder:
    def decode(self, archived: snapshot.Snapshot) -> records.SemesterRecords:
        try:
            return self._decode(archived)
        except lxml.etree.LxmlError as error:
            raise ValueError(f"cannot parse archived syllabus HTML: {error}") from error

    def _decode(self, archived: snapshot.Snapshot) -> records.SemesterRecords:
        manifest = archived.manifest
        if manifest.source != capture.Capture.source:
            raise ValueError("unsupported NTNU source format version")

        jobs = manifest.configuration.get("jobs", [])
        if not {"courses", "examinations", "lectures"}.issubset(jobs):
            raise ValueError(
                "NTNU import requires courses, examinations, and lectures jobs"
            )

        def response(request):
            result = archived.result_for(request)
            if result is None or result.status != snapshot.ResultStatus.SUCCESS:
                raise ValueError(
                    f"missing successful archived NTNU request: {request['kind']}"
                )

            return result.payload.data

        semester = manifest.semester
        source_courses = []
        for page in range(1, 10001):
            payload = response(_requests.course_request(semester, page))
            rows = payload["courses"]
            if not isinstance(rows, list):
                raise TypeError("course page has no courses array")

            if not rows:
                break

            source_courses.extend(rows)
        else:
            raise ValueError("course inventory has no terminal page")
        normalized_sources = [
            dict(
                row,
                courseVersion=None
                if row["courseVersion"] is None
                else str(row["courseVersion"]),
            )
            for row in source_courses
        ]
        courses = list(_ObservedCourses(semester, normalized_sources).scrape())
        lectures, examinations = [], []
        unavailable = []

        for course_record in courses:
            reference = {
                "code": course_record["code"],
                "version": course_record["version"],
            }
            course = Course(
                **{
                    key: course_record[key]
                    for key in ("code", "version", "name", "url")
                }
            )
            payload = response(
                _requests.schedule_request(semester, course.code, course.version)
            )
            observed, reason = _decode_lectures(semester, course, payload)
            if reason is not None:
                unavailable.append({**reference, "reason": reason})
            else:
                lectures.extend(observed)
            dates = set()
            for source in normalized_sources:
                if (source["courseCode"], source["courseVersion"]) != (
                    course.code,
                    course.version,
                ):
                    continue

                for exam in _exams.validate_json(
                    json.dumps(source["exam"]), strict=True
                ):
                    if exam.date is not None and exam.season == (
                        "AUTUMN" if semester.type == "fall" else "SPRING"
                    ):
                        dates.add(exam.date)
            examinations.extend(
                {"course": reference, "date": date.isoformat()}
                for date in sorted(dates)
            )
            if "syllabus" in jobs:
                # A page without a matching link is not authoritative absence:
                # maintenance pages and markup changes must not clear old URLs.
                syllabus = None
                for curriculum_id in _requests.curriculum_ids(
                    response(_requests.syllabus_request(course.code))
                ):
                    root = lxml.html.fromstring(
                        response(_requests.syllabus_request(course.code, curriculum_id))
                    )
                    for _, _, href, _ in root.iterlinks():
                        if href.startswith(f"/pensum/{course.code.lower()}-"):
                            syllabus = "https://www.akademika.no" + href
                            break
                    if syllabus:
                        break
                course_record["syllabus"] = syllabus

        return records.SemesterRecords.model_validate_json(
            json.dumps(
                {
                    "semester": semester.model_dump(mode="json"),
                    "courses": courses,
                    "lectures": lectures,
                    "examinations": examinations,
                    "unavailable_lecture_courses": unavailable,
                },
                allow_nan=False,
            )
        )


class _Exam(pydantic.BaseModel):
    # NTNU also reports undated assessments and summer resits. A missing
    # date field, unlike an explicit null, is not a valid observation.
    season: Literal["SPRING", "AUTUMN", "SUMMER"]
    date: datetime.date | None


class _ActivityTerm(pydantic.BaseModel):
    artermin: str = pydantic.Field(pattern=r"^[0-9]{4}_(VÅR|HØST)$")
    studyProgramKeys: list[
        Annotated[str, pydantic.StringConstraints(pattern=r"\S")]
    ] = pydantic.Field(default_factory=list)
    disiplin: list[Annotated[str, pydantic.StringConstraints(pattern=r"\S")]] = (
        pydantic.Field(default_factory=list)
    )


_exams = pydantic.TypeAdapter(list[_Exam])
_terms = pydantic.TypeAdapter(list[_ActivityTerm])


def _decode_lectures(semester, course, payload):
    if payload == {}:
        return [], "empty_response"

    if not isinstance(payload, dict) or not isinstance(payload.get("schedules"), list):
        raise TypeError(
            f"{course.code}-{course.version}: archived lecture response has no schedules array"
        )

    term = f"{semester.year}_{'HØST' if semester.type == 'fall' else 'VÅR'}"
    activities = _terms.validate_python(payload["schedules"], strict=True)
    if activities and not any(activity.artermin == term for activity in activities):
        return [], "different_semester"

    observed = []
    for row in _ObservedLectures(semester, course, payload).scrape():
        record = records.LectureRecord.model_validate_json(
            json.dumps(
                {
                    "course": {"code": course.code, "version": course.version},
                    "type": row["type"],
                    "day": row["day"],
                    "start": row["start"].isoformat(),
                    "end": row["end"].isoformat(),
                    "weeks": sorted(row["weeks"]),
                    "rooms": [list(room) for room in row["rooms"]],
                    "groups": list(row["groups"]),
                    "lecturers": sorted(
                        {
                            staff["name"]
                            for activity in row["_source"]["activities"]
                            for staff in activity["staff"]
                        }
                    ),
                    "title": row["title"] or None,
                    "summary": row["summary"],
                    "stream": row["stream"],
                },
                allow_nan=False,
            )
        )
        observed.append(record)

    return [record.model_dump(mode="json") for record in observed], None


class _ObservedCourses(web.Courses):
    def __init__(self, semester, source_courses):
        super().__init__(semester)
        self.records = source_courses

    def source_courses(self):
        return self.records


class _ObservedLectures(web.Lectures):
    def __init__(self, semester, course, payload):
        super().__init__(semester)
        self.course = course
        self.payload = payload

    def course_queryset(self):
        return [self.course]

    def fetch_course(self, course):
        return self.payload
