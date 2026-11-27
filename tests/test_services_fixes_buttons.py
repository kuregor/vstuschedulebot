"""Кнопки приложения: разбор отказов, неполная доставка, гонка со сменой адреса.

Запуск:  python -m pytest tests -q
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from sqlalchemy.dialects import postgresql

from bot.services import button_service
from bot.services.button_service import DONE, FLOOD, GONE, RETRY, verdict


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    slept: list[float] = []

    async def fake_sleep(seconds, *a, **kw):
        slept.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return slept


def bad(text: str) -> TelegramBadRequest:
    return TelegramBadRequest(method=None, message=f"Bad Request: {text}")


# --- в. verdict ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "message to edit not found",
        "message can't be edited",
        "MESSAGE_ID_INVALID",
        "chat not found",
    ],
)
def test_message_is_really_gone(text):
    assert verdict(bad(text)) == GONE


@pytest.mark.parametrize(
    "text",
    [
        "wrong http url specified",
        "BUTTON_URL_INVALID",
        "can't parse reply keyboard markup JSON object",
    ],
)
def test_system_errors_do_not_empty_the_table(text):
    # ошибка в нашем запросе — не повод забывать сообщения
    assert verdict(bad(text)) == RETRY


def test_moved_chat_is_forgotten():
    exc = TelegramMigrateToChat(
        method=None, message="Bad Request: group chat was upgraded", migrate_to_chat_id=-100
    )
    assert verdict(exc) == GONE


def test_bad_token_is_retried_not_forgotten():
    exc = TelegramUnauthorizedError(method=None, message="Unauthorized")
    assert verdict(exc) == RETRY


# --- г. ожидание flood -----------------------------------------------------------------


class EditBot:
    def __init__(self, errors: list[Exception | None]):
        self.errors = list(errors)
        self.edits: list[dict] = []

    async def edit_message_reply_markup(self, **kw):
        self.edits.append(kw)
        error = self.errors.pop(0) if self.errors else None
        if error is not None:
            raise error


def flood(seconds: int) -> TelegramRetryAfter:
    return TelegramRetryAfter(method=None, message="Too Many Requests", retry_after=seconds)


def test_short_flood_wait_is_slept_once(no_sleep):
    bot = EditBot([flood(2), None])
    assert run(button_service._point_message(bot, 1, 5, "https://a")) == DONE
    assert 2 in no_sleep


def test_long_flood_wait_is_not_slept_under_the_lock(no_sleep):
    bot = EditBot([flood(300)])
    assert run(button_service._point_message(bot, 1, 5, "https://a")) == FLOOD
    assert 300 not in no_sleep
    assert len(bot.edits) == 1


def test_second_flood_in_a_row_is_flood_too():
    bot = EditBot([flood(2), flood(2)])
    assert run(button_service._point_message(bot, 1, 5, "https://a")) == FLOOD


class RowsSession:
    """Сессия для point_messages: отдаёт строки и записывает правки."""

    def __init__(self, rows):
        self.rows = rows
        self.executed: list = []
        self.commits = 0

    async def execute(self, stmt):
        self.executed.append(stmt)
        return SimpleNamespace(all=lambda: self.rows)

    async def scalars(self, stmt):
        return []

    async def commit(self):
        self.commits += 1

    def add(self, obj):
        pass

    async def flush(self):
        pass


class Ctx:
    def __init__(self, session):
        self.session = session

    def __call__(self):
        return self

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *exc):
        return False


def test_flood_stops_the_pass_and_reports_incomplete(monkeypatch):
    rows = [(1, 10), (1, 11), (2, 20), (2, 21)]
    session = RowsSession(rows)
    monkeypatch.setattr(button_service, "SessionLocal", Ctx(session))
    bot = EditBot([None, flood(600)])  # первое сообщение переведено, на втором flood

    complete = run(button_service.point_messages(bot, "https://new"))

    assert complete is False
    assert len(bot.edits) == 2  # третье и четвёртое даже не пробовали
    assert session.commits == 1  # уже сделанное зафиксировано
    assert not button_service._lock.locked()


def test_complete_pass_reports_true(monkeypatch):
    session = RowsSession([(1, 10)])
    monkeypatch.setattr(button_service, "SessionLocal", Ctx(session))
    assert run(button_service.point_messages(EditBot([None]), "https://new")) is True


# --- а. неполная доставка меню ---------------------------------------------------------


class MenuBot:
    def __init__(self, failures: dict[int, list[Exception]]):
        self.failures = failures
        self.calls: list[int | None] = []

    async def set_chat_menu_button(self, chat_id=None, menu_button=None):
        self.calls.append(chat_id)
        queue = self.failures.get(chat_id)
        if queue:
            raise queue.pop(0)


def patch_users(monkeypatch, ids):
    monkeypatch.setattr(button_service, "SessionLocal", Ctx(RowsSession([])))

    async def all_ids(_session):
        return ids

    monkeypatch.setattr(button_service.svc, "all_user_ids", all_ids)


def test_menu_delivered_everywhere_is_complete(monkeypatch):
    patch_users(monkeypatch, [1, 2])
    assert run(button_service.point_menu(MenuBot({}), "https://a")) is True


def test_menu_with_network_failure_is_incomplete(monkeypatch):
    patch_users(monkeypatch, [1, 2, 3])
    bot = MenuBot({2: [TelegramNetworkError(method=None, message="timeout")]})

    assert run(button_service.point_menu(bot, "https://a")) is False
    assert 3 in bot.calls  # остальных сбой не остановил


def test_blocked_chat_does_not_make_delivery_incomplete(monkeypatch):
    patch_users(monkeypatch, [1, 2])
    bot = MenuBot(
        {1: [TelegramForbiddenError(method=None, message="Forbidden: bot was blocked")]}
    )
    assert run(button_service.point_menu(bot, "https://a")) is True


def test_menu_flood_wait_is_slept_and_retried_once(monkeypatch, no_sleep):
    patch_users(monkeypatch, [1])
    bot = MenuBot({1: [flood(2)]})

    assert run(button_service.point_menu(bot, "https://a")) is True
    assert 2 in no_sleep
    assert bot.calls.count(1) == 2


# --- б. гонка send/_remember со сменой адреса ------------------------------------------


class RememberSession:
    def __init__(self, known):
        self.known = known
        self.added: list = []
        self.executed: list = []

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        pass

    async def scalars(self, stmt):
        return list(self.known)

    async def execute(self, stmt):
        self.executed.append(stmt)
        return SimpleNamespace(rowcount=1)

    async def commit(self):
        pass


def test_message_remembered_under_a_stale_address_is_repointed(monkeypatch):
    # сообщение ушло с кнопкой на U1, а пока его запоминали, адрес стал U2
    session = RememberSession(known=[7])
    monkeypatch.setattr(button_service, "SessionLocal", Ctx(session))
    monkeypatch.setattr(button_service.public_url, "current", lambda: "https://u2")
    bot = EditBot([None])

    run(button_service._remember(bot, 1, 7, "https://u1"))

    assert len(bot.edits) == 1
    markup = bot.edits[0]["reply_markup"]
    assert markup.inline_keyboard[0][0].web_app.url == "https://u2"
    updates = [
        stmt.compile(dialect=postgresql.dialect())
        for stmt in session.executed
        if str(stmt).startswith("UPDATE app_buttons")
    ]
    assert updates and "https://u2" in updates[0].params.values()


def test_message_on_the_current_address_is_left_alone(monkeypatch):
    session = RememberSession(known=[7])
    monkeypatch.setattr(button_service, "SessionLocal", Ctx(session))
    monkeypatch.setattr(button_service.public_url, "current", lambda: "https://u1")
    bot = EditBot([])

    run(button_service._remember(bot, 1, 7, "https://u1"))

    assert bot.edits == []


def test_failed_repoint_asks_the_watcher_to_walk_the_table_again(monkeypatch):
    session = RememberSession(known=[7])
    monkeypatch.setattr(button_service, "SessionLocal", Ctx(session))
    monkeypatch.setattr(button_service.public_url, "current", lambda: "https://u2")
    button_service.take_recheck()  # сбросить след прошлых тестов
    bot = EditBot([TelegramNetworkError(method=None, message="timeout")])

    run(button_service._remember(bot, 1, 7, "https://u1"))

    assert button_service.take_recheck() is True
    assert button_service.take_recheck() is False  # отметка забирается один раз


def test_repoint_of_a_dead_message_forgets_the_row(monkeypatch):
    session = RememberSession(known=[7])
    monkeypatch.setattr(button_service, "SessionLocal", Ctx(session))
    monkeypatch.setattr(button_service.public_url, "current", lambda: "https://u2")
    bot = EditBot([bad("message to edit not found")])

    run(button_service._remember(bot, 1, 7, "https://u1"))

    assert any(str(stmt).startswith("DELETE FROM app_buttons") for stmt in session.executed)
