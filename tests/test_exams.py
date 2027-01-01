"""Экзамены: разбор файла, границы сессии, поиск группы и ручка /api/exams.

Листы собраны руками по образцу настоящих файлов с сайта ВолгГТУ.

Запуск:  python -m pytest tests -q
"""
from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, time

import pytest

from bot import main as app_main
from bot.db.models import Exam, Group, ProgramLevel
from bot.parsing.grid import MergedGrid
from bot.parsing.vstu_exams import group_key, parse_exam_grid, parse_time
from bot.parsing.workbook import SheetLike
from bot.services import exam_service as svc
from bot.services.vstu_site import EXAM_PAGE_URL, EXAM_SECTIONS, parse_department_page
from bot.webapp import server
from bot.webapp.api import exams_etag, exams_json
from test_webapp_fixes import app_state, call, signed, use_session  # noqa: F401 — фикстура

BACHELOR, MASTER = ProgramLevel.bachelor, ProgramLevel.master
HEADER = ["2026 – 2027 учебный год. Зимняя сессия. Начало 29.12. 2026 г."]


def parse(rows, merged=(), today=date(2027, 1, 1)):
    width = max(len(row) for row in rows)
    return parse_exam_grid(
        MergedGrid(SheetLike([row + [""] * (width - len(row)) for row in rows], list(merged))),
        today,
    )


def by_group(parsed):
    out: dict[str, list] = {}
    for exam in parsed.exams:
        out.setdefault(exam.group, []).append(exam)
    return out


# ── разбор файла ───────────────────────────────────────────────────────


def test_shared_cells_go_to_every_group_of_the_stream():
    parsed = parse(
        [
            HEADER,
            ["ЭВМ-2.2", "ЭВМ-2.3"],
            ["ФИЛОСОФИЯ  И МЕТОДОЛОГИЯ НАУКИ", ""],
            ["проф. Леонтьева Е.Ю.", ""],
            ["15.01", "16.01"],
            ["с 13.40", ""],
            ["В 806", "012, 03Д"],
            ["", "", "Начало экзаменов в 8.30"],
        ],
        merged=[(2, 3, 0, 2), (3, 4, 0, 2)],
    )
    assert parsed.session == "2027-1" and parsed.warnings == []
    first, second = parsed.exams
    assert (first.group, second.group) == ("ЭВМ-2.2", "ЭВМ-2.3")
    assert first.subject == second.subject == "ФИЛОСОФИЯ И МЕТОДОЛОГИЯ НАУКИ"
    assert second.teacher == "проф. Леонтьева Е.Ю."
    assert (first.on_date, first.start_time) == (date(2027, 1, 15), "13:40")
    # время не указано — берётся из сноски под таблицей
    assert (second.on_date, second.start_time) == (date(2027, 1, 16), "08:30")
    assert second.room == "012, 03Д"


def test_bare_day_numbers_get_the_month_of_the_session():
    parsed = parse(
        [
            HEADER,
            ["РК-200", "ПрИн-268"],
            ["Ф   И   З   И   К   А", "ОСНОВЫ ПРОГРАММИРОВАНИЯ"],
            ["доц. А А.А.", "доц. Сычев О.А."],
            ["13", 29.0],
            ["", ""],
            ["107", "12"],
            ["ХИМИЯ", "ФИЗИКА"],
            ["", ""],
            [26.0, "1.02"],
            ["", ""],
            ["КАФЕДРА", "107"],
        ]
    )
    days = {g: [e.on_date for e in items] for g, items in by_group(parsed).items()}
    assert days == {
        "РК-200": [date(2027, 1, 13), date(2027, 1, 26)],
        # «29» — январь, хотя сессия в шапке открывается 29 декабря
        "ПрИн-268": [date(2027, 1, 29), date(2027, 2, 1)],
    }
    assert parsed.exams[0].subject == "ФИЗИКА" and parsed.exams[0].room == "107"


