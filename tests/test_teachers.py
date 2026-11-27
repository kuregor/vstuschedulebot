"""Справочник преподавателей и их расписание по всем группам.

Запуск:  python -m pytest tests -q
"""
from __future__ import annotations

from datetime import date

import pytest

from bot.db.models import Lesson, LessonDate, LessonType
from bot.services.teacher_service import (
    build_names,
    clean_name,
    directory_stmt,
    fold_name,
    raws_of,
    summarize,
    teacher_lessons_stmt,
)
from bot.webapp.api import teacher_etag, teacher_json, teachers_etag


def test_title_and_spaces_are_dropped():
    assert clean_name("доц.  Королева И.Ю.") == "Королева И.Ю."
    assert clean_name("доц.Смирнов Е.А") == "Смирнов Е.А."
    assert clean_name("ст. преп. Ершов Е.П.") == "Ершов Е.П."
    assert clean_name("ст.пр Фирсова С.Ю.") == "Фирсова С.Ю."
    assert clean_name("проф. Кухарь Е. И.") == "Кухарь Е.И."
    assert clean_name("доц  Гресь И.М.") == "Гресь И.М."
    assert clean_name("ГабельченкоН.И.") == "Габельченко Н.И."
    assert clean_name("   ") == ""


def test_same_person_written_differently_is_one_name():
    names = build_names(["доц. Королева И.Ю.", "Королева  И. Ю.", "Королева И.Ю"])
    assert set(names.values()) == {"Королева И.Ю."}


def test_bare_surname_joins_the_only_full_name():
    names = build_names(["Чечет", "Чечет Т.И."])
    assert names["Чечет"] == "Чечет Т.И."


def test_bare_surname_stays_when_ambiguous():
    # две Кузнецовых с разными инициалами — угадывать, о ком речь, нельзя
    names = build_names(["Кузнецова", "Кузнецова Н.В.", "Кузнецова А.А."])
    assert names["Кузнецова"] == "Кузнецова"


def test_stream_lecture_counts_once():
    names = build_names(["Королева И.Ю."])
    rows = [
        ("Королева И.Ю.", "Инфокоммуникационные технологии", 1, 2, 9),
        ("Королева И.Ю.", "Инфокоммуникационные технологии", 1, 2, 9),
        ("Королева И.Ю.", "Инфокоммуникационные технологии", 2, 2, 5),
    ]
    summary = summarize(rows, names)["Королева И.Ю."].json()
    assert summary["count"] == 2
    assert summary["subjects"] == ["Инфокоммуникационные технологии"]


def lesson(lesson_id: int, days: list[date], slot: int = 9, kind=LessonType.lek) -> Lesson:
    item = Lesson(
        id=lesson_id,
        group_id=lesson_id,
        week=1,
        weekday=2,
        slot_from=slot,
        slot_to=slot + 3,
        slot_label=f"{slot}–{slot + 3}",
        start_time="15:20",
        end_time="18:30",
        subject="Инфокоммуникационные технологии",
        teacher="доц. Королева И.Ю.",
        room="В-208",
        lesson_type=kind,
        raw_note="",
    )
    item.dates = [LessonDate(on_date=day) for day in days]
    return item


DAYS = [date(2026, 9, 15), date(2026, 10, 13)]


def test_stream_lecture_is_one_lesson_with_groups():
    rows = [
        (lesson(12, DAYS), "САПР-1.10"),
        (lesson(11, DAYS), "САПР-1.9"),
    ]
    data = teacher_json("Королева И.Ю.", rows, today=date(2026, 9, 15))
    day = data["weeks"][0]["days"][1]
    assert len(day["lessons"]) == 1
    item = day["lessons"][0]
    assert item["groups"] == ["САПР-1.9", "САПР-1.10"]
    assert item["ids"] == [11, 12]
    assert item["id"] == 11
    assert data["teacher"] == {"name": "Королева И.Ю.", "lessons": 1, "groups": 2}
    assert data["index"]["2026-09-15"] == [11]


def test_different_dates_stay_separate():
    # лабы двух групп в одном слоте через неделю — две разные пары
    rows = [
        (lesson(1, [date(2026, 9, 15)], kind=LessonType.lab), "САПР-1.1"),
        (lesson(2, [date(2026, 9, 29)], kind=LessonType.lab), "САПР-1.2"),
    ]
    data = teacher_json("Королева И.Ю.", rows, today=date(2026, 9, 15))
    assert len(data["weeks"][0]["days"][1]["lessons"]) == 2


