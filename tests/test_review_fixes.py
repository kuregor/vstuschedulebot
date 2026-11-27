"""Исправления по ревью стыков: настройки отвязанной группы, быстрый повтор
обхода сайта только для временных сбоев, отпечаток каталога преподавателей,
уборка отработавших напоминаний.

Базы здесь нет: сессии и выборки подменяются заглушками.

Запуск:  python -m pytest tests -q
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import time
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot import main as app_main
from bot.config import settings
from bot.db.models import Group, Lesson, LessonNote, ProgramLevel, ScheduleSource, User
from bot.services import (
    import_service,
    notes_service,
    notify_service,
    source_service,
    teacher_service,
)
from bot.services.import_service import ImportRejected
from bot.services.source_service import STATUS_ERROR, STATUS_OK
from bot.webapp import server
from bot.webapp.api import settings_json, source_of_group

TOKEN = "123456:TEST-TOKEN"


def init_data(user_id: int = 42) -> str:
    """initData с настоящей подписью Telegram."""
    pairs = {
        "auth_date": str(int(time.time())),
        "query_id": "AAA",
        "user": json.dumps({"id": user_id, "first_name": "Тест"}, ensure_ascii=False),
    }
    check_string = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


def run(coro):
    return asyncio.run(coro)


# --- 1. настройки у человека с группой, которую убрали из файла ------------------


def make_source(sid: int, *, faculty="ФЭВТ", course=1, level=ProgramLevel.master, **over):
    base = dict(
        id=sid,
        url=f"https://www.vstu.ru/upload/{sid}.xls",
        dep="fevt",
        dep_title="Факультет электроники и вычислительной техники",
        faculty=faculty,
        program_level=level,
        course=course,
        title=f"{course} курс",
        file_name=f"{sid}.xls",
        enabled=True,
        status=STATUS_OK,
        message="",
        groups_count=0,
        lessons_count=0,
    )
    base.update(over)
    return ScheduleSource(**base)


def make_group(gid: int, name="ИВТ-1", *, source_id=None, level=ProgramLevel.master,
               faculty="ФЭВТ", course=1) -> Group:
    return Group(
        id=gid, name=name, program_level=level, faculty=faculty, course=course,
        source_id=source_id,
    )


def test_attached_group_finds_its_source_by_id():
    sources = [make_source(1), make_source(2, course=2)]
    assert source_of_group(sources, make_group(7, source_id=2)) is sources[1]


def test_detached_group_finds_source_by_level_faculty_and_course():
    sources = [
        make_source(1),
        make_source(2, course=2),
        make_source(3, faculty="ФАТ"),
        make_source(4, level=ProgramLevel.bachelor),
    ]
    assert source_of_group(sources, make_group(7, source_id=None)) is sources[0]


def test_detached_group_with_empty_faculty_matches_empty_faculty():
    sources = [make_source(1, faculty=""), make_source(2, faculty="ФЭВТ")]
    group = make_group(7, faculty=None)
    assert source_of_group(sources, group) is sources[0]


def test_ambiguous_match_gives_no_source():
    # два файла с одним уровнем, факультетом и курсом: гадать не станем
    sources = [make_source(1), make_source(2)]
    assert source_of_group(sources, make_group(7)) is None


def test_stale_source_id_falls_back_to_the_match():
    sources = [make_source(1)]
    assert source_of_group(sources, make_group(7, source_id=99)) is sources[0]


def test_no_group_no_source():
    assert source_of_group([make_source(1)], None) is None


def test_settings_json_uses_the_given_source():
    sources = [make_source(1)]
    group = make_group(7, source_id=None)
    data = settings_json(sources, [group], group, selected_source=sources[0])
    assert data["selected"]["url"] == sources[0].url
    assert data["selected"]["level"] == "master"
    assert data["selected"]["faculty"] == "ФЭВТ"
    assert data["selected"]["group_id"] == 7


def _client_get(path: str):
    async def go():
        headers = {"X-Telegram-Init-Data": init_data(42)}
        async with TestClient(TestServer(server.create_app())) as client:
            resp = await client.get(path, headers=headers)
            return resp.status, await resp.text()

    return asyncio.run(go())


@contextlib.contextmanager
def signed_in():
    old_token = settings.bot_token
    old_insecure = settings.webapp_allow_insecure
    object.__setattr__(settings, "bot_token", TOKEN)
    object.__setattr__(settings, "webapp_allow_insecure", False)
    try:
        yield
    finally:
        object.__setattr__(settings, "bot_token", old_token)
        object.__setattr__(settings, "webapp_allow_insecure", old_insecure)


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def settings_stubs(monkeypatch, sources, selected, listed):
    """Подмена выборок handle_settings; `listed` — группы файла по его id."""
    monkeypatch.setattr(server, "SessionLocal", _Session)
    asked: list[int] = []

    async def list_sources(session):
        return sources

    async def groups_of_source(session, source_id):
        asked.append(source_id)
        return list(listed.get(source_id, []))

    async def get_user(session, telegram_id):
        return SimpleNamespace(group=selected, group_id=selected.id, notify=True)

    monkeypatch.setattr(server.sources_svc, "list_sources", list_sources)
    monkeypatch.setattr(server.sources_svc, "groups_of_source", groups_of_source)
    monkeypatch.setattr(server.svc, "get_user", get_user)
    return asked


def test_settings_of_a_detached_group_show_its_file_and_the_group(monkeypatch):
    source = make_source(1)
    other = make_group(8, "ИВТ-2", source_id=1)
    gone = make_group(7, "ИВТ-1", source_id=None)
    asked = settings_stubs(monkeypatch, [source], gone, {1: [other]})

    with signed_in():
        status, text = _client_get("/api/settings")

    body = json.loads(text)
    assert status == 200
    assert asked == [1]  # список групп взят у найденного по совпадению файла
    assert body["selected"]["url"] == source.url
    assert body["selected"]["level"] == "master"
    assert body["selected"]["faculty"] == "ФЭВТ"
    # убранная из файла группа стоит первой, остальные следом
    assert [g["id"] for g in body["groups"]] == [7, 8]


def test_settings_do_not_duplicate_a_group_that_is_in_the_list(monkeypatch):
    source = make_source(1)
    mine = make_group(7, "ИВТ-1", source_id=1)
    other = make_group(8, "ИВТ-2", source_id=1)
    settings_stubs(monkeypatch, [source], mine, {1: [mine, other]})

    with signed_in():
        _, text = _client_get("/api/settings")

    assert [g["id"] for g in json.loads(text)["groups"]] == [7, 8]


def test_settings_without_any_matching_file_still_list_the_group(monkeypatch):
    gone = make_group(7, "ИВТ-1", source_id=None, faculty="НЕТ")
    asked = settings_stubs(monkeypatch, [make_source(1)], gone, {})

    with signed_in():
        _, text = _client_get("/api/settings")

    body = json.loads(text)
    assert asked == []
    assert [g["id"] for g in body["groups"]] == [7]
    assert body["selected"]["group_id"] == 7


# --- 2. быстрый повтор только для временных сбоев --------------------------------


def _status_error(status: int) -> aiohttp.ClientResponseError:
    return aiohttp.ClientResponseError(request_info=None, history=(), status=status)


@pytest.mark.parametrize(
    "exc",
    [
        aiohttp.ClientError("обрыв"),
        aiohttp.ClientConnectionError("нет связи"),
        OSError("сеть"),
        asyncio.TimeoutError(),
        TimeoutError(),
        _status_error(500),
        _status_error(503),
    ],
)
def test_temporary_failures_are_retried_soon(exc):
    assert import_service.is_temporary_failure(exc) is True


@pytest.mark.parametrize(
    "exc",
    [
        ImportRejected("Файл слишком большой (> 20 МБ)"),
        ImportRejected("По ссылке не книга Excel"),
        ValueError("Не найдены блоки дней недели"),
        zipfile.BadZipFile("повреждён"),
        _status_error(404),
        _status_error(403),
        RuntimeError("внутренняя ошибка"),
    ],
)
def test_permanent_failures_are_not_retried_soon(exc):
    assert import_service.is_temporary_failure(exc) is False


class LoadSession:
    """Сессия-заглушка для load_source: хранит один источник."""

    def __init__(self, source):
        self.source = source

    async def scalar(self, stmt):
        return self.source

    async def commit(self):
        pass

    async def rollback(self):
        pass


def load_with_error(monkeypatch, error):
    source = make_source(1, etag="E", last_modified="L", date_basis=import_service.dates_basis())
    session = LoadSession(source)

    async def fake_import(_session, url, etag="", last_modified="", **kw):
        raise error

    monkeypatch.setattr(source_service, "import_from_url", fake_import)
    return run(source_service.load_source(session, source))


def test_load_source_marks_a_network_failure_as_temporary(monkeypatch):
    row = load_with_error(monkeypatch, aiohttp.ClientError("обрыв"))
    assert row.status == STATUS_ERROR
    assert row.retry_soon is True


def test_load_source_marks_a_broken_file_as_permanent(monkeypatch):
    row = load_with_error(monkeypatch, ImportRejected("В файле не найдено ни одной пары"))
    assert row.status == STATUS_ERROR
    assert row.retry_soon is False


class _Ctx:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def forget_rejected():
    source_service._rejected_at.clear()
    yield
    source_service._rejected_at.clear()


def refresh_stubs(monkeypatch, outcomes: dict[str, bool | None]):
    """outcomes: адрес -> True (временный сбой), False (постоянный), None (успех)."""
    rows = [SimpleNamespace(url=u, status=STATUS_ERROR, fetched_at=None) for u in outcomes]
    loaded: list[str] = []

    async def fake_list(_session):
        return rows

    async def fake_get(_session, url):
        return SimpleNamespace(url=url, etag="", last_modified="", status=STATUS_ERROR)

    async def fake_load(_session, source):
        loaded.append(source.url)
        outcome = outcomes[source.url]
        if outcome is None:
            return SimpleNamespace(url=source.url, etag="E", last_modified="", status=STATUS_OK)
        return SimpleNamespace(
            url=source.url, etag="", last_modified="", status=STATUS_ERROR, retry_soon=outcome
        )

    monkeypatch.setattr(source_service, "SessionLocal", lambda: _Ctx())
    monkeypatch.setattr(source_service, "list_sources", fake_list)
    monkeypatch.setattr(source_service, "get_source", fake_get)
    monkeypatch.setattr(source_service, "load_source", fake_load)
    return loaded


def test_report_separates_temporary_and_permanent_failures(monkeypatch):
    refresh_stubs(monkeypatch, {"a": True, "b": False, "c": False, "d": None})

    report = run(source_service.refresh_all(timedelta(hours=6)))

    assert (report.checked, report.failed, report.rejected) == (4, 1, 2)


def test_rejected_file_is_not_downloaded_again_within_the_period(monkeypatch):
    loaded = refresh_stubs(monkeypatch, {"a": True, "b": False})

    run(source_service.refresh_all(timedelta(hours=6)))
    loaded.clear()
    second = run(source_service.refresh_all(timedelta(hours=6)))

    assert loaded == ["a"]  # битый b ждёт обычного периода, временный a — повтора
    assert (second.checked, second.failed, second.rejected) == (1, 1, 0)


def test_rejected_file_is_retried_after_the_period(monkeypatch):
    loaded = refresh_stubs(monkeypatch, {"b": False})

    run(source_service.refresh_all(timedelta(hours=6)))
    source_service._rejected_at["b"] -= 7 * 3600
    loaded.clear()
    run(source_service.refresh_all(timedelta(hours=6)))

    assert loaded == ["b"]


def patch_round(monkeypatch, report):
    monkeypatch.setattr(app_main, "SessionLocal", lambda: _Ctx())

    async def sync(session, force=False):
        return []

    async def refresh(max_age):
        return report

    monkeypatch.setattr(source_service, "sync_catalog", sync)
    monkeypatch.setattr(source_service, "refresh_all", refresh)


def test_permanently_broken_files_wait_for_the_normal_period(monkeypatch):
    patch_round(monkeypatch, source_service.RefreshReport(checked=5, changed=1, rejected=2))
    assert run(app_main._refresh_round()) == app_main.settings.refresh_hours * 3600


def test_temporary_failure_is_retried_soon_even_with_rejected_files(monkeypatch):
    patch_round(
        monkeypatch, source_service.RefreshReport(checked=5, changed=1, failed=1, rejected=2)
    )
    assert run(app_main._refresh_round()) == app_main.REFRESH_RETRY_SECONDS


# --- 3. отпечаток каталога преподавателей ----------------------------------------


class StampSession:
    """execute возвращает заранее заданные строки; запрос запоминается."""

    def __init__(self, rows):
        self.rows = rows
        self.stmts: list = []

    async def execute(self, stmt):
        self.stmts.append(stmt)
        return list(self.rows)


NOW = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
LATER = NOW + timedelta(hours=7)


def stamp_of(*rows):
    session = StampSession(rows)
    return run(teacher_service.catalog_stamp(session)), session


def test_catalog_stamp_asks_for_fetched_at():
    _, session = stamp_of()
    assert "schedule_sources.fetched_at" in str(session.stmts[0])


def test_catalog_stamp_changes_with_fetched_at_when_site_sends_no_validators():
    first, _ = stamp_of((1, "", "", "basis", 100, NOW))
    second, _ = stamp_of((1, "", "", "basis", 100, LATER))
    assert first != second


def test_catalog_stamp_ignores_fetched_at_when_validators_exist():
    first, _ = stamp_of((1, "E1", "", "basis", 100, NOW), (2, "", "LM", "basis", 5, NOW))
    second, _ = stamp_of((1, "E1", "", "basis", 100, LATER), (2, "", "LM", "basis", 5, LATER))
    assert first == second


def test_catalog_stamp_changes_with_etag():
    first, _ = stamp_of((1, "E1", "", "basis", 100, NOW))
    second, _ = stamp_of((1, "E2", "", "basis", 100, NOW))
    assert first != second


def test_catalog_stamp_survives_missing_fetched_at():
    stamp, _ = stamp_of((1, "", "", "basis", 100, None))
    assert stamp


# --- 4/5. напоминания: уборка отработавших строк -----------------------------------


class ReminderSession:
    def __init__(self):
        self.events: list[str] = []

    async def execute(self, stmt, *a, **kw):
        self.events.append("update")
        return SimpleNamespace(rowcount=1)

    async def commit(self):
        self.events.append("commit")


class _SessionCtx:
    def __init__(self, session):
        self.session = session

    def __call__(self):
        return self

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *exc):
        return False


def reminder_note(nid: int = 1) -> LessonNote:
    return LessonNote(
        id=nid, telegram_id=500 + nid, group_id=1, on_date=date(2026, 10, 6),
        slot_from=1, subject_key="физика", text="",
        remind_at=datetime.now(timezone.utc) - timedelta(minutes=5), remind_sent=False,
    )


def reminder_stubs(monkeypatch, session, notes, send):
    monkeypatch.setattr(notify_service, "SessionLocal", _SessionCtx(session))

    async def due(_session, now):
        return notes

    async def lesson_of(_session, _note):
        return (
            Group(id=1, name="ИВТ-1"),
            Lesson(weekday=2, start_time="08:30", subject="Физика", room="101"),
        )

    async def purge(_session, telegram_id=None):
        session.events.append("purge")

    async def no_sleep(*a, **kw):
        return None

    monkeypatch.setattr(notes_service, "due", due)
    monkeypatch.setattr(notes_service, "lesson_of", lesson_of)
    monkeypatch.setattr(notes_service, "purge_spent", purge)
    monkeypatch.setattr(notify_service.button_service, "send", send)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)


def test_sent_reminders_are_purged_and_committed_at_the_end(monkeypatch):
    async def send(bot, chat_id, text):
        return None

    session = ReminderSession()
    reminder_stubs(monkeypatch, session, [reminder_note()], send)

    assert run(notify_service.send_reminders(None)) == 1

    assert session.events == ["update", "commit", "purge", "commit"]


def test_no_purge_in_a_round_where_nothing_was_sent(monkeypatch):
    # заблокированный получатель: круг пустой, лишнего DELETE не делаем
    from aiogram.exceptions import TelegramForbiddenError

    async def send(bot, chat_id, text):
        raise TelegramForbiddenError(method=None, message="Forbidden: bot was blocked by the user")

    session = ReminderSession()
    reminder_stubs(monkeypatch, session, [reminder_note()], send)
    run(notify_service.send_reminders(None))

    assert "purge" not in session.events


def test_no_purge_when_nothing_was_due(monkeypatch):
    async def send(bot, chat_id, text):
        raise AssertionError("нечего слать")

    session = ReminderSession()
    reminder_stubs(monkeypatch, session, [], send)

    assert run(notify_service.send_reminders(None)) == 0
    assert session.events == []


def test_no_purge_when_every_claim_was_lost(monkeypatch):
    async def send(bot, chat_id, text):
        raise AssertionError("напоминание уже не наше")

    class LostClaims(ReminderSession):
        async def execute(self, stmt, *a, **kw):
            self.events.append("update")
            return SimpleNamespace(rowcount=0)

    session = LostClaims()
    reminder_stubs(monkeypatch, session, [reminder_note()], send)
    run(notify_service.send_reminders(None))

    assert "purge" not in session.events


def test_failing_purge_does_not_lose_the_sent_count(monkeypatch):
    async def send(bot, chat_id, text):
        return None

    session = ReminderSession()
    reminder_stubs(monkeypatch, session, [reminder_note()], send)

    async def broken(_session, telegram_id=None):
        raise RuntimeError("база моргнула")

    monkeypatch.setattr(notes_service, "purge_spent", broken)

    assert run(notify_service.send_reminders(None)) == 1


# --- 4. docstring рассылки говорит правду; 6. комментарий compose ------------------

ROOT = Path(__file__).resolve().parents[1]


def test_send_pending_docstring_names_the_outage_trade_off():
    doc = notify_service.send_pending.__doc__
    assert "OUTAGE_LIMIT" in doc
    assert "никогда" in doc


def test_compose_comment_does_not_promise_to_finish_the_import():
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "дописать начатый импорт" not in text
    lines = text.splitlines()
    at = next(i for i, row in enumerate(lines) if row.strip().startswith("stop_grace_period"))
    block = []
    while at and lines[at - 1].strip().startswith("#"):  # комментарий над строкой целиком
        at -= 1
        block.append(lines[at])
    assert block
    assert "отменяет" in " ".join(block)