def test_footnotes_inside_the_table_are_not_exams():
    parsed = parse(
        [
            HEADER,
            ["СП-1П", "ТМ-1Н"],
            ["ХИМИЯ", "ФИЗИКА"],
            ["доц. А А.А.", "доц. Б Б.Б."],
            ["14.01", "15.01"],
            ["", ""],
            ["1", "2"],
            ["Начало экзаменов в 8.30", "ИСТОРИЯ"],
            ["Начальник учебного отдела", "доц. В В.В."],
            ["", "22.01"],
            ["", ""],
            ["", "А 400"],
        ]
    )
    assert [len(items) for items in by_group(parsed).values()] == [1, 2]


def test_row_of_rooms_is_not_taken_for_the_header():
    """«В-703» по форме та же группа; заголовок — строка, под которой даты."""
    parsed = parse(
        [
            HEADER,
            ["СМ-2н", "ЭКОМ-1,     ЭКОМ-1В", "Э-157 /1"],
            ["ХИМИЯ", "ФИЗИКА", "ЛОГИКА"],
            ["", "", ""],
            ["14.01", "15.01", "16.01"],
            ["", "", ""],
            ["В-703", "В-604", "В-602"],
        ]
    )
    assert parsed.groups == ["СМ-2н", "ЭКОМ-1", "ЭКОМ-1В", "Э-157/1"]
    assert len(parsed.exams) == 4


def test_extra_row_does_not_shift_the_rest_of_the_sheet():
    parsed = parse(
        [
            HEADER,
            ["А-101", "А-102"],
            ["ХИМИЯ", "ХИМИЯ"], ["п1", "п1"], ["14.01", "15.01"], ["", ""], ["101", "102"],
            ["", ""],  # лишняя строка
            ["ФИЗИКА", "ФИЗИКА"], ["п2", "п2"], ["18.01", "19.01"], ["", ""], ["201", "202"],
            ["ЛОГИКА", "ЛОГИКА"], ["п3", "п3"], ["22.01", "23.01"], ["", ""], ["301", "302"],
        ]
    )  # fmt: skip
    assert [(e.subject, e.teacher, e.room) for e in by_group(parsed)["А-101"]] == [
        ("ХИМИЯ", "п1", "101"), ("ФИЗИКА", "п2", "201"), ("ЛОГИКА", "п3", "301"),
    ]
    assert any("не на обычном месте" in w for w in parsed.warnings)


@pytest.mark.parametrize("cell", ["14.06", "31.02", "перенос", ""])
def test_exam_with_a_bad_date_is_kept_with_the_raw_text(cell):
    """Опечатка в месяце не должна ни прятать экзамен, ни двигать сессию."""
    parsed = parse(
        [HEADER, ["А-101", "А-102"], ["ХИМИЯ", "ХИМИЯ"], ["", ""], ["14.01", cell], ["", ""], ["1", "2"]]
    )
    bad = parsed.exams[1]
    assert bad.on_date is None and bad.date_text == cell
    assert len(parsed.warnings) == 1


def test_file_without_a_study_year_uses_the_start_date():
    """Сокращённые программы: в шапке только «Начало 23.12.2026 г.»."""
    parsed = parse(
        [["Начало  23.12.2026 г."], ["ФТКМ-4Св"], ["СВАРКА"], [""], ["25.12"], ["c 15.20"], ["03в"]]
    )
    assert parsed.session == "2027-1"
    assert parsed.exams[0].on_date == date(2026, 12, 25)
    assert parsed.exams[0].start_time == "15:20"


def test_summer_session():
    parsed = parse(
        [
            ["2026-2027 учебный год. Летняя сессия. Начало 07.06.2027"],
            ["А-101"], ["ХИМИЯ"], [""], ["14.06"], [""], ["1"],
        ]
    )  # fmt: skip
    assert parsed.session == "2027-2" and parsed.exams[0].on_date == date(2027, 6, 14)


def test_dates_stored_by_excel_as_dates():
    rows = [HEADER, ["А-101", "А-102"], ["ХИМИЯ", "ХИМИЯ"], ["", ""],
            [datetime(2027, 1, 14), 46402.0], ["", ""], ["1", "2"]]  # fmt: skip
    assert [e.on_date for e in parse(rows).exams] == [date(2027, 1, 14), date(2027, 1, 15)]


def test_sheet_without_groups_is_an_error():
    with pytest.raises(ValueError, match="групп"):
        parse([["Страница"], ["пусто"]])


