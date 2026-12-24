"""NTNU request identities shared by acquisition and offline replay.

Every field contributes to the lookup key, including HTTP parameters. When
changing those keys, retain the old builders for replay and give the new
acquisition plan a distinct source format version.
"""

import lxml.html


def course_request(semester, page):
    return {
        "kind": "courses",
        "page": page,
        "representation": "json",
        "http": {
            "method": "POST",
            "url": "https://www.ntnu.no/web/studier/emnesok",
            "params": {
                "p_p_id": "courselistportlet_WAR_courselistportlet",
                "p_p_lifecycle": "2",
                "p_p_mode": "view",
                "p_p_resource_id": "fetch-courselist-as-json",
            },
            "data": {
                "english": 0,
                "pageNo": page,
                "semester": semester.year
                if semester.type == "fall"
                else semester.year - 1,
                "sortOrder": "+title",
                "courseAutumn" if semester.type == "fall" else "courseSpring": 1,
            },
        },
    }


def schedule_request(semester, code, version):
    return {
        "kind": "schedule",
        "course": {"code": code, "version": version},
        "representation": "json",
        "http": {
            "method": "POST",
            "url": "https://www.ntnu.no/web/studier/emner",
            "params": {
                "p_p_id": "coursedetailsportlet_WAR_courselistportlet",
                "p_p_lifecycle": 2,
                "p_p_resource_id": "schedules",
                "_coursedetailsportlet_WAR_courselistportlet_year": semester.year,
                "_coursedetailsportlet_WAR_courselistportlet_courseCode": code,
                "year": semester.year,
                "version": version,
            },
            "data": {},
        },
    }


def syllabus_request(code, curriculum_id=None):
    return {
        "kind": "syllabus",
        "course": code,
        "curriculum_id": curriculum_id,
        "representation": "text",
        "http": {
            "method": "GET",
            "url": "https://www.akademika.no/curriculum/search",
            "params": {"curriculum": code},
        }
        if curriculum_id is None
        else {
            "method": "GET",
            "url": f"https://www.akademika.no/ajax/curriculum/{curriculum_id}",
        },
    }


def curriculum_ids(html):
    root = lxml.html.fromstring(html)
    return sorted(
        {
            node.attrib["data-id"]
            for node in root.xpath(
                '//*[contains(concat(" ", normalize-space(@class), " "), " curriculum-search-result ")][@data-id]'
            )
            if node.xpath('.//a[contains(text(),"NTNU")]')
        }
    )
