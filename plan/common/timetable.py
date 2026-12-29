# This file is part of the plan timetable generator, see LICENSE for details.

import datetime
import logging

from django.conf import settings
from django.utils import formats

from plan.common import utils
from plan.common.models import Lecture

SLOT_END_TIMES = [s[1] for s in settings.TIMETABLE_SLOTS]

logger = logging.getLogger(__name__)


class Timetable:
    slots = len(settings.TIMETABLE_SLOTS)
    days = Lecture.DAYS[:5]

    def __init__(self, lectures):
        self.lecture_queryset = lectures
        self.lectures = []
        self.table = [[[{}] for a in self.days] for b in range(self.slots)]
        self.span = [1] * len(self.days)
        self.date = [None] * len(self.days)

    def header(self):
        for i, name in self.days:
            yield self.span[i], self.date[i], name

    def set_week(self, year, week):
        first_day = utils.first_date_in_week(year, week)
        self.date = [(first_day + datetime.timedelta(days=i)) for i, name in self.days]

    def place_lectures(self, week):
        """Add basics to datastructure"""

        for i, lecture in enumerate(self.lecture_queryset):
            # Keep weekend observations available to calendars and course data,
            # without indexing outside the weekday-only timetable grid.
            if lecture.day not in dict(self.days):
                continue

            if lecture.exclude or (week and week not in lecture.week_numbers):
                continue

            start, end = self.map_to_slot(lecture)
            if start is None or end is None:
                logger.warning(
                    "Skipping lecture %s outside timetable slots", lecture.lecture_id
                )
                continue

            rowspan = end - start + 1

            first = start

            # Try to find leftmost row that can fit our lecture, if we run out of
            # rows to test, ie IndexError, we append a fresh one to work with
            try:
                row = 0
                while start <= end:
                    if self.table[start][lecture.day][row]:
                        # One of our time slots is taken, bump the row number and
                        # restart our search
                        row += 1
                        start = first
                    else:
                        start += 1

            except IndexError:
                # We ran out of rows to check, simply append a new row
                for j in range(self.slots):
                    self.table[j][lecture.day].append({})

                # Update the header colspan
                self.span[lecture.day] += 1

            start = first
            remove = False

            while start <= end:
                # Replace the cell we found with a base containing info about our
                # lecture
                self.table[start][lecture.day][row] = {
                    "lecture": lecture,
                    "rowspan": rowspan,
                    "remove": remove,
                    "bottom": start + rowspan == len(self.table),
                }

                # Add lecture to our supplementary data structure and set the
                # remove flag.
                if not remove:
                    remove = True
                    self.lectures.append(
                        {
                            "height": rowspan,
                            "i": start,
                            "j": lecture.day,
                            "k": row,
                            "l": lecture,
                        }
                    )

                start += 1

    def do_expansion(self):
        for lecture in self.lectures:
            # Loop over supplementary data structure using this to figure out which
            # colspan expansions are safe
            i = lecture["i"]
            j = lecture["j"]
            k = lecture["k"]

            height = lecture["height"]

            expand_by = 1

            # Find safe expansion of colspan
            safe = True
            for l in range(k + 1, len(self.table[i][j])):
                for m in range(i, i + height):
                    if self.table[m][j][l]:
                        safe = False
                        break
                if safe:
                    expand_by += 1
                else:
                    break

            self.table[i][j][k]["colspan"] = expand_by
            lecture["width"] = expand_by

            if k + expand_by == len(self.table[i][j]):
                self.table[i][j][k]["last"] = True

            # Remove cells that will get replaced by colspan
            for l in range(k + 1, k + expand_by):
                for m in range(i, i + height):
                    self.table[m][j][l]["remove"] = True

    def add_markers(self):
        for row in self.table:
            for day in row:
                day[-1]["last"] = True
        for day in self.table[-1]:
            for cell in day:
                # only bother with cells that will be shown.
                cell["bottom"] = not cell.get("remove", False)

    def insert_times(self):
        for i, slot in enumerate(settings.TIMETABLE_SLOTS):
            start = formats.time_format(slot[0], "H:i")
            end = formats.time_format(slot[1], "H:i")
            self.table[i].insert(0, [{"time": f"{start} - {end}"}])

    def map_to_slot(self, lecture):
        if not settings.TIMETABLE_SLOTS:
            return (None, None)

        first_slot_start = settings.TIMETABLE_SLOTS[0][0]
        if lecture.end <= first_slot_start or lecture.start >= SLOT_END_TIMES[-1]:
            return (None, None)

        start, end = None, None

        for i, time in enumerate(SLOT_END_TIMES):
            if start is None and lecture.start < time:
                start = i

            if end is None and lecture.end <= time:
                end = i

        if end is None and lecture.end > time:
            end = i

        return (start, end)
