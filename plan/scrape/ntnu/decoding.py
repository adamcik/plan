"""Interpret archived NTNU source responses without acquiring new data.

Request discovery is replayed against the archive to establish completeness;
missing pages or per-course responses cannot silently authorize deletion.
"""

import datetime
import json
from collections import defaultdict
from typing import Annotated, Literal

import lxml.etree
import lxml.html
import pydantic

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
        exams_by_course = defaultdict(set)
        season = "AUTUMN" if semester.type == "fall" else "SPRING"
        for source in normalized_sources:
            key = source["courseCode"], source["courseVersion"]
            for exam in _exams.validate_json(json.dumps(source["exam"]), strict=True):
                if exam.date is not None and exam.season == season:
                    exams_by_course[key].add(exam.date)

        courses = []
        lectures, examinations = [], []
        unavailable = []

        for course_record in web.merge_courses(normalized_sources):
            course = records.CourseIdentity(
                code=course_record["code"], version=course_record["version"]
            )
            payload = response(
                _requests.schedule_request(semester, course.code, course.version)
            )
            observed, reason = _decode_lectures(semester, course, payload)
            if reason is not None:
                unavailable.append(
                    records.UnavailableLectures(**course.model_dump(), reason=reason)
                )
            else:
                lectures.extend(observed)
            examinations.extend(
                records.ExaminationRecord(course=course, date=date)
                for date in sorted(exams_by_course[course.identity])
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

            courses.append(records.CourseRecord.model_validate(course_record))

        return records.SemesterRecords(
            semester=semester,
            courses=courses,
            lectures=lectures,
            examinations=examinations,
            unavailable_lecture_courses=unavailable,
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
    """Decide whether NTNU observed this course's timetable.

    An empty object or only other terms gives no authority to replace lectures.
    An explicit empty array confirms absence. Reject malformed collections
    before iteration can turn an empty string or mapping into an empty list.
    """
    if payload == {}:
        return [], "empty_response"

    if not isinstance(payload, dict) or not isinstance(payload.get("schedules"), list):
        raise TypeError(
            f"{course.code}-{course.version}: archived lecture response has no schedules array"
        )

    term = web.activity_term(semester)
    activities = _terms.validate_python(payload["schedules"], strict=True)
    if activities and not any(activity.artermin == term for activity in activities):
        return [], "different_semester"

    current = [row for row in payload["schedules"] if row["artermin"] == term]
    for activity in current:
        for field in ("rooms", "staff"):
            if not isinstance(activity.get(field), list):
                raise TypeError(
                    f"{course.code}-{course.version}: expected {field} array"
                )

    observed = []
    for row, _ in web.group_lectures(course.code, current):
        observed.append(
            records.LectureRecord(
                course=course,
                type=row["type"],
                day=row["day"],
                start=row["start"],
                end=row["end"],
                weeks=sorted(row["weeks"]),
                rooms=list(row["rooms"]),
                groups=list(row["groups"]),
                lecturers=row["lecturers"],
                title=row["title"] or None,
                summary=row["summary"],
                stream=row["stream"],
            )
        )
    return observed, None