@pytest.mark.parametrize(
    ("value", "expected"),
    [("с 13.40", "13:40"), ("С 11:00", "11:00"), ("c 8:00", "08:00"), ("8:30", "08:30"),
     (0.5694444444444444, "13:40"), (time(13, 40), "13:40"), (13.4, "13:40"),
     ("", ""), ("КАФЕДРА", ""), ("с 25.00", "")],
)  # fmt: skip
def test_time_formats(value, expected):
    assert parse_time(value) == expected


def test_exam_pages_give_files_of_both_levels():
    html = '<a href="../../../upload/raspisanie/e/ОН_ВСЕ_1 курс.xls">1 курс.xls</a>'
    for section, level in zip(EXAM_SECTIONS, ("bachelor", "master")):
        (item,) = parse_department_page(html, section, EXAM_PAGE_URL.format(dep=section.dep))
        assert item.url == "https://www.vstu.ru/upload/raspisanie/e/ОН_ВСЕ_1 курс.xls"
        assert (item.level, item.dep) == (level, section.dep)


# ── границы сессии ─────────────────────────────────────────────────────


def test_winter_window_opens_on_new_year_and_closes_with_the_last_exam():
    window = svc.window_of("2027-1", [date(2026, 12, 29), date(2027, 1, 2), date(2027, 1, 8),
                                      date(2027, 1, 14), date(2027, 1, 20)])  # fmt: skip
    assert (window.start, window.end) == (date(2027, 1, 1), date(2027, 1, 20))
    assert window.title == "Зимняя сессия"


def test_real_gap_after_december_exams_does_not_matter():
    """Вечерники сдают 25 и 29 декабря, остальные — с 11 января."""
    january = [date(2027, 1, day) for day in range(11, 31)] + [date(2027, 2, 3)]
    window = svc.window_of("2027-1", [date(2026, 12, 25), date(2026, 12, 29), *january])
    assert (window.start, window.end) == (date(2027, 1, 1), date(2027, 2, 3))


def test_lonely_late_date_does_not_hold_the_session():
    days = [date(2027, 1, day) for day in range(11, 31)]
    assert svc.window_of("2027-1", [*days, date(2027, 2, 24)]).end == date(2027, 1, 30)


def test_summer_window_opens_with_the_first_exam():
    window = svc.window_of("2027-2", [date(2027, 6, 7), date(2027, 6, 12)])
    assert (window.start, window.end) == (date(2027, 6, 7), date(2027, 6, 12))
    assert svc.window_of("2027-2", []) is None


# ── как группа называется в файлах экзаменов ───────────────────────────


@pytest.mark.parametrize(
    ("lesson", "exam"),
    [("ППМ 2", "ППМ-2"), ("АП-2Н", "АП - 2 Н"), ("ПП-351 (мясо)", "ПП-351"),
     ("ПРИН-366", "ПрИн-366"), ("ЭМЭ-357/1", "ЭМЭ-357 /1"), ("M-133", "М-133")],
)  # fmt: skip
def test_same_group_written_differently(lesson, exam):
    assert group_key(lesson) == group_key(exam)


def test_renamed_group_is_found_by_number():
    exams = ["УТС-120", "АДП-122", "МиР-123"]
    lessons = ["УТС-120", "УТС-122", "АТП-123"]
    assert svc.match_group("УТС-122", BACHELOR, exams, lessons) == "АДП-122"
    assert svc.match_group("УТС-120", BACHELOR, exams, lessons) == "УТС-120"


def test_same_number_of_another_faculty_is_not_a_match():
    """«ЭР-153» и «ПП-153» — разные группы, у каждой свои экзамены."""
    exams, lessons = ["ПП-153"], ["ПП-153", "ЭР-153"]
    assert svc.match_group("ЭР-153", BACHELOR, exams, lessons) is None
    assert svc.match_group("ЭР-153", BACHELOR, ["АА-153", "ББ-153"], ["ЭР-153"]) is None
    assert svc.match_group("ЭР-153", BACHELOR, ["АА-153"], ["ЭР-153", "ЭП-153"]) is None
    # подгруппа — не сама группа
    assert svc.match_group("Э-157", BACHELOR, ["Э-157/1"], ["Э-157"]) is None


