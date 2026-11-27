"""Исправления веб-слоя: проверка initData, вход API, заголовки, лимиты, конфиг.

Запросы идут через настоящее приложение aiohttp (`create_app`), а база
заменена заглушкой: проверки входа обязаны срабатывать до неё, и заглушка
роняет тест, если обработчик дошёл до базы там, где не должен.

Запуск:  python -m pytest tests -q
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot import config as config_module
from bot.config import ConfigError, Settings, settings
from bot.db.models import Group, ProgramLevel, ScheduleSource
from bot.webapp import auth, public_url, server
from bot.webapp.api import (
    SOURCE_MESSAGE_MAX,
    etag_matches,
    schedule_etag,
    source_json,
)
from bot.webapp.auth import (
    InitDataError,
    InitDataExpiredError,
    parse_init_data,
    user_id_from_init_data,
)

TOKEN = "123456:TEST-TOKEN"
ROOT = Path(__file__).resolve().parents[1]


# ── вспомогательное ────────────────────────────────────────────────────


def sign(pairs: dict[str, str], token: str = TOKEN) -> str:
    """initData с настоящей подписью под произвольными полями."""
    check_string = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    signed = dict(pairs)
    signed["hash"] = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode(signed)


def init_data(user_id: int = 42, auth_date: int | None = None, **extra: str) -> str:
    pairs = {
        "auth_date": str(int(time.time()) if auth_date is None else auth_date),
        "query_id": "AAA",
        "user": json.dumps({"id": user_id, "first_name": "Тест"}, ensure_ascii=False),
        **extra,
    }
    return sign(pairs)


@contextlib.contextmanager
def patched_settings(**values):
    """Settings заморожены — правим в обход и возвращаем как было."""
    old = {name: getattr(settings, name) for name in values}
    for name, value in values.items():
        object.__setattr__(settings, name, value)
    try:
        yield
    finally:
        for name, value in old.items():
            object.__setattr__(settings, name, value)


class NoDatabase:
    """Вместо сессии: любое обращение к базе — ошибка теста."""

    async def __aenter__(self):
        raise AssertionError("обработчик дошёл до базы, хотя вход неверен")

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def app_state(monkeypatch):
    """Подписанный вход включён, база запрещена, счётчики частоты чисты."""
    monkeypatch.setattr(server, "SessionLocal", NoDatabase)
    server.SOURCE_LIMITER.reset()
    server.DIRECTORY_LIMITER.reset()
    with patched_settings(bot_token=TOKEN, webapp_allow_insecure=False):
        yield
    server.SOURCE_LIMITER.reset()
    server.DIRECTORY_LIMITER.reset()


def use_session(monkeypatch):
    monkeypatch.setattr(server, "SessionLocal", FakeSession)


def call(method: str, path: str, *, headers=None, **kwargs):
    """Один запрос к приложению -> (статус, тело текстом, заголовки)."""

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            resp = await client.request(method, path, headers=headers, **kwargs)
            return resp.status, await resp.text(), resp.headers

    return asyncio.run(run())


def signed(user_id: int = 42) -> dict[str, str]:
    return {"X-Telegram-Init-Data": init_data(user_id)}


def post(path: str, body, user_id: int = 42, **kwargs):
    return call("POST", path, headers=signed(user_id), json=body, **kwargs)


def post_raw(path: str, raw: bytes, user_id: int = 42):
    headers = {**signed(user_id), "Content-Type": "application/json"}
    return call("POST", path, headers=headers, data=raw)


# ── 1. auth.py ─────────────────────────────────────────────────────────


def test_non_ascii_hash_is_init_data_error_not_type_error():
    forged = init_data().replace("hash=", "hash=%D1%8F")  # «я» в начале подписи
    with pytest.raises(InitDataError):
        parse_init_data(forged, TOKEN)


def test_surrogates_in_init_data_are_rejected():
    with pytest.raises(InitDataError):
        parse_init_data("auth_date=1&hash=\udcff", TOKEN)


def test_missing_auth_date_is_rejected():
    raw = sign({"user": json.dumps({"id": 1}), "query_id": "A"})
    with pytest.raises(InitDataError, match="времени запуска"):
        parse_init_data(raw, TOKEN)


@pytest.mark.parametrize("bad", ["abc", "", "1.5", "-5", "0"])
def test_garbage_auth_date_is_rejected(bad):
    raw = sign({"auth_date": bad, "user": json.dumps({"id": 1})})
    with pytest.raises(InitDataError):
        parse_init_data(raw, TOKEN)


def test_auth_date_from_the_future_is_rejected():
    raw = init_data(auth_date=int(time.time()) + 3600)
    with pytest.raises(InitDataError, match="в будущем"):
        parse_init_data(raw, TOKEN)


def test_small_clock_skew_is_tolerated():
    raw = init_data(auth_date=int(time.time()) + 60)
    assert user_id_from_init_data(raw, TOKEN) == 42


@pytest.mark.parametrize("user", ["[1, 2]", "5", '"x"', "null", "true"])
def test_user_that_is_not_an_object_is_rejected(user):
    raw = sign({"auth_date": str(int(time.time())), "user": user})
    with pytest.raises(InitDataError):
        user_id_from_init_data(raw, TOKEN)


@pytest.mark.parametrize("uid", ["true", '"7"', "1.5", "0", "-3", str(2**63)])
def test_user_id_must_be_a_positive_bigint(uid):
    raw = sign({"auth_date": str(int(time.time())), "user": '{"id": %s}' % uid})
    with pytest.raises(InitDataError):
        user_id_from_init_data(raw, TOKEN)


def test_expired_init_data_has_its_own_error_with_reason():
    old = init_data(auth_date=int(time.time()) - auth.MAX_AGE_SECONDS - 10)
    with pytest.raises(InitDataExpiredError) as caught:
        parse_init_data(old, TOKEN)
    assert caught.value.reason == "expired"
    assert InitDataError.reason == ""


def test_empty_bot_token_never_validates():
    # с пустым токеном секрет известен всем: подпись подделал бы любой
    with pytest.raises(InitDataError):
        parse_init_data(sign({"auth_date": str(int(time.time()))}, token=""), "")


# ── 2. server: initData только из заголовка; 401 с причиной ───────────


def test_init_data_in_query_is_not_accepted():
    status, _, _ = call("GET", "/api/prefs?init_data=" + init_data())
    assert status == 401


def test_missing_init_data_is_plain_text_401():
    status, body, headers = call("GET", "/api/prefs")
    assert status == 401
    assert body == "Откройте приложение через Telegram"
    assert headers["Content-Type"].startswith("text/plain")


def test_bad_signature_is_plain_text_401_without_reason():
    status, body, headers = call(
        "GET", "/api/prefs", headers={"X-Telegram-Init-Data": "auth_date=1&hash=abc"}
    )
    assert status == 401
    assert headers["Content-Type"].startswith("text/plain")
    assert body.startswith("Проверка Telegram не пройдена")


def test_non_ascii_hash_header_gives_401_not_500():
    status, _, _ = call(
        "GET", "/api/prefs", headers={"X-Telegram-Init-Data": "auth_date=1&hash=яяя"}
    )
    assert status == 401


def test_expired_init_data_gives_401_json_with_reason():
    old = init_data(auth_date=int(time.time()) - auth.MAX_AGE_SECONDS - 10)
    status, body, headers = call("GET", "/api/prefs", headers={"X-Telegram-Init-Data": old})
    assert status == 401
    assert headers["Content-Type"].startswith("application/json")
    payload = json.loads(body)
    assert payload["reason"] == "expired"
    assert "устарели" in payload["error"] and payload["message"] == payload["error"]


def test_insecure_mode_lets_garbage_through_as_guest():
    with patched_settings(webapp_allow_insecure=True):
        status, body, _ = call(
            "GET", "/api/prefs", headers={"X-Telegram-Init-Data": "auth_date=1&hash=яяя"}
        )
    assert status == 200 and json.loads(body) == {"prefs": None}


# ── 3. вход API: 400 вместо 500 ────────────────────────────────────────


@pytest.mark.parametrize(
    "path", ["/api/source", "/api/group", "/api/notify", "/api/prefs", "/api/note", "/api/reminder"]
)
@pytest.mark.parametrize(
    "raw", [b"", b"{not json", b"\xff\xfe", b"[1, 2]", b"null", b'"text"', b"5", b"[" * 5000]
)
def test_broken_or_non_object_body_is_400(path, raw):
    status, body, _ = post_raw(path, raw)
    assert status == 400, (path, raw[:20], body)


@pytest.mark.parametrize(
    "group_id", [None, "abc", "", "1e3", "1_0", "-1", 0, -5, 1.5, True, [1], {"a": 1}, 2**31, 2**70]
)
def test_group_id_must_be_a_positive_int32(group_id):
    status, _, _ = post("/api/group", {"group_id": group_id})
    assert status == 400


def test_group_id_missing_is_400_not_group_zero():
    status, _, _ = post("/api/group", {})
    assert status == 400


def test_unknown_group_is_404(monkeypatch):
    use_session(monkeypatch)

    async def no_group(session, group_id):
        return None

    async def must_not_save(*args):
        raise AssertionError("несуществующую группу сохранили")

    monkeypatch.setattr(server.svc, "get_group", no_group)
    monkeypatch.setattr(server.svc, "set_user_group", must_not_save)
    status, _, _ = post("/api/group", {"group_id": 999})
    assert status == 404


def test_known_group_is_saved(monkeypatch):
    use_session(monkeypatch)
    saved = []

    async def a_group(session, group_id):
        return Group(id=group_id, name="АБВ-1", program_level=ProgramLevel.bachelor)

    async def save(session, user_id, group_id):
        saved.append((user_id, group_id))

    monkeypatch.setattr(server.svc, "get_group", a_group)
    monkeypatch.setattr(server.svc, "set_user_group", save)
    status, body, _ = post("/api/group", {"group_id": "7"}, user_id=55)
    assert status == 200 and json.loads(body) == {"ok": True, "saved": True}
    assert saved == [(55, 7)]


@pytest.mark.parametrize("query", ["group_id=abc", "group_id=-1", "group_id=99999999999", "group_id=1.5"])
@pytest.mark.parametrize("path", ["/api/schedule", "/api/notes", "/api/teachers"])
def test_group_id_in_query_is_validated(path, query):
    status, _, _ = call("GET", f"{path}?{query}", headers=signed())
    assert status == 400


@pytest.mark.parametrize(
    "body",
    [
        {"date": "2026-10-05", "text": "x"},  # нет lesson_id
        {"lesson_id": "abc", "date": "2026-10-05", "text": "x"},
        {"lesson_id": 2**40, "date": "2026-10-05", "text": "x"},
        {"lesson_id": 0, "date": "2026-10-05", "text": "x"},
        {"lesson_id": True, "date": "2026-10-05", "text": "x"},
        {"lesson_id": 1, "text": "x"},  # нет даты
        {"lesson_id": 1, "date": None, "text": "x"},
        {"lesson_id": 1, "date": 20261005, "text": "x"},
        {"lesson_id": 1, "date": "вчера", "text": "x"},
    ],
)
@pytest.mark.parametrize("path", ["/api/note", "/api/reminder"])
def test_note_and_reminder_need_lesson_and_date(path, body):
    status, _, _ = post(path, body)
    assert status == 400


@pytest.mark.parametrize("text", [None, 5, ["a"], {"a": 1}, True])
def test_note_text_must_be_a_string(text):
    status, _, _ = post("/api/note", {"lesson_id": 1, "date": "2026-10-05", "text": text})
    assert status == 400


def test_note_text_missing_is_400_and_not_a_silent_delete():
    status, _, _ = post("/api/note", {"lesson_id": 1, "date": "2026-10-05"})
    assert status == 400


def test_note_with_empty_text_reaches_the_service(monkeypatch):
    use_session(monkeypatch)
    calls = []

    async def set_text(session, user_id, lesson_id, on_date, text):
        calls.append((user_id, lesson_id, on_date, text))
        return True

    monkeypatch.setattr(server.notes_svc, "set_text", set_text)
    status, _, _ = post("/api/note", {"lesson_id": 3, "date": "2026-10-05", "text": ""}, user_id=9)
    assert status == 200
    assert calls == [(9, 3, date(2026, 10, 5), "")]


def future(**delta) -> str:
    return (datetime.now() + timedelta(**delta)).strftime("%Y-%m-%dT%H:%M")


@pytest.mark.parametrize(
    "at",
    [
        "0001-01-01T00:00",
        "9999-12-31T23:59",
        "9999-12-31T23:59:59+14:00",
        "не время",
        "2020-01-01T09:00",  # в прошлом
        future(days=-1),
        future(days=400),  # дальше года
        12345,
        ["2026-12-01T09:00"],
        True,
    ],
)
def test_reminder_with_bad_time_is_400(at):
    status, _, _ = post("/api/reminder", {"lesson_id": 1, "date": "2026-10-05", "at": at})
    assert status == 400


@pytest.mark.parametrize("at", ["", None])
def test_reminder_can_be_cleared(monkeypatch, at):
    use_session(monkeypatch)
    calls = []

    async def set_reminder(session, user_id, lesson_id, on_date, when):
        calls.append(when)
        return True

    monkeypatch.setattr(server.notes_svc, "set_reminder", set_reminder)
    status, _, _ = post("/api/reminder", {"lesson_id": 1, "date": "2026-10-05", "at": at})
    assert status == 200 and calls == [None]


def test_reminder_in_the_near_future_is_saved_with_a_timezone(monkeypatch):
    use_session(monkeypatch)
    calls = []

    async def set_reminder(session, user_id, lesson_id, on_date, when):
        calls.append(when)
        return True

    monkeypatch.setattr(server.notes_svc, "set_reminder", set_reminder)
    status, _, _ = post(
        "/api/reminder", {"lesson_id": 1, "date": "2026-10-05", "at": future(days=2)}
    )
    assert status == 200
    assert calls[0].tzinfo is not None


@pytest.mark.parametrize("on", ["false", "true", "0", 1, 0, None, [], "да"])
def test_notify_accepts_only_a_real_bool(on):
    status, _, _ = post("/api/notify", {"on": on})
    assert status == 400


def test_notify_without_the_flag_is_400():
    status, _, _ = post("/api/notify", {})
    assert status == 400


def test_notify_false_is_saved_as_false(monkeypatch):
    use_session(monkeypatch)
    saved = []

    async def set_notify(session, user_id, on):
        saved.append((user_id, on))

    monkeypatch.setattr(server.svc, "set_user_notify", set_notify)
    status, body, _ = post("/api/notify", {"on": False}, user_id=5)
    assert status == 200 and json.loads(body)["on"] is False
    assert saved == [(5, False)]


def test_source_url_must_be_a_string_of_sane_length():
    assert post("/api/source", {"url": ["x"]})[0] == 400
    assert post("/api/source", {"url": 5})[0] == 400
    assert post("/api/source", {"url": ""})[0] == 400
    assert post("/api/source", {"url": "u" * 501})[0] == 400


def test_teacher_name_is_limited_to_128_chars():
    status, _, _ = call("GET", "/api/teacher?name=" + "Я" * 129, headers=signed())
    assert status == 400
    status, _, _ = call("GET", "/api/teacher?name=" + "Я" * 5000, headers=signed())
    assert status == 400


def test_teacher_name_is_required():
    assert call("GET", "/api/teacher", headers=signed())[0] == 400


def test_request_body_size_is_capped():
    big = json.dumps({"on": True, "pad": "x" * 200_000}).encode()
    status, _, _ = post_raw("/api/notify", big)
    assert status == 413


# ── 9. GET /api/schedule ничего не пишет ──────────────────────────────


def schedule_stubs(monkeypatch, stamp="s"):
    use_session(monkeypatch)
    group = Group(id=3, name="АБВ-1", program_level=ProgramLevel.bachelor, source_id=1)

    async def get_group(session, group_id):
        return group

    async def source_stamp(session, source_id):
        return stamp

    async def never(*args, **kwargs):
        raise AssertionError("GET /api/schedule записал выбор группы")

    monkeypatch.setattr(server.svc, "get_group", get_group)
    monkeypatch.setattr(server.svc, "source_stamp", source_stamp)
    monkeypatch.setattr(server.svc, "set_user_group", never)
    monkeypatch.setattr(server.svc, "get_user", never)
    return group


def test_get_schedule_does_not_change_the_saved_group(monkeypatch):
    group = schedule_stubs(monkeypatch)
    etag = schedule_etag(group, "s", date.today())
    status, _, headers = call(
        "GET", "/api/schedule?group_id=3", headers={**signed(), "If-None-Match": etag}
    )
    assert status == 304 and headers["ETag"] == etag


def test_not_modified_understands_lists_and_weak_tags(monkeypatch):
    group = schedule_stubs(monkeypatch)
    etag = schedule_etag(group, "s", date.today())
    for header in (f'W/{etag}', f'"zzz", {etag}', f'"zzz",W/{etag} , "yyy"', "*"):
        status, _, _ = call(
            "GET", "/api/schedule?group_id=3", headers={**signed(), "If-None-Match": header}
        )
        assert status == 304, header


# ── 8. etag_matches ───────────────────────────────────────────────────


def test_etag_matches_variants():
    tag = '"abc123"'
    assert etag_matches('"abc123"', tag)
    assert etag_matches('W/"abc123"', tag)
    assert etag_matches('"x", "abc123"', tag)
    assert etag_matches('"x",W/"abc123",  "y"', tag)
    assert etag_matches("*", tag)
    assert not etag_matches('"abc1234"', tag)
    assert not etag_matches('"x", "y"', tag)
    assert not etag_matches("abc123", tag)  # без кавычек это не ETag
    assert not etag_matches("", tag)
    assert not etag_matches(None, tag)


# ── 10. заголовки ──────────────────────────────────────────────────────


def test_security_headers_on_api_and_errors():
    status, _, headers = call("GET", "/api/health")
    assert status == 200
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "no-referrer"
    # ответ об ошибке уходит исключением — заголовки нужны и ему
    status, _, headers = call("GET", "/api/prefs")
    assert status == 401
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Cache-Control"] == "private, no-store"
    assert call("GET", "/api/нет-такой")[2]["X-Content-Type-Options"] == "nosniff"


def test_index_has_csp_that_keeps_the_page_working():
    status, body, headers = call("GET", "/", headers={"Accept-Encoding": "gzip"})
    assert status == 200
    csp = headers["Content-Security-Policy"]
    index = (ROOT / "webapp" / "index.html").read_text(encoding="utf-8")
    # страница ссылается на Google Fonts и держит onload в <link> — без этого она ломается
    assert "fonts.googleapis.com" in index and "https://fonts.googleapis.com" in csp
    assert "https://fonts.gstatic.com" in csp
    assert "script-src 'self' 'unsafe-inline'" in csp
    assert "style-src 'self' 'unsafe-inline'" in csp
    assert "connect-src 'self'" in csp
    assert "object-src 'none'" in csp
    assert "frame-ancestors" not in csp
    assert "Accept-Encoding" in headers["Vary"]


def test_personal_answers_are_never_stored(monkeypatch):
    use_session(monkeypatch)

    async def no_user(session, user_id):
        return None

    monkeypatch.setattr(server.svc, "get_user", no_user)
    status, _, headers = call("GET", "/api/prefs", headers=signed())
    assert status == 200 and headers["Cache-Control"] == "private, no-store"
    status, _, headers = call("GET", "/api/notes", headers=signed())
    assert status == 200 and headers["Cache-Control"] == "private, no-store"


def test_static_files_vary_on_encoding():
    status, _, headers = call("GET", "/static/app.css?v=1", headers={"Accept-Encoding": "gzip"})
    assert status == 200
    assert "Accept-Encoding" in headers["Vary"]
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert "immutable" in headers["Cache-Control"]


# ── 11. ограничение частоты ───────────────────────────────────────────


def test_rate_limiter_counts_per_key_and_recovers():
    now = [1000.0]
    limiter = server.RateLimiter(limit=2, window=60, clock=lambda: now[0])
    assert limiter.retry_after("a") == 0
    assert limiter.retry_after("a") == 0
    wait = limiter.retry_after("a")
    assert 1 <= wait <= 61
    assert limiter.retry_after("b") == 0  # у другого человека свой счётчик
    now[0] += 61
    assert limiter.retry_after("a") == 0


def test_rate_limiter_forgets_cold_keys():
    now = [0.0]
    limiter = server.RateLimiter(limit=1, window=10, clock=lambda: now[0])
    limiter.PRUNE_ABOVE = 10
    for key in range(50):
        limiter.retry_after(key)
    now[0] += 100
    limiter.retry_after("новый")
    assert len(limiter._hits) < 5


def teacher_stubs(monkeypatch, lessons_calls):
    use_session(monkeypatch)

    async def stamp(session):
        return "stamp"

    async def lessons(session, name):
        lessons_calls.append(name)
        return []

    monkeypatch.setattr(server.teacher_svc, "catalog_stamp", stamp)
    monkeypatch.setattr(server.teacher_svc, "lessons_of_teacher", lessons)


def test_teacher_endpoint_is_throttled_on_cache_miss(monkeypatch):
    calls: list = []
    teacher_stubs(monkeypatch, calls)
    monkeypatch.setattr(server.DIRECTORY_LIMITER, "limit", 3)

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            out = []
            for _ in range(5):
                resp = await client.get("/api/teacher?name=Иванов", headers=signed())
                out.append((resp.status, resp.headers.get("Retry-After")))
            return out

    results = asyncio.run(run())
    assert [s for s, _ in results] == [404, 404, 404, 429, 429]
    assert results[3][1].isdigit() and int(results[3][1]) >= 1
    assert len(calls) == 3  # за лимитом тяжёлая выборка не запускалась


def test_teacher_304_does_not_use_up_the_limit(monkeypatch):
    calls: list = []
    teacher_stubs(monkeypatch, calls)
    monkeypatch.setattr(server.DIRECTORY_LIMITER, "limit", 1)
    etag = server.teacher_etag("Иванов", "stamp", date.today())

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            statuses = []
            for _ in range(4):
                resp = await client.get(
                    "/api/teacher?name=Иванов", headers={**signed(), "If-None-Match": etag}
                )
                statuses.append(resp.status)
            resp = await client.get("/api/teacher?name=Иванов", headers=signed())
            statuses.append(resp.status)
            return statuses

    assert asyncio.run(run()) == [304, 304, 304, 304, 404]
    assert calls == ["Иванов"]


def source_stubs(monkeypatch, status):
    use_session(monkeypatch)
    source = ScheduleSource(
        id=1, url="https://x/y.xls", dep="d", program_level=ProgramLevel.bachelor, status=status
    )
    enabled: list = []

    async def get_source(session, url):
        return source if url == source.url else None

    async def set_enabled(session, url, value):
        enabled.append(url)
        return source

    async def groups(session, source_id):
        return []

    monkeypatch.setattr(server.sources_svc, "get_source", get_source)
    monkeypatch.setattr(server.sources_svc, "set_enabled", set_enabled)
    monkeypatch.setattr(server.sources_svc, "groups_of_source", groups)
    return enabled


def test_guest_cannot_start_a_download(monkeypatch):
    enabled = source_stubs(monkeypatch, "new")
    with patched_settings(webapp_allow_insecure=True):
        status, _, _ = call("POST", "/api/source", json={"url": "https://x/y.xls"})
    assert status == 403
    assert enabled == []


def test_guest_can_still_look_at_a_loaded_source(monkeypatch):
    enabled = source_stubs(monkeypatch, "ok")
    with patched_settings(webapp_allow_insecure=True):
        status, body, _ = call("POST", "/api/source", json={"url": "https://x/y.xls"})
    assert status == 200 and "groups" in json.loads(body)
    assert enabled == []  # гость общий выбор файла не меняет


def test_download_of_a_new_source_is_throttled(monkeypatch):
    enabled = source_stubs(monkeypatch, "new")
    monkeypatch.setattr(server.SOURCE_LIMITER, "limit", 2)

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            out = []
            for _ in range(4):
                resp = await client.post(
                    "/api/source", json={"url": "https://x/y.xls"}, headers=signed()
                )
                out.append(resp.status)
            other = await client.post(
                "/api/source", json={"url": "https://x/y.xls"}, headers=signed(77)
            )
            return out, other.status

    statuses, other = asyncio.run(run())
    assert statuses == [200, 200, 429, 429]
    assert other == 200  # лимит на человека, а не общий
    assert len(enabled) == 3


def test_loaded_source_is_not_throttled(monkeypatch):
    source_stubs(monkeypatch, "ok")
    monkeypatch.setattr(server.SOURCE_LIMITER, "limit", 1)

    async def run():
        async with TestClient(TestServer(server.create_app())) as client:
            return [
                (
                    await client.post(
                        "/api/source", json={"url": "https://x/y.xls"}, headers=signed()
                    )
                ).status
                for _ in range(4)
            ]

    assert asyncio.run(run()) == [200] * 4


def test_unknown_source_is_404(monkeypatch):
    source_stubs(monkeypatch, "ok")
    assert post("/api/source", {"url": "https://x/нет.xls"})[0] == 404


# ── 12. config.py ──────────────────────────────────────────────────────


def fresh(monkeypatch, **env) -> Settings:
    for name in ("SEMESTER_START", "SEMESTER_END", "SCHEDULE_REFRESH_HOURS", "WEBAPP_PORT"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return Settings()


def test_defaults_agree_with_env_example(monkeypatch):
    example = {}
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        if line.startswith(("SEMESTER_START=", "SEMESTER_END=")):
            name, _, value = line.partition("=")
            example[name] = value
    current = fresh(monkeypatch)
    assert current.semester_start == example["SEMESTER_START"]
    assert current.semester_end == example["SEMESTER_END"]


@pytest.mark.parametrize(
    "start,end,needle",
    [
        ("01.09.2026", "2026-12-29", "SEMESTER_START"),
        ("2026-09-01", "конец", "SEMESTER_END"),
        ("2026-13-01", "2026-12-29", "SEMESTER_START"),
        ("2026-12-29", "2026-09-01", "позже"),
        ("2026-09-01", "2028-12-29", "400"),
        ("", "2026-12-29", "SEMESTER_START"),
    ],
)
def test_bad_semester_stops_startup_with_a_clear_message(monkeypatch, start, end, needle):
    with pytest.raises(ConfigError, match=needle):
        fresh(monkeypatch, SEMESTER_START=start, SEMESTER_END=end)


def test_one_day_semester_is_allowed(monkeypatch):
    current = fresh(monkeypatch, SEMESTER_START="2026-09-01", SEMESTER_END="2026-09-01")
    assert current.semester_start == current.semester_end


@pytest.mark.parametrize(
    "name,value",
    [
        ("SCHEDULE_REFRESH_HOURS", "шесть"),
        ("SCHEDULE_REFRESH_HOURS", "1.5"),
        ("WEBAPP_PORT", "восемьдесят"),
        ("WEBAPP_PORT", "0"),
        ("WEBAPP_PORT", "70000"),
    ],
)
def test_bad_numbers_name_the_variable(monkeypatch, name, value):
    with pytest.raises(ConfigError, match=name):
        fresh(monkeypatch, **{name: value})


def test_refresh_hours_is_at_least_one(monkeypatch):
    assert fresh(monkeypatch, SCHEDULE_REFRESH_HOURS="0").refresh_hours == 1


def test_config_error_is_a_value_error():
    assert issubclass(config_module.ConfigError, ValueError)


# ── 13. public_url.py ──────────────────────────────────────────────────


@pytest.fixture
def clean_warnings():
    public_url._warned.clear()
    yield
    public_url._warned.clear()


def test_https_url_wins(clean_warnings, tmp_path):
    published = tmp_path / "url"
    published.write_text("https://tunnel.example\n", encoding="utf-8")
    with patched_settings(webapp_url="https://fixed.example/", webapp_url_file=str(published)):
        assert public_url.current() == "https://fixed.example/"


@pytest.mark.parametrize("bad", ["http://fixed.example", "ftp://x", "fixed.example", "https://", "https://a b"])
def test_non_https_fixed_url_is_dropped_with_a_single_warning(clean_warnings, tmp_path, caplog, bad):
    published = tmp_path / "url"
    published.write_text("https://tunnel.example", encoding="utf-8")
    with patched_settings(webapp_url=bad, webapp_url_file=str(published)):
        with caplog.at_level(logging.WARNING, logger="bot.webapp.public_url"):
            # зовут каждые 5 секунд — предупреждение должно быть одно
            assert [public_url.current() for _ in range(3)] == ["https://tunnel.example"] * 3
    warnings = [r for r in caplog.records if "WEBAPP_URL" in r.getMessage()]
    assert len(warnings) == 1


def test_non_https_fixed_url_without_tunnel_gives_nothing(clean_warnings, tmp_path):
    with patched_settings(
        webapp_url="http://fixed.example", webapp_url_file=str(tmp_path / "нет-файла")
    ):
        assert public_url.current() == ""


def test_published_file_with_non_utf8_bytes_is_ignored(tmp_path):
    published = tmp_path / "url"
    published.write_bytes(b"https://\xff\xfe\x80")
    with patched_settings(webapp_url="", webapp_url_file=str(published)):
        assert public_url.current() == ""


def test_published_file_must_hold_one_https_address(tmp_path):
    published = tmp_path / "url"
    with patched_settings(webapp_url="", webapp_url_file=str(published)):
        published.write_text("http://tunnel.example", encoding="utf-8")
        assert public_url.current() == ""
        published.write_text("https://tunnel.example\nhttps://other", encoding="utf-8")
        assert public_url.current() == ""
        published.write_text("  https://tunnel.example \n", encoding="utf-8")
        assert public_url.current() == "https://tunnel.example"


# ── 14. текст ошибки источника ─────────────────────────────────────────


def a_source(status: str, message: str) -> ScheduleSource:
    return ScheduleSource(
        url="https://x/y.xls",
        dep="d",
        program_level=ProgramLevel.bachelor,
        status=status,
        message=message,
    )


def test_error_message_of_a_source_is_capped():
    out = source_json(a_source("error", "Ф" * 5000))["message"]
    assert len(out) == SOURCE_MESSAGE_MAX and out.endswith("…")


def test_short_error_message_is_untouched():
    assert source_json(a_source("error", "сайт не отвечает"))["message"] == "сайт не отвечает"


def test_message_is_hidden_unless_the_source_failed():
    assert source_json(a_source("ok", "предупреждение"))["message"] == ""
