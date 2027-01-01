"""Какому семестру принадлежит файл расписания — по самому файлу.

Расписание нового семестра учебный отдел кладёт по тем же ссылкам, что и
старое, и по одному файлу: в январе у одних факультетов уже весна, у других ещё
осень. Поэтому границы семестра у каждого файла свои, а SEMESTER_START и
SEMESTER_END из настроек относятся только к тому семестру, который ими назван.

Семестр узнаётся по числам в колонках месяцев. Сами месяцы говорят, осень это
или весна, а год виден по дням недели: 8 февраля — понедельник в 2027-м, но
воскресенье в 2026-м. Шапке («на II семестр 2026-2027») верить можно меньше: её
забывают поправить, — поэтому она запасная, когда чисел в файле нет.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta

SPRING, AUTUMN = 1, 2
# Какая доля чисел должна попасть на свой день недели, чтобы году поверить.
# Не все: перенесённые из-за праздников занятия стоят не в свой день.
MIN_WEEKDAY_MATCH = 0.6


@dataclass(frozen=True)
class Semester:
    start: date
    end: date

    @property
    def key(self) -> tuple[int, int]:
        """(год, половина) — по нему семестры сравниваются: весна 2027 раньше осени 2027."""
        return (self.start.year, AUTUMN if self.start.month >= 7 else SPRING)


def _real(year: int, half: int, month: int, day: int) -> date | None:
    try:
        # январь осеннего семестра — уже следующий год
        return date(year + (half == AUTUMN and month < 7), month, day)
    except ValueError:
        return None


def _nominal(key: tuple[int, int]) -> Semester:
    """Обычные границы — когда в файле нет ни одного числа."""
    year, half = key
    if half == AUTUMN:
        return Semester(date(year, 9, 1), date(year, 12, 29))
    monday = date(year, 2, 8)
    monday += timedelta(days=-monday.weekday() % 7)
    return Semester(monday, monday + timedelta(days=17 * 7 - 2))


def detect_semester(
    block_days: list[tuple[int, int, int, int]],
    term: int | None,
    year_start: int | None,
    base: Semester,
) -> Semester:
    """Семестр файла; `base` — семестр из настроек, он же ответ при сомнениях.

    `block_days` — числа из колонок месяцев: (неделя, день недели, месяц,
    число). Совпал семестр с настройками — возвращаются ровно их границы.
    """
    if not block_days:
        if term not in (1, 2) or year_start is None:
            return base
        key = (year_start, AUTUMN) if term == 1 else (year_start + 1, SPRING)
        return base if key == base.key else _nominal(key)

    halves = Counter(AUTUMN if month >= 8 else SPRING for _, _, month, _ in block_days)
    half = halves.most_common(1)[0][0]

    best: tuple[float, int, list[tuple[int, date]]] = (0.0, 0, [])
    # Дни недели в пределах шести лет не повторяются, так что год однозначен
    years = [base.start.year + shift for shift in (0, 1, 2, 3, 4, -1)]
    for year in years:
        days = [
            (week, day_of)
            for week, weekday, month, day in block_days
            if (day_of := _real(year, half, month, day)) and day_of.isoweekday() == weekday
        ]
        share = len(days) / len(block_days)
        if share > best[0]:
            best = (share, year, days)
    share, year, days = best
    if share < MIN_WEEKDAY_MATCH or (year, half) == base.key:
        return base

    start = min(day_of for _, day_of in days)
    end = max(day_of for _, day_of in days)
    # Неделя 1 — та, с которой семестр начинается: от её чётности считаются все
    # остальные. Если в файле занятия открывает неделя 2, семестр начат неделей
    # раньше, просто в первую неделю пар ещё нет.
    monday = start - timedelta(days=start.weekday())
    odd = sum(1 for week, d in days if ((d - monday).days // 7 % 2 == 0) == (week == 1))
    if odd * 2 < len(days):
        start = monday - timedelta(days=7)
    return Semester(start, end)
