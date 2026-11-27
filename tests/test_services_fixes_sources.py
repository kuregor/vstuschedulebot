"""Источники расписания: загрузка файла, сбои, обновление всего каталога.

Базы здесь нет: сессию изображает заглушка, которая помнит порядок вызовов и
ведёт себя как настоящая в тех местах, где нужное поведение зависит от неё
(после сбоя мёртвая до rollback, identity map отдаёт старые атрибуты).

Запуск:  python -m pytest tests -q
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import aiohttp
import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import PendingRollbackError

from bot.db.models import ProgramLevel, ScheduleSource
from bot.services import import_service, source_service, vstu_site
from bot.services.import_service import ImportRejected, failure_reason
from bot.services.source_service import STATUS_ERROR, STATUS_LOADING, STATUS_OK


def make_source(**over) -> ScheduleSource:
    base = dict(
        id=1,
        url="https://www.vstu.ru/upload/a.xls",
        dep="fevt",
        faculty="ФЭВТ",
        program_level=ProgramLevel.bachelor,
        course=1,
        file_name="a.xls",
        status=STATUS_OK,
        etag="E1",
        last_modified="LM1",
        date_basis=import_service.dates_basis(),
        message="",
    )
    base.update(over)
    return ScheduleSource(**base)


class FakeSession:
    """Сессия, которая после «сбоя» мертва до rollback — как настоящая."""

    def __init__(self, source: ScheduleSource, fresh: dict | None = None):
        self.source = source
        self.fresh = fresh or {}  # что на самом деле лежит в базе
        self.broken = False
        self.calls: list[str] = []

    def _alive(self):
        if self.broken:
            raise PendingRollbackError("сессия ждёт rollback")

    async def scalar(self, stmt):
        self._alive()
        self.calls.append("scalar")
        # identity map: без populate_existing атрибуты остаются прежними
        if stmt.get_execution_options().get("populate_existing"):
            for key, value in self.fresh.items():
                setattr(self.source, key, value)
        return self.source

    async def commit(self):
        self._alive()
        self.calls.append("commit")

    async def rollback(self):
        self.broken = False
        self.calls.append("rollback")


def run(coro):
    return asyncio.run(coro)


def patch_import(monkeypatch, session: FakeSession, *, error: Exception | None = None):
    """Подменяет скачивание; запоминает, с чем его вызвали."""
    seen: dict = {}

    async def fake_import(_session, url, etag="", last_modified="", **kw):
        seen.update(etag=etag, last_modified=last_modified, kw=kw)
        if error is not None:
            session.broken = True  # autoflush упал посреди записи пар
            raise error
        download = SimpleNamespace(etag="E2", last_modified="LM2")
        return None, download

    monkeypatch.setattr(source_service, "import_from_url", fake_import)
    return seen


# --- 1. rollback при ошибке ----------------------------------------------------


def test_failed_import_rolls_back_before_anything_else(monkeypatch):
    source = make_source()
    session = FakeSession(source)
    patch_import(monkeypatch, session, error=RuntimeError("половина пар записана"))

    result = run(source_service.load_source(session, source))

    assert result.status == STATUS_ERROR
    after_loading = session.calls[session.calls.index("commit") + 1 :]
    assert after_loading[0] == "rollback"  # первым делом, до любого запроса
    assert session.calls[-1] == "commit"  # ошибка записана, а не застряло «loading»


def test_error_status_survives_a_dead_session(monkeypatch):
    # PendingRollbackError на чтении источника не должен оставить «loading»
    source = make_source()
    session = FakeSession(source)
    patch_import(monkeypatch, session, error=ValueError("не распознан"))

    result = run(source_service.load_source(session, source))

    assert result.status == STATUS_ERROR
    assert result.status != STATUS_LOADING


# --- 8. перечитывание под замком -----------------------------------------------


def test_source_is_really_reread_after_waiting_for_the_lock(monkeypatch):
    # пока ждали замок, другой загрузил файл: в базе etag E-NEW, а в нашем
    # объекте (identity map) всё ещё E-OLD
    source = make_source(status=STATUS_OK, etag="E-OLD", last_modified="LM-OLD")
    session = FakeSession(source, fresh={"etag": "E-NEW", "last_modified": "LM-NEW"})
    seen = patch_import(monkeypatch, session)

    run(source_service.load_source(session, source))

    assert seen["etag"] == "E-NEW"
    assert seen["last_modified"] == "LM-NEW"


# --- 9. смена правил расчёта дат -----------------------------------------------


def test_changed_date_basis_downloads_without_validators(monkeypatch):
    source = make_source(date_basis="2026-01-01|2026-02-01|старая версия")
    session = FakeSession(source)
    seen = patch_import(monkeypatch, session)

    run(source_service.load_source(session, source))

    assert seen["etag"] == "" and seen["last_modified"] == ""


def test_same_date_basis_keeps_validators(monkeypatch):
    source = make_source()
    session = FakeSession(source)
    seen = patch_import(monkeypatch, session)

    run(source_service.load_source(session, source))

    assert seen["etag"] == "E1" and seen["last_modified"] == "LM1"


def test_broken_previous_import_still_ignores_validators(monkeypatch):
    source = make_source(status=STATUS_ERROR)
    session = FakeSession(source)
    seen = patch_import(monkeypatch, session)

    run(source_service.load_source(session, source))

    assert seen["etag"] == ""


# --- 10. текст ошибки для людей --------------------------------------------------


def test_timeout_has_a_readable_reason():
    assert "вовремя" in failure_reason(asyncio.TimeoutError())
    assert failure_reason(TimeoutError()).strip()


def test_site_status_is_named():
    exc = aiohttp.ClientResponseError(request_info=None, history=(), status=503)
    assert "503" in failure_reason(exc)


def test_network_trouble_is_short():
    reason = failure_reason(aiohttp.ClientError("Cannot connect to host 10.0.0.5:443"))
    assert "10.0.0.5" not in reason
    assert "сети" in reason or "сайт" in reason.lower()


def test_parser_message_is_shown():
    reason = failure_reason(ValueError("Не найдены блоки дней недели — формат не распознан"))
    assert "Не найдены блоки дней недели" in reason
    assert reason.startswith("Файл не распознан")


def test_rejected_import_is_shown_as_is():
    assert failure_reason(ImportRejected("В файле нет ни одной пары")) == "В файле нет ни одной пары"


def test_unknown_error_does_not_leak_details():
    exc = RuntimeError('SELECT * FROM groups; файл /tmp/tmpab12.xls host=db:5432')
    reason = failure_reason(exc)
    for secret in ("SELECT", "/tmp", "db:5432"):
        assert secret not in reason
    assert reason.strip()


def test_message_stored_in_source_is_the_short_reason(monkeypatch):
    source = make_source()
    session = FakeSession(source)
    patch_import(monkeypatch, session, error=asyncio.TimeoutError())

    result = run(source_service.load_source(session, source))

    assert result.status == STATUS_ERROR
    assert result.message  # раньше у таймаута было пусто
    assert "вовремя" in result.message


# --- 7. refresh_all не бросает остальных ---------------------------------------


class _SessionCtx:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *exc):
        return False


def test_one_failing_source_does_not_abandon_the_rest(monkeypatch, caplog):
    urls = ["u1", "u2", "u3", "u4"]
    rows = [SimpleNamespace(url=u, status=STATUS_ERROR, fetched_at=None) for u in urls]
    loaded: list[str] = []

    async def fake_list(_session):
        return rows

    async def fake_get(_session, url):
        return SimpleNamespace(url=url, etag="", last_modified="", status=STATUS_OK)

    async def fake_load(_session, source):
        if source.url == "u2":
            raise RuntimeError("упала база")
        await asyncio.sleep(0)
        loaded.append(source.url)
        return source

    monkeypatch.setattr(source_service, "SessionLocal", lambda: _SessionCtx())
    monkeypatch.setattr(source_service, "list_sources", fake_list)
    monkeypatch.setattr(source_service, "get_source", fake_get)
    monkeypatch.setattr(source_service, "load_source", fake_load)

    with caplog.at_level(logging.INFO, logger=source_service.log.name):
        report = run(source_service.refresh_all(timedelta(hours=6)))

    assert sorted(loaded) == ["u1", "u3", "u4"]
    assert report.checked == 4
    assert report.failed == 1
    # итоговая строка пишется всегда, и сбой в логе назван
    assert any("Проверено расписаний" in r.getMessage() for r in caplog.records)
    assert any("u2" in r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR)


def test_refresh_with_nothing_stale_reports_zero(monkeypatch):
    async def fake_list(_session):
        return []

    monkeypatch.setattr(source_service, "SessionLocal", lambda: _SessionCtx())
    monkeypatch.setattr(source_service, "list_sources", fake_list)

    report = run(source_service.refresh_all(timedelta(hours=6)))

    assert (report.checked, report.failed) == (0, 0)


# --- 11. гонка вставки каталога --------------------------------------------------


def _site_file(n: int) -> vstu_site.SiteFile:
    return vstu_site.SiteFile(
        dep="fevt",
        dep_title="Факультет электроники и вычислительной техники",
        faculty="ФЭВТ",
        level=vstu_site.LEVEL_BACHELOR,
        course=n,
        title=f"{n} курс",
        file_name=f"{n}.xls",
        url=f"https://www.vstu.ru/upload/{n}.xls",
    )


class CatalogSession:
    def __init__(self, existing: list[ScheduleSource]):
        self.existing = existing
        self.executed: list = []
        self.added: list = []
        self.commits = 0

    async def scalars(self, stmt):
        return list(self.existing)

    async def execute(self, stmt, params=None):
        self.executed.append(stmt)
        return SimpleNamespace(rowcount=0)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.commits += 1


def test_catalog_rows_are_inserted_with_on_conflict_do_nothing(monkeypatch):
    catalog = vstu_site.Catalog(files=[_site_file(1), _site_file(2)])

    async def fake_catalog(force=False):
        return catalog

    async def fake_list(_session):
        return []

    monkeypatch.setattr(vstu_site, "get_catalog", fake_catalog)
    monkeypatch.setattr(source_service, "list_sources", fake_list)
    session = CatalogSession(existing=[])

    run(source_service.sync_catalog(session))

    assert session.added == []  # никаких session.add: на пустой базе это гонка
    sql = " ".join(
        str(stmt.compile(dialect=postgresql.dialect())) for stmt in session.executed
    )
    assert "INSERT INTO schedule_sources" in sql
    assert "ON CONFLICT (url) DO NOTHING" in sql


def test_known_catalog_rows_are_not_inserted_again(monkeypatch):
    known = make_source(url=_site_file(1).url)
    catalog = vstu_site.Catalog(files=[_site_file(1)])

    async def fake_catalog(force=False):
        return catalog

    async def fake_list(_session):
        return [known]

    monkeypatch.setattr(vstu_site, "get_catalog", fake_catalog)
    monkeypatch.setattr(source_service, "list_sources", fake_list)
    session = CatalogSession(existing=[known])

    run(source_service.sync_catalog(session))

    assert session.executed == []
    assert known.title == "1 курс"  # поля известной строки по-прежнему обновляются


# --- 15. частичный отказ каталога ------------------------------------------------


def _catalog(files, failed=()):
    return vstu_site.Catalog(
        files=list(files),
        errors=[f"{dep}: сбой" for dep in failed],
        failed_deps=set(failed),
        fetched_at=0.0,
    )


def test_partial_failure_does_not_replace_a_full_catalog(monkeypatch):
    old_fevt = _site_file(1)
    old_fat = replace_dep(_site_file(2), "fat")
    monkeypatch.setattr(vstu_site, "_cache", _catalog([old_fevt, old_fat]))

    async def fake_fetch():
        # факультет fat не открылся, fevt обновился
        return _catalog([_site_file(1)], failed=["fat"])

    monkeypatch.setattr(vstu_site, "fetch_catalog", fake_fetch)

    got = run(vstu_site.get_catalog(force=True))

    assert {f.dep for f in got.files} == {"fevt", "fat"}
    assert old_fat in got.files  # файлы упавшего факультета взяты из прошлого каталога


def test_partial_catalog_is_rechecked_soon(monkeypatch):
    monkeypatch.setattr(vstu_site, "_cache", None)
    calls = []

    async def fake_fetch():
        calls.append(1)
        cat = _catalog([_site_file(1)], failed=["fat"])
        cat.fetched_at = time.time() - vstu_site.PARTIAL_TTL_SECONDS - 1
        return cat

    monkeypatch.setattr(vstu_site, "fetch_catalog", fake_fetch)

    run(vstu_site.get_catalog())
    run(vstu_site.get_catalog())

    # неполный каталог живёт недолго: не 30 минут, а столько, сколько PARTIAL_TTL
    assert len(calls) == 2


def replace_dep(item: vstu_site.SiteFile, dep: str) -> vstu_site.SiteFile:
    return replace(item, dep=dep)


@pytest.fixture(autouse=True)
def _restore_cache(monkeypatch):
    monkeypatch.setattr(vstu_site, "_cache", vstu_site._cache)
