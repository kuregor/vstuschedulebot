"""Личные настройки приложения: что бот соглашается хранить.

Запуск:  python -m pytest tests -q
"""
from __future__ import annotations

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


def test_not_an_object_gives_nothing():
    assert clean_prefs(None) == {}
    assert clean_prefs(["teacher", "И"]) == {}


def test_teacher_is_trimmed_but_not_renamed():
    # имя приходит из справочника уже сведённым — сервер его не переписывает
    assert clean_prefs({"teacher": "  доц. Королева И. Ю  "}) == {
        "teacher": "доц. Королева И. Ю"
    }
    assert len(clean_prefs({"teacher": "Я" * 500})["teacher"]) == TEACHER_NAME_MAX
