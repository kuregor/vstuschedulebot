"""Личные настройки приложения: что бот соглашается хранить.

Запуск:  python -m pytest tests -q
"""
from __future__ import annotations

import pytest

from bot.webapp.api import TEACHER_NAME_MAX, clean_prefs


def test_known_settings_pass_as_is():
    prefs = {"teacher": "Королева И.Ю."}
    assert clean_prefs(prefs) == prefs


def test_empty_teacher_means_own_group():
    assert clean_prefs({"teacher": ""}) == {"teacher": ""}


def test_unknown_keys_and_wrong_types_are_dropped():
    assert clean_prefs({"teacher": 5, "admin": True}) == {}


def test_removed_setting_from_an_old_app_is_dropped():
    """«Реальные пары» больше не выбираются, но старая версия в кэше их пришлёт."""
    assert clean_prefs({"real": True, "teacher": "И"}) == {"teacher": "И"}


PICK = {"id": 244, "faculty": "ФЭВТ", "url": "https://x/1 курс.xls", "name": "САПР-1.4"}


def test_each_level_keeps_its_own_group():
    both = {"pick_master": PICK, "pick_bachelor": {**PICK, "id": 9, "name": "ИВТ-160"}}
    assert clean_prefs(both) == both
    # лишнее внутри не хранится
    assert clean_prefs({"pick_master": {**PICK, "x": 1}}) == {"pick_master": PICK}


@pytest.mark.parametrize(
    "bad",
    [None, [], "САПР", {**PICK, "id": "244"}, {**PICK, "id": True}, {**PICK, "id": 0},
     {**PICK, "id": 2**31}, {**PICK, "name": ""}, {**PICK, "url": ""}, {**PICK, "url": "x" * 501},
     {**PICK, "name": "Я" * 33}, {**PICK, "faculty": None}, {"id": 1}],
)  # fmt: skip
def test_broken_pick_is_dropped_but_the_rest_is_kept(bad):
    assert clean_prefs({"pick_master": bad, "teacher": "И"}) == {"teacher": "И"}


def test_not_an_object_gives_nothing():
    assert clean_prefs(None) == {}
    assert clean_prefs(["teacher", "И"]) == {}


def test_teacher_is_trimmed_but_not_renamed():
    # имя приходит из справочника уже сведённым — сервер его не переписывает
    assert clean_prefs({"teacher": "  доц. Королева И. Ю  "}) == {
        "teacher": "доц. Королева И. Ю"
    }
    assert len(clean_prefs({"teacher": "Я" * 500})["teacher"]) == TEACHER_NAME_MAX
