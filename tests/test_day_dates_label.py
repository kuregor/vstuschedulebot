"""Подпись дня в шапке карточки: даты дня недели в текущем месяце."""

from datetime import date

from bot.webapp.api import _day_dates_label

START, END = date(2026, 9, 1), date(2026, 12, 27)


def test_current_month():
    # 27.11.2026: вторники 1-й недели в ноябре — 10 и 24
    assert _day_dates_label(1, 2, START, END, date(2026, 11, 27)) == "10 · 24 ноя"


def test_before_semester_takes_first_month():
    assert _day_dates_label(1, 2, START, END, date(2026, 8, 15)) == "01 · 15 · 29 сен"


def test_after_semester_takes_last_month():
    assert _day_dates_label(1, 2, START, END, date(2027, 1, 20)) == "08 · 22 дек"