def test_master_group_is_matched_by_direction_not_number():
    exams = ["ТОНСМ-2.2п", "ЭВМ-2.1"]
    assert svc.match_group("ТОНСМ-2.1н", MASTER, exams, ["ТОНСМ-2.1н"]) == "ТОНСМ-2.2п"
    assert svc.match_group("САПР-2.1", MASTER, exams, ["САПР-2.1"]) is None


def test_two_teachers_in_one_cell():
    assert svc.split_teachers("доц. Артемьев А.А.;  проф. Зорин И.В.") == [
        "доц. Артемьев А.А.", "проф. Зорин И.В.",
    ]
    assert svc.split_teachers("проф, Кидалов Н.А.") == ["Кидалов Н.А."]


# ── ответ API ──────────────────────────────────────────────────────────


def exam(**values) -> Exam:
    base = dict(id=1, group_name="А-101", subject="ХИМИЯ", teacher="доц. А А.А.", room="1",
                on_date=date(2027, 1, 14), date_text="14.01", start_time="08:30")  # fmt: skip
    return Exam(**{**base, **values})


WINDOW = svc.SessionWindow("2027-1", date(2027, 1, 1), date(2027, 2, 3))


def test_exam_json_for_a_group_and_for_a_teacher():
    rows = [exam(), exam(id=2, group_name="А-102"), exam(id=3, on_date=None, date_text="14.06")]
    body = exams_json(WINDOW, rows, exam_group="АДП-122", version='"v"')
    assert body["session"] == {
        "key": "2027-1", "title": "Зимняя сессия", "from": "2027-01-01", "to": "2027-02-03",
    }
    assert body["exam_group"] == "АДП-122" and len(body["exams"]) == 3
    assert "groups" not in body["exams"][0]
    assert body["exams"][0]["date_text"] == "" and body["exams"][2]["date_text"] == "14.06"

    merged = exams_json(WINDOW, rows, with_groups=True)["exams"]
    assert [item["groups"] for item in merged] == [["А-101", "А-102"], ["А-101"]]


def test_exams_endpoint(monkeypatch):
    use_session(monkeypatch)
    group = Group(id=3, name="УТС-122", program_level=BACHELOR, source_id=1)

    async def returns(value):
        return value

    monkeypatch.setattr(server.svc, "get_group", lambda s, i: returns(group))
    monkeypatch.setattr(svc, "exams_stamp", lambda s: returns("stamp"))
    monkeypatch.setattr(svc, "current_window", lambda s, d: returns(WINDOW))
    monkeypatch.setattr(svc, "exams_of_group", lambda s, g, k: returns(("АДП-122", [exam()])))

    status, text, headers = call("GET", "/api/exams?group_id=3", headers=signed())
    body = json.loads(text)
    assert status == 200 and body["exam_group"] == "АДП-122" and len(body["exams"]) == 1
    assert headers["Cache-Control"] == "private, no-cache"
    assert headers["ETag"] == exams_etag("group:3:УТС-122", "stamp", date.today())

    status, _, _ = call(
        "GET", "/api/exams?group_id=3", headers={**signed(), "If-None-Match": headers["ETag"]}
    )
    assert status == 304


@pytest.mark.parametrize("query", ["?name=", "?name=" + "а" * 300, "?group_id=x"])
def test_exams_endpoint_rejects_bad_input(query):
    assert call("GET", "/api/exams" + query, headers=signed())[0] == 400


def test_exams_need_a_telegram_signature():
    assert call("GET", "/api/exams")[0] == 401


# ── фоновый обход ──────────────────────────────────────────────────────


def test_exam_round_retries_soon_only_after_a_temporary_failure(monkeypatch):
    async def result(value):
        if isinstance(value, Exception):
            raise value
        return value

    for value, expected in (
        (True, app_main.settings.refresh_hours * 3600),
        (False, app_main.REFRESH_RETRY_SECONDS),
        (OSError("сеть"), app_main.REFRESH_RETRY_SECONDS),
    ):
        monkeypatch.setattr(app_main.exam_service, "refresh_exams", lambda v=value: result(v))
        assert asyncio.run(app_main._refresh_exams_round()) == expected
