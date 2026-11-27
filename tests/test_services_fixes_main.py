"""Фоновые задачи и завершение бота.

Запуск:  python -m pytest tests -q
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from bot import main as app_main
from bot.services import button_service, notify_service, source_service


def run(coro):
    return asyncio.run(coro)


class Stop(BaseException):
    """Останавливает бесконечный цикл в тесте."""


def stop_after(monkeypatch, seconds: float, times: int = 1):
    """Пауза `seconds` в задаче прерывает цикл после `times` кругов; остальные не ждём."""
    left = [times]
    real = asyncio.sleep

    async def fake_sleep(delay, *a, **kw):
        if delay == seconds:
            left[0] -= 1
            if left[0] <= 0:
                raise Stop
        else:
            await real(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)


# --- 6. рассылка: две работы независимы --------------------------------------------------


def test_failing_notifications_do_not_stop_reminders(monkeypatch):
    stop_after(monkeypatch, app_main.NOTIFY_POLL_SECONDS)
    called = []

    async def pending(bot):
        called.append("pending")
        raise RuntimeError("база недоступна")

    async def reminders(bot):
        called.append("reminders")

    monkeypatch.setattr(notify_service, "send_pending", pending)
    monkeypatch.setattr(notify_service, "send_reminders", reminders)

    with pytest.raises(Stop):
        run(app_main._deliver_messages(None))

    assert called == ["pending", "reminders"]


def test_failing_reminders_do_not_stop_notifications(monkeypatch):
    stop_after(monkeypatch, app_main.NOTIFY_POLL_SECONDS, times=2)
    called = []

    async def pending(bot):
        called.append("pending")

    async def reminders(bot):
        called.append("reminders")
        raise RuntimeError("упало")

    monkeypatch.setattr(notify_service, "send_pending", pending)
    monkeypatch.setattr(notify_service, "send_reminders", reminders)

    with pytest.raises(Stop):
        run(app_main._deliver_messages(None))

    assert called == ["pending", "reminders", "pending", "reminders"]


# --- 6. сторож кнопок -------------------------------------------------------------------------


def test_unreadable_address_file_does_not_kill_the_watcher(monkeypatch):
    stop_after(monkeypatch, app_main.POLL_PUBLIC_URL_SECONDS, times=3)
    reads = []

    def current():
        reads.append(1)
        if len(reads) == 1:
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "битый файл")
        return "https://tunnel.example"

    moved = []

    async def point_menu(bot, url):
        moved.append(url)
        return True

    async def point_messages(bot, url):
        return True

    monkeypatch.setattr(app_main.public_url, "current", current)
    monkeypatch.setattr(button_service, "point_menu", point_menu)
    monkeypatch.setattr(button_service, "point_messages", point_messages)

    with pytest.raises(Stop):
        run(app_main._keep_buttons_alive(None))

    assert moved == ["https://tunnel.example"]  # цикл пережил сбой чтения


# --- 14а. повтор неполной доставки -----------------------------------------------------------


def test_url_sync_waits_for_new_address():
    sync = app_main.UrlSync()
    assert sync.due("https://a", now=0) is True
    sync.delivered()
    assert sync.due("https://a", now=1) is False
    assert sync.due("https://b", now=1) is True  # адрес сменился — всё заново


def test_incomplete_delivery_is_retried_with_growing_pause():
    sync = app_main.UrlSync()
    assert sync.due("https://a", now=0)
    sync.failed(now=0)
    first_wait = sync.next_at
    assert first_wait > 0
    assert sync.due("https://a", now=first_wait - 1) is False  # не долбим каждые 5 с
    assert sync.due("https://a", now=first_wait) is True
    sync.failed(now=first_wait)
    assert sync.next_at - first_wait > first_wait  # пауза выросла


def test_url_sync_gives_up_after_limit_but_new_address_resets_it():
    sync = app_main.UrlSync()
    now = 0.0
    for _ in range(app_main.UrlSync.MAX_ATTEMPTS):
        assert sync.due("https://a", now=now)
        sync.failed(now=now)
        now = sync.next_at
    assert sync.due("https://a", now=now + 10_000) is False
    assert sync.due("https://b", now=now + 10_000) is True


def test_incomplete_menu_is_not_marked_delivered(monkeypatch):
    stop_after(monkeypatch, app_main.POLL_PUBLIC_URL_SECONDS, times=3)
    monkeypatch.setattr(app_main.public_url, "current", lambda: "https://a")
    monkeypatch.setattr(app_main, "_now", lambda: 0.0)  # время не идёт
    calls = []

    async def point_menu(bot, url):
        calls.append(url)
        return False

    async def point_messages(bot, url):
        return True

    monkeypatch.setattr(button_service, "point_menu", point_menu)
    monkeypatch.setattr(button_service, "point_messages", point_messages)

    with pytest.raises(Stop):
        run(app_main._keep_buttons_alive(None))

    # неполная доставка не считается доставленной, но и не повторяется каждые 5 секунд
    assert calls == ["https://a"]


# --- 7. обновление расписаний: короткий повтор после сбоя -----------------------------------------


class SessionCtx:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *exc):
        return False


def patch_refresh(monkeypatch, *, catalog_error=None, report=None):
    monkeypatch.setattr(app_main, "SessionLocal", lambda: SessionCtx())

    async def sync(session, force=False):
        if catalog_error:
            raise catalog_error
        return []

    async def refresh(max_age):
        return report or source_service.RefreshReport(checked=3, changed=1, failed=0)

    monkeypatch.setattr(source_service, "sync_catalog", sync)
    monkeypatch.setattr(source_service, "refresh_all", refresh)


def test_normal_round_waits_the_full_period(monkeypatch):
    patch_refresh(monkeypatch)
    assert run(app_main._refresh_round()) == app_main.settings.refresh_hours * 3600


def test_site_failure_is_retried_soon(monkeypatch):
    patch_refresh(monkeypatch, catalog_error=OSError("сайт недоступен"))
    delay = run(app_main._refresh_round())
    assert delay == app_main.REFRESH_RETRY_SECONDS
    assert delay < app_main.settings.refresh_hours * 3600


def test_failed_sources_are_retried_soon(monkeypatch):
    report = source_service.RefreshReport(checked=5, changed=1, failed=2)
    patch_refresh(monkeypatch, report=report)
    assert run(app_main._refresh_round()) == app_main.REFRESH_RETRY_SECONDS


# --- 6. жизненный цикл main() ---------------------------------------------------------------------


class Harness:
    """Подставные Bot, Dispatcher, веб-сервер и движок БД; пишет, что с ними сделали."""

    def __init__(self, monkeypatch, *, webapp_error=None, polling_error=None):
        self.events: list[str] = []
        self.task_states: dict[str, str] = {}
        events = self.events
        harness = self

        class FakeBot:
            def __init__(self, **kw):
                self.session = SimpleNamespace(close=self._close)

            async def _close(self):
                events.append("bot.session.close")

            async def set_my_commands(self, commands):
                events.append("set_commands")

        class FakeDispatcher:
            def include_router(self, router):
                pass

            async def start_polling(self, bot, **kw):
                events.append(f"polling(handle_signals={kw.get('handle_signals', True)})")
                await asyncio.sleep(0)  # дать фоновым задачам стартовать
                if polling_error:
                    raise polling_error

        class FakeRunner:
            async def cleanup(self):
                events.append("runner.cleanup")

        async def fake_webapp():
            await asyncio.sleep(0)  # фоновые задачи успевают стартовать
            if webapp_error:
                raise webapp_error
            return FakeRunner()

        async def fake_init_db():
            events.append("init_db")

        async def forever(name):
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                harness.task_states[name] = "cancelled"
                await asyncio.sleep(0)
                harness.task_states[name] = "finished"
                raise

        async def dispose():
            events.append("engine.dispose")

        monkeypatch.setattr(app_main, "Bot", FakeBot)
        monkeypatch.setattr(app_main, "Dispatcher", FakeDispatcher)
        monkeypatch.setattr(app_main, "start_webapp", fake_webapp)
        monkeypatch.setattr(app_main, "init_db", fake_init_db)
        monkeypatch.setattr(app_main, "engine", SimpleNamespace(dispose=dispose))
        monkeypatch.setattr(app_main, "_keep_buttons_alive", lambda bot: forever("buttons"))
        monkeypatch.setattr(app_main, "_keep_schedules_fresh", lambda: forever("schedules"))
        monkeypatch.setattr(app_main, "_deliver_messages", lambda bot: forever("messages"))


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setattr(app_main, "settings", SimpleNamespace(bot_token="t", refresh_hours=6))


def test_shutdown_waits_for_tasks_and_closes_everything(monkeypatch, token):
    harness = Harness(monkeypatch)

    run(app_main.main())

    # задачи не просто отменены, а дождались своего конца
    assert harness.task_states == {
        "buttons": "finished",
        "schedules": "finished",
        "messages": "finished",
    }
    for event in ("runner.cleanup", "engine.dispose", "bot.session.close"):
        assert event in harness.events
    assert harness.events.index("runner.cleanup") < harness.events.index("engine.dispose")


def test_failed_webapp_start_still_cleans_up(monkeypatch, token):
    harness = Harness(monkeypatch, webapp_error=OSError("порт занят"))

    with pytest.raises(OSError):
        run(app_main.main())

    assert set(harness.task_states.values()) == {"finished"}
    assert "engine.dispose" in harness.events
    assert "bot.session.close" in harness.events


def test_polling_crash_still_cleans_up(monkeypatch, token):
    harness = Harness(monkeypatch, polling_error=RuntimeError("упало"))

    with pytest.raises(RuntimeError):
        run(app_main.main())

    assert "runner.cleanup" in harness.events
    assert "engine.dispose" in harness.events


def test_a_failing_cleanup_step_does_not_skip_the_next(monkeypatch, token):
    harness = Harness(monkeypatch)

    async def broken_cleanup(self):
        raise RuntimeError("не закрылось")

    async def fake_webapp():
        return SimpleNamespace(cleanup=lambda: broken_cleanup(None))

    monkeypatch.setattr(app_main, "start_webapp", fake_webapp)

    run(app_main.main())

    assert "engine.dispose" in harness.events
