"""Смена семестра: тот же адрес файла, но внутри уже другое расписание.

Запуск:  python -m pytest tests -q
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from bot.db.models import Group, Lesson, ProgramLevel, ScheduleChange, ScheduleSource
from bot.parsing.semester import Semester, detect_semester
from bot.parsing.vstu_xls import TERM_RE, YEAR_RE, ParsedLesson, ParsedSchedule
from bot.services import import_service
from bot.webapp.api import schedule_json, teacher_json
from test_services_fixes_import import FakeSession, patch_snapshot, old_sig, save

AUTUMN = Semester(date(2026, 9, 1), date(2026, 12, 29))  # как в настройках
SPRING_MONDAY = date(2027, 2, 8)


def days_of(monday: date, weeks: int = 16, first_week: int = 1) -> list[tuple[int, int, int, int]]:
    """Числа из колонок месяцев для семестра, начатого с этого понедельника."""
    out = []
    for shift in range(weeks * 7):
        day = monday + timedelta(days=shift)
        if day.isoweekday() != 7:
            week = (shift // 7 + first_week - 1) % 2 + 1
            out.append((week, day.isoweekday(), day.month, day.day))
    return out


def test_spring_file_brings_its_own_dates():
    spring = detect_semester(days_of(SPRING_MONDAY), 2, 2026, AUTUMN)
    assert spring == Semester(SPRING_MONDAY, date(2027, 5, 29))
    assert spring.key > AUTUMN.key


def test_same_semester_keeps_the_borders_from_settings():
    autumn = days_of(date(2026, 8, 31), weeks=17)
    assert detect_semester(autumn, 1, 2026, AUTUMN) is AUTUMN


def test_year_comes_from_weekdays_not_from_a_stale_header():
    """Шапку забыли поправить — числа под месяцами всё равно весны 2027."""
    assert detect_semester(days_of(SPRING_MONDAY), 1, 2025, AUTUMN).key == (2027, 1)
    # а это и правда прошлогодний файл, провисевший на сайте до осени
    assert detect_semester(days_of(date(2026, 2, 9)), 2, 2025, AUTUMN).key == (2026, 1)


def test_next_autumn_is_recognised_without_touching_settings():
    autumn = detect_semester(days_of(date(2027, 8, 30)), 1, 2027, AUTUMN)
    assert autumn.key == (2027, 2) and autumn.start == date(2027, 8, 30)


def test_semester_opened_by_week_two_keeps_the_parity():
    spring = detect_semester(days_of(SPRING_MONDAY, first_week=2), 2, 2026, AUTUMN)
    assert spring.start == SPRING_MONDAY - timedelta(days=7)


def test_moved_and_mistyped_days_do_not_matter():
    days = days_of(SPRING_MONDAY) + [(1, 3, 2, 30), (1, 2, 2, 1), (2, 5, 6, 29)]
    assert detect_semester(days, 2, 2026, AUTUMN).start == SPRING_MONDAY


def test_numbers_that_fit_no_year_change_nothing():
    days = [(1, 1 + n % 6, 2 + n % 3, 1 + n * 5 % 28) for n in range(60)]
    assert detect_semester(days, None, None, AUTUMN) is AUTUMN


def test_file_without_numbers_falls_back_to_the_header():
    assert detect_semester([], None, None, AUTUMN) is AUTUMN
    assert detect_semester([], 1, 2026, AUTUMN) is AUTUMN
    spring = detect_semester([], 2, 2026, AUTUMN)
    assert spring.key == (2027, 1) and spring.start.weekday() == 0


@pytest.mark.parametrize(
    ("header", "term"),
    [("на I семестр 2026", "I"), ("на II  семестр", "II"), ("на 2-й семестр", "2"),
     ("на  1  семестр   2026 - 2027", "1"), ("Гоник 2 семестр 2026-27", "2")],
)  # fmt: skip
def test_term_in_the_header(header, term):
    assert TERM_RE.search(header).group(1) == term


def test_short_study_year_in_the_header():
    assert YEAR_RE.search("на 1 семестр 2026-27 учебного года").group(1) == "2026"


# ── запись нового семестра ─────────────────────────────────────────────


def lesson(group: str, subject: str = "ФИЗИКА") -> ParsedLesson:
    monday = SPRING_MONDAY
    return ParsedLesson(
        group=group, week=1, weekday=1, slot_from=0, slot_to=0, subject=subject,
        block_dates=[(d.month, d.day) for d in (monday, monday + timedelta(days=14))],
    )  # fmt: skip


def spring_file(*groups: str, empty: tuple = ()) -> ParsedSchedule:
    return ParsedSchedule(
        groups=[*groups, *empty], lessons=[lesson(g) for g in groups],
        block_days=days_of(SPRING_MONDAY), term=2, year_start=2026,
    )  # fmt: skip


def source(source_id: int = 7, **values) -> ScheduleSource:
    return ScheduleSource(
        id=source_id, url=f"u{source_id}", dep="d", program_level=ProgramLevel.bachelor,
        date_basis=import_service.dates_basis(), **values,
    )


def group(name: str, gid: int, source_id: int = 7) -> Group:
    return Group(id=gid, name=name, program_level=ProgramLevel.bachelor, source_id=source_id)


def saved(session, model) -> list:
    return [item for item in session.added if isinstance(item, model)]


def test_new_semester_sends_one_message_and_gets_real_dates(monkeypatch):
    row = source()
    session = FakeSession([group("А-101", 1), group("А-102", 2)], row)
    patch_snapshot(monkeypatch, {1: [old_sig(n) for n in range(5)], 2: [old_sig()]})
    save(session, spring_file("А-101", empty=("А-102",)))

    assert (row.sem_start, row.sem_end) == (SPRING_MONDAY, date(2027, 5, 29))
    (item,) = saved(session, Lesson)
    assert [d.on_date for d in item.dates] == [date(2027, 2, 8), date(2027, 2, 22)]
    (change,) = saved(session, ScheduleChange)
    assert change.group_id == 1
    assert "весенний семестр" in change.summary and "08.02" in change.summary
    # осенние пары группы, которой в новом семестре нет, тоже уходят
    assert sorted(session.deleted_group_ids()) == [1, 2]


def test_edit_inside_the_new_semester_is_an_ordinary_change(monkeypatch):
    row = source(sem_start=SPRING_MONDAY, sem_end=date(2027, 5, 29))
    session = FakeSession([group("А-101", 1)], row)
    patch_snapshot(monkeypatch, {1: [old_sig()]})
    save(session, spring_file("А-101"))
    (change,) = saved(session, ScheduleChange)
    assert "Расписание изменилось" in change.summary


# ── что видит приложение ───────────────────────────────────────────────


def stored(lesson_id: int, subject: str) -> Lesson:
    item = Lesson(id=lesson_id, week=1, weekday=1, slot_from=0, slot_to=0, slot_label="1-2",
                  start_time="08:30", end_time="10:00", subject=subject, teacher="И", room="",
                  raw_note="")  # fmt: skip
    from bot.db.models import LessonType

    item.lesson_type = LessonType.sem
    return item


SPRING = Semester(SPRING_MONDAY, date(2027, 5, 29))


def test_schedule_is_laid_out_by_the_semester_of_its_file():
    body = schedule_json(group("А-101", 1), [], date(2027, 2, 9), semester=SPRING)
    assert body["semester"]["title"] == "Весенний семестр"
    assert body["semester"]["current_week"] == 1
    assert [m["month"] for m in body["months"]] == [2, 3, 4, 5]
    assert body["weeks"][0]["from"] == "2027-02-08"


def test_teacher_sees_only_the_newest_semester_while_files_change():
    rows = [(stored(1, "СТАРОЕ"), "А-101"), (stored(2, "НОВОЕ"), "Б-201")]
    body = teacher_json("И", rows, date(2027, 2, 9), semesters={"А-101": AUTUMN, "Б-201": SPRING})
    titles = [x["title"] for w in body["weeks"] for d in w["days"] for x in d["lessons"]]
    assert titles == ["НОВОЕ"] and body["semester"]["start"] == "2027-02-08"