def test_directory_etag_depends_on_catalog_and_group():
    # справочник не зависит от даты, зато «ведут у группы» — от группы
    base = teachers_etag(4, "stamp1")
    assert base == teachers_etag(4, "stamp1")
    assert base != teachers_etag(4, "stamp2")
    assert base != teachers_etag(5, "stamp1")
    assert base != teachers_etag(None, "stamp1")


def test_teacher_etag_depends_on_catalog_and_day():
    today = date(2026, 9, 15)
    base = teacher_etag("Королева И.Ю.", "stamp1", today)
    assert base == teacher_etag("Королева И.Ю.", "stamp1", today)
    assert base != teacher_etag("Королева И.Ю.", "stamp2", today)
    assert base != teacher_etag("Королева И.Ю.", "stamp1", date(2026, 9, 16))
    assert base != teacher_etag("Андреев А.Е.", "stamp1", today)


# --- должность режется только целым словом ---------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        # фамилии, начало которых совпадает с должностью, остаются целыми
        ("Доценко А.В.", "Доценко А.В."),
        ("Ассонов П.П.", "Ассонов П.П."),
        ("Профатилов И.И.", "Профатилов И.И."),
        ("Преображенский А.А.", "Преображенский А.А."),
        ("Завьялов К.К.", "Завьялов К.К."),
        # «Ст.» — это «старший», а не начало фамилии
        ("Ст. Пряхин А.А.", "Пряхин А.А."),
        ("ст.пр. Гилка В.В.", "Гилка В.В."),
        ("проф.Щербаков М.В.", "Щербаков М.В."),
        ("доц.Смирнов Е.А", "Смирнов Е.А."),
        # полные слова
        ("Доцент Иванов И.И.", "Иванов И.И."),
        ("профессор Петров П.П.", "Петров П.П."),
        ("ассистент Сидоров С.С.", "Сидоров С.С."),
        # учёные степени и заведующий кафедрой
        ("к.т.н. Иванов И.И.", "Иванов И.И."),
        ("д.т.н., проф. Петров П.П.", "Петров П.П."),
        ("к.т.н., доц. Сидорова А.Б.", "Сидорова А.Б."),
        ("д.ф.-м.н. Лебедев В.В.", "Лебедев В.В."),
        ("к.пед.н. Орлова О.О.", "Орлова О.О."),
        ("зав.каф. Шилин А.А.", "Шилин А.А."),
        ("зав. каф. Шилин А.А.", "Шилин А.А."),
        ("зав.каф., д.т.н. Шилин А.А.", "Шилин А.А."),
    ],
)
def test_title_is_cut_only_as_a_whole_word(raw, expected):
    assert clean_name(raw) == expected


def test_initials_are_not_taken_for_a_degree():
    # «К.Т.» перед фамилией на «Н» — это инициалы, а не «к.т.н.»
    assert clean_name("К.Т. Новиков") == "К.Т. Новиков"


def test_single_initial_without_dot_gets_dot():
    assert clean_name("Королева И") == "Королева И."
    assert build_names(["Королева И", "Королева И."]) == {
        "Королева И": "Королева И.",
        "Королева И.": "Королева И.",
    }


# --- ё и е при сведении имён -----------------------------------------------


def test_yo_and_ye_fold_into_one_name():
    names = build_names(["Королёва И.Ю.", "Королева И.Ю."])
    assert len(set(names.values())) == 1
    # из двух написаний остаётся то, где ё поставлена явно
    assert set(names.values()) == {"Королёва И.Ю."}


def test_bare_surname_with_yo_joins_full_name_with_ye():
    names = build_names(["Королёва", "Королева И.Ю."])
    assert names["Королёва"] == "Королева И.Ю."


def test_fold_name_ignores_case_and_yo():
    assert fold_name("Королёва И.Ю.") == fold_name("КОРОЛЕВА И.Ю.")


def test_raws_of_matches_name_through_fold():
    names = build_names(["доц. Королёва И.Ю.", "Королева И.Ю.", "Андреев А.Е."])
    assert sorted(raws_of(names, "Королева И.Ю.")) == ["Королева И.Ю.", "доц. Королёва И.Ю."]
    assert raws_of(names, "Нет Таких Н.Н.") == []


# --- справочник считает пары так же, как расписание преподавателя ----------


def row_of(item: Lesson) -> tuple:
    """Строка справочника для пары: те же поля, что в ключе teacher_json."""
    return (
        item.teacher,
        item.subject,
        item.week,
        item.weekday,
        item.slot_from,
        item.slot_to,
        item.start_time,
        item.end_time,
        item.lesson_type,
        item.room,
        tuple(sorted(d.on_date for d in item.dates)),
    )


