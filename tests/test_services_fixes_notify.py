"""Рассылка: что считать отказом, что повторять, как отмечать отправленное.

Запуск:  python -m pytest tests -q
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from sqlalchemy.dialects import postgresql

from bot.db.models import Group, Lesson, LessonNote, ScheduleChange
from bot.services import notify_service, notes_service


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """Паузы не ждём, но запоминаем."""
    slept: list[float] = []

    async def fake_sleep(seconds, *a, **kw):
        slept.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return slept


class FakeSession:
    def __init__(self, rows=None, claims=None):
        self.rows = rows or []
        self.claims = list(claims or [])  # rowcount очередных UPDATE
        self.commit_log: list[list[tuple]] = []
        self.updates: list = []

    async def scalars(self, stmt):
        return list(self.rows)

    async def execute(self, stmt, *a, **kw):
        self.updates.append(stmt)
        count = self.claims.pop(0) if self.claims else 1
        return SimpleNamespace(rowcount=count)

    async def commit(self):
        self.commit_log.append([(r.id, getattr(r, "notified", None)) for r in self.rows])


class SessionCtx:
    def __init__(self, session):
        self.session = session

    def __call__(self):
        return self

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *exc):
        return False


def change(cid: int, group_id: int = 1) -> ScheduleChange:
    return ScheduleChange(
        id=cid,
        group_id=group_id,
        summary=f"текст {cid}",
        count=1,
        notified=False,
        created_at=datetime.now(timezone.utc),
    )


def install(monkeypatch, session, recipients, send):
    monkeypatch.setattr(notify_service, "SessionLocal", SessionCtx(session))

    async def fake_recipients(_session, group_id):
        return recipients[group_id] if isinstance(recipients, dict) else list(recipients)

    monkeypatch.setattr(notify_service, "_recipients", fake_recipients)
    monkeypatch.setattr(notify_service.button_service, "send", send)


def forbidden():
    return TelegramForbiddenError(method=None, message="Forbidden: bot was blocked by the user")


def network():
    return TelegramNetworkError(method=None, message="Request timeout error")


# --- 4. различие отказов --------------------------------------------------------


def test_blocked_user_is_not_retried_and_change_is_done(monkeypatch):
    calls = []

    async def send(bot, chat_id, text):
        calls.append(chat_id)
        raise forbidden()

    session = FakeSession([change(1)])
    install(monkeypatch, session, [10], send)

    assert run(notify_service.send_pending(None)) == 0

    assert calls == [10]  # повтор отказу не поможет
    assert session.rows[0].notified is True


def test_chat_not_found_is_final_too(monkeypatch):
    calls = []

    async def send(bot, chat_id, text):
        calls.append(chat_id)
        raise TelegramBadRequest(method=None, message="Bad Request: chat not found")

    session = FakeSession([change(1)])
    install(monkeypatch, session, [10], send)
    run(notify_service.send_pending(None))

    assert calls == [10]
    assert session.rows[0].notified is True


def test_unparsable_text_is_dropped_without_retries(monkeypatch):
    calls = []

    async def send(bot, chat_id, text):
        calls.append(chat_id)
        raise TelegramBadRequest(
            method=None, message="Bad Request: can't parse entities: Unsupported start tag"
        )

    session = FakeSession([change(1)])
    install(monkeypatch, session, [10, 11], send)
    run(notify_service.send_pending(None))

    assert calls == [10, 11]
    assert session.rows[0].notified is True  # вечно повторять тот же текст незачем


def test_flood_wait_is_waited_out_and_message_is_delivered(monkeypatch, no_sleep):
    attempts = []

    async def send(bot, chat_id, text):
        attempts.append(1)
        if len(attempts) == 1:
            raise TelegramRetryAfter(method=None, message="Too Many Requests", retry_after=2)

    session = FakeSession([change(1)])
    install(monkeypatch, session, [10], send)

    assert run(notify_service.send_pending(None)) == 1

    assert len(attempts) == 2
    assert 2 in no_sleep  # подождали ровно сколько просили
    assert session.rows[0].notified is True


def test_flood_wait_is_capped(monkeypatch, no_sleep):
    async def send(bot, chat_id, text):
        raise TelegramRetryAfter(method=None, message="Too Many Requests", retry_after=3600)

    session = FakeSession([change(1)])
    install(monkeypatch, session, [10], send)
    run(notify_service.send_pending(None))

    assert max(no_sleep) <= notify_service.MAX_RETRY_AFTER


@pytest.mark.parametrize("make", [network, lambda: TelegramServerError(method=None, message="Bad Gateway")])
def test_network_trouble_is_retried_then_change_stays_queued(monkeypatch, make):
    calls = []

    async def send(bot, chat_id, text):
        calls.append(chat_id)
        raise make()

    session = FakeSession([change(1)])
    install(monkeypatch, session, [10], send)
    assert run(notify_service.send_pending(None)) == 0

    assert len(calls) == notify_service.RETRY_ATTEMPTS
    # никому не дошло — значит, уведомление не потеряно, а ждёт следующего круга
    assert session.rows[0].notified is False
    assert session.commit_log == []


def test_transient_failure_that_recovers_counts_as_sent(monkeypatch):
    calls = []

    async def send(bot, chat_id, text):
        calls.append(1)
        if len(calls) < 3:
            raise network()

    session = FakeSession([change(1)])
    install(monkeypatch, session, [10], send)

    assert run(notify_service.send_pending(None)) == 1
    assert session.rows[0].notified is True


def test_change_is_done_when_at_least_one_person_got_it(monkeypatch):
    async def send(bot, chat_id, text):
        if chat_id == 11:
            raise network()

    session = FakeSession([change(1)])
    install(monkeypatch, session, [10, 11], send)
    run(notify_service.send_pending(None))

    # иначе повтор для одиннадцатого заново разослал бы текст десятому
    assert session.rows[0].notified is True


def test_each_change_is_committed_on_its_own(monkeypatch):
    class Crash(Exception):
        pass

    async def send(bot, chat_id, text):
        if text == "текст 3":
            raise Crash

    session = FakeSession([change(1), change(2), change(3)])
    install(monkeypatch, session, [10], send)

    with pytest.raises(Crash):
        run(notify_service.send_pending(None))

    # падение на третьем: первые два уже зафиксированы и дублей не дадут
    assert session.commit_log[-1] == [(1, True), (2, True), (3, False)]
    assert len(session.commit_log) == 2


def test_outage_stops_the_round_early(monkeypatch):
    calls = []

    async def send(bot, chat_id, text):
        calls.append(chat_id)
        raise network()

    session = FakeSession([change(i, group_id=i) for i in range(1, 9)])
    install(monkeypatch, session, {i: [100 + i] for i in range(1, 9)}, send)
    run(notify_service.send_pending(None))

    limit = notify_service.OUTAGE_LIMIT
    assert len(calls) == limit * notify_service.RETRY_ATTEMPTS
    assert all(not row.notified for row in session.rows)


def test_stale_change_is_marked_without_sending(monkeypatch):
    old = change(1)
    old.created_at = datetime.now(timezone.utc) - timedelta(days=10)

    async def send(bot, chat_id, text):
        raise AssertionError("устаревшее не рассылаем")

    session = FakeSession([old])
    install(monkeypatch, session, [10], send)
    run(notify_service.send_pending(None))

    assert old.notified is True


# --- 5. напоминания --------------------------------------------------------------


def note(nid: int = 1, remind_at: datetime | None = None) -> LessonNote:
    return LessonNote(
        id=nid,
        telegram_id=500 + nid,
        group_id=1,
        on_date=date(2026, 10, 6),
        slot_from=1,
        subject_key="физика",
        text="взять тетрадь",
        remind_at=remind_at or datetime.now(timezone.utc) - timedelta(minutes=5),
        remind_sent=False,
    )


def install_reminders(monkeypatch, session, notes, send, place=True):
    monkeypatch.setattr(notify_service, "SessionLocal", SessionCtx(session))

    async def due(_session, now):
        return notes

    async def lesson_of(_session, _note):
        if not place:
            return None
        return (
            Group(id=1, name="ИВТ-1"),
            Lesson(weekday=2, start_time="08:30", subject="Физика", room="101"),
        )

    monkeypatch.setattr(notes_service, "due", due)
    monkeypatch.setattr(notes_service, "lesson_of", lesson_of)
    monkeypatch.setattr(notify_service.button_service, "send", send)


def test_reminder_is_claimed_only_while_time_is_unchanged(monkeypatch):
    item = note()
    sent = []

    async def send(bot, chat_id, text):
        sent.append(chat_id)

    session = FakeSession(claims=[1])
    install_reminders(monkeypatch, session, [item], send)

    assert run(notify_service.send_reminders(None)) == 1

    claim = session.updates[0].compile(dialect=postgresql.dialect())
    sql = str(claim)
    assert sql.startswith("UPDATE lesson_notes SET remind_sent")
    assert "lesson_notes.remind_at =" in sql  # условие на прочитанное время
    assert "lesson_notes.remind_sent IS false" in sql
    assert item.remind_at in claim.params.values()


def test_rescheduled_reminder_is_not_sent_and_not_marked(monkeypatch):
    # пока шли по кругу, человек перенёс напоминание: UPDATE ничего не задел
    sent = []

    async def send(bot, chat_id, text):
        sent.append(chat_id)

    session = FakeSession(claims=[0])
    install_reminders(monkeypatch, session, [note()], send)

    assert run(notify_service.send_reminders(None)) == 0
    assert sent == []
    assert len(session.updates) == 1  # больше ни одной записи по этой строке


def test_deleted_note_does_not_break_the_round(monkeypatch):
    sent = []

    async def send(bot, chat_id, text):
        sent.append(chat_id)

    session = FakeSession(claims=[0, 1])  # первую заметку уже удалили
    install_reminders(monkeypatch, session, [note(1), note(2)], send)

    assert run(notify_service.send_reminders(None)) == 1
    assert sent == [502]


def test_transient_failure_releases_the_claim(monkeypatch):
    async def send(bot, chat_id, text):
        raise network()

    session = FakeSession(claims=[1, 1])
    install_reminders(monkeypatch, session, [note()], send)

    assert run(notify_service.send_reminders(None)) == 0

    assert len(session.updates) == 2
    release = session.updates[1].compile(dialect=postgresql.dialect())
    assert False in release.params.values()  # remind_sent снова False
    assert str(release).count("lesson_notes.remind_at =") == 1


def test_blocked_user_keeps_reminder_marked(monkeypatch):
    async def send(bot, chat_id, text):
        raise forbidden()

    session = FakeSession(claims=[1])
    install_reminders(monkeypatch, session, [note()], send)
    run(notify_service.send_reminders(None))

    assert len(session.updates) == 1  # отметка осталась: напоминание не вернётся


def test_reminder_for_missing_lesson_stays_marked(monkeypatch):
    async def send(bot, chat_id, text):
        raise AssertionError("пары нет — писать нечего")

    session = FakeSession(claims=[1])
    install_reminders(monkeypatch, session, [note()], send, place=False)

    assert run(notify_service.send_reminders(None)) == 0
    assert len(session.updates) == 1
