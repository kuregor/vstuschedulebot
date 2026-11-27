"""Сравнение расписаний: подгруппы, порядок строк и массовый сдвиг дат.

Запуск:  python -m pytest tests -q
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date

from bot.parsing.dates import ORIGIN_FILE
from bot.services import changes
from bot.services.changes import LessonSig, compare, without_mass_date_shift

TODAY = date(2026, 9, 10)


def sig(**over) -> LessonSig:
    base = dict(
        week=1,
        weekday=2,
        slot_from=2,
        slot_label="2",
        start="10:10",
        end="11:45",
        subject="Физика",
        teacher="Иванов И.И.",
        room="101",
        kind="lab",
        dates=("2026-09-15", "2026-10-13"),
        origin=ORIGIN_FILE,
    )
    base.update(over)
    return LessonSig(**base)


# --- подгруппы: несколько пар под одним ключом ---------------------------------


def test_subgroups_in_another_order_are_no_change():
    # две подгруппы в одном слоте; база отдала их в другом порядке, чем файл
    first, second = sig(room="101"), sig(room="102", teacher="Петров П.П.")
    assert compare([first, second], [second, first]) == []


def test_one_subgroup_room_change_is_one_edit():
    first, second = sig(room="101"), sig(room="102")
    # новая «101» превратилась в «103», а «102» осталась — но порядок другой
    diff = compare([first, second], [second, sig(room="103")])
    assert [c.kind for c in diff] == ["edit"]
    assert diff[0].details == ("аудитория 101 → 103",)


def test_exact_matches_win_over_neighbours():
    # без точных совпадений в первую очередь получилось бы «101 → 102» и «102 → 101»
    old = [sig(room="101"), sig(room="102"), sig(room="103")]
    new = [sig(room="103"), sig(room="101"), sig(room="104")]
    diff = compare(old, new)
    assert [c.details for c in diff] == [("аудитория 102 → 104",)]


def test_leftovers_are_paired_by_fewest_differences():
    old = [sig(room="101", teacher="А"), sig(room="102", teacher="Б")]
    new = [sig(room="102", teacher="В"), sig(room="105", teacher="А")]
    diff = compare(old, new)
    # «101/А» ближе к «105/А» (одно отличие), «102/Б» — к «102/В»
    assert sorted(c.details for c in diff) == [
        ("аудитория 101 → 105",),
        ("преподаватель Б → В",),
    ]


def test_extra_subgroup_is_addition_not_edit():
    first = sig(room="101")
    diff = compare([first], [first, sig(room="102")])
    assert [c.kind for c in diff] == ["add"]


# --- порядок строк в снимке ---------------------------------------------------


def test_snapshot_query_has_a_fixed_order():
    seen = []

    class Session:
        async def execute(self, stmt):
            seen.append(str(stmt))
            return []

    asyncio.run(changes.snapshot(Session(), [1]))
    assert "ORDER BY" in seen[0]


# --- массовый сдвиг дат -------------------------------------------------------


def _shifted_group(total: int = 6) -> tuple[list[LessonSig], list[LessonSig]]:
    old = [sig(subject=f"Предмет {i}", slot_from=i) for i in range(total)]
    new = [
        sig(subject=f"Предмет {i}", slot_from=i, dates=("2026-09-15", "2026-10-20"))
        for i in range(total)
    ]
    return old, new


def test_mass_shift_alone_is_dropped_entirely():
    old, new = _shifted_group()
    diff = compare(old, new, today=TODAY, with_dates=True)
    assert without_mass_date_shift(diff, len(new)) == []


def test_one_real_edit_does_not_bring_date_rows_along():
    old, new = _shifted_group()
    new[0] = replace(new[0], room="415")
    diff = compare(old, new, today=TODAY, with_dates=True)
    assert len(diff) == 6

    cleaned = without_mass_date_shift(diff, len(new))
    assert len(cleaned) == 1
    assert cleaned[0].details == ("аудитория 101 → 415",)
    assert cleaned[0].dates == ""  # и дата у правки настоящей пары тоже не едет


def test_real_additions_and_removals_survive_a_mass_shift():
    old, new = _shifted_group()
    new.append(sig(subject="Новый предмет", slot_from=9, dates=("2026-09-15",)))
    old.append(sig(subject="Старый предмет", slot_from=8))
    diff = compare(old, new, today=TODAY, with_dates=True)
    cleaned = without_mass_date_shift(diff, len(new))
    assert sorted(c.kind for c in cleaned) == ["add", "remove"]


def test_single_transfer_is_kept():
    old, new = _shifted_group(total=15)
    new = new[:1] + old[1:]
    diff = compare(old, new, today=TODAY, with_dates=True)
    assert without_mass_date_shift(diff, 15) == diff
    assert diff[0].dates == "перенос 13.10 → 20.10"