def test_labs_with_different_dates_are_two_in_directory_too():
    # в расписании это две пары — в справочнике должно быть так же
    lessons = [
        lesson(1, [date(2026, 9, 15)], kind=LessonType.lab),
        lesson(2, [date(2026, 9, 29)], kind=LessonType.lab),
    ]
    schedule = teacher_json(
        "Королева И.Ю.", [(item, f"САПР-1.{item.id}") for item in lessons], today=date(2026, 9, 15)
    )
    names = build_names(["доц. Королева И.Ю."])
    summary = summarize([row_of(item) for item in lessons], names)["Королева И.Ю."].json()
    assert schedule["teacher"]["lessons"] == 2
    assert summary["count"] == 2


def test_stream_lecture_with_equal_dates_is_one_in_directory():
    lessons = [lesson(11, DAYS), lesson(12, DAYS), lesson(13, DAYS)]
    names = build_names(["доц. Королева И.Ю."])
    assert summarize([row_of(i) for i in lessons], names)["Королева И.Ю."].json()["count"] == 1


def test_directory_key_distinguishes_every_field_of_the_schedule_key():
    base = lesson(1, DAYS)
    other_slot_to = lesson(2, DAYS)
    other_slot_to.slot_to = base.slot_to + 1
    other_time = lesson(3, DAYS)
    other_time.end_time = "19:00"
    other_kind = lesson(4, DAYS, kind=LessonType.lab)
    other_room = lesson(5, DAYS)
    other_room.room = "В-209"
    same_place = lesson(6, DAYS)
    items = [base, other_slot_to, other_time, other_kind, other_room, same_place]
    names = build_names(["доц. Королева И.Ю."])
    rows = [row_of(i) for i in items]
    # шесть строк, пять разных пар: шестая слита с первой
    assert summarize(rows, names)["Королева И.Ю."].json()["count"] == 5
    schedule = teacher_json(
        "Королева И.Ю.", [(i, f"G{i.id}") for i in items], today=date(2026, 9, 15)
    )
    assert schedule["teacher"]["lessons"] == 5


def test_short_rows_without_extra_fields_still_work():
    # прежняя пятёрка полей по-прежнему принимается
    names = build_names(["Королева И.Ю."])
    rows = [("Королева И.Ю.", "Предмет", 1, 2, 9), ("Королева И.Ю.", "Предмет", 1, 2, 9)]
    assert summarize(rows, names)["Королева И.Ю."].json()["count"] == 1


def test_subjects_are_counted_by_unique_pairs_not_by_rows():
    names = build_names(["Королева И.Ю."])
    stream = [("Королева И.Ю.", "Лекция потока", 1, 2, 9) for _ in range(5)]  # пять групп, одна пара
    own = [
        ("Королева И.Ю.", "Своя дисциплина", 1, 3, 5),
        ("Королева И.Ю.", "Своя дисциплина", 2, 3, 5),
    ]
    summary = summarize(stream + own, names)["Королева И.Ю."].json()
    # у потока пара одна, у своей дисциплины две: она идёт первой
    assert summary["subjects"] == ["Своя дисциплина", "Лекция потока"]
    assert summary["count"] == 3


def test_subjects_with_equal_counts_are_ordered_by_name():
    names = build_names(["Королева И.Ю."])
    rows = [
        ("Королева И.Ю.", "Ботаника", 1, 1, 1),
        ("Королева И.Ю.", "Алгебра", 1, 2, 1),
    ]
    first = summarize(rows, names)["Королева И.Ю."].json()["subjects"]
    second = summarize(rows[::-1], names)["Королева И.Ю."].json()["subjects"]
    assert first == second == ["Алгебра", "Ботаника"]


# --- запросы: детерминизм ---------------------------------------------------


def _sql(stmt) -> str:
    from sqlalchemy.dialects import postgresql

    return str(stmt.compile(dialect=postgresql.dialect()))


def test_teacher_lessons_are_ordered_with_id_as_last_key():
    sql = _sql(teacher_lessons_stmt(["Королева И.Ю."]))
    order = sql.split("ORDER BY", 1)[1]
    assert order.split(",")[-1].strip() == "lessons.id"


def test_directory_query_returns_dates_and_is_ordered():
    sql = _sql(directory_stmt())
    assert "array_agg" in sql
    assert "GROUP BY lessons.id" in sql
    assert "ORDER BY lessons.id" in sql
    assert "lessons.group_id = " not in sql
    assert "lessons.group_id = " in _sql(directory_stmt(7))
