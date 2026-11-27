"""Источники расписания: каталог сайта в БД, загрузка и автообновление.

В базе живёт весь каталог сайта: при старте бот докачивает все файлы, которых
ещё нет, а дальше по расписанию сверяется с сайтом условными запросами.
Названия групп из каждого файла оседают в таблице groups и остаются там:
новые группы из обновлённого файла добавляются, старые не удаляются.
Поэтому в настройках группы любого факультета видны сразу, без ожидания.

`enabled` отмечает файлы, которые кто-то выбирал в настройках, — это
статистика использования, на загрузку она не влияет.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import Group, ProgramLevel, ScheduleSource
from ..db.session import SessionLocal
from . import vstu_site
from .import_service import (
    dates_basis,
    failure_reason,
    import_from_url,
    is_temporary_failure,
)

log = logging.getLogger(__name__)

STATUS_NEW = "new"
STATUS_LOADING = "loading"
STATUS_OK = "ok"
STATUS_ERROR = "error"

LEVEL_BY_SITE = {
    vstu_site.LEVEL_BACHELOR: ProgramLevel.bachelor,
    vstu_site.LEVEL_MASTER: ProgramLevel.master,
}

# Одновременно тянем несколько файлов, но не весь каталог разом: сайт
# университета отвечает неспешно, а разбор книги занимает поток.
REFRESH_CONCURRENCY = 3

# Один и тот же файл не должен качаться дважды одновременно: настройки может
# открыть сразу несколько человек, и фоновое обновление идёт своим чередом.
# Словарь не чистится осознанно: ключи берутся только из таблицы источников
# (set_enabled и refresh_all ищут адрес там), то есть из каталога сайта —
# полсотни замков на всю жизнь процесса. Удалять замок, пока на него кто-то
# ждёт, значило бы выдать двум загрузкам по разным замкам.
_locks: dict[str, asyncio.Lock] = {}

# Файлы, отвергнутые навсегда (битая книга, не Excel, слишком большой): адрес ->
# момент отказа по монотонным часам. Статус error у них тот же, что у сетевого
# сбоя, и is_stale считает такой файл устаревшим на каждом обходе, — без этой
# памяти быстрый повтор после чужого сетевого сбоя перекачивал бы и их. Память
# живёт до перезапуска процесса; после него файл просто проверят ещё раз.
_rejected_at: dict[str, float] = {}


def _lock_for(url: str) -> asyncio.Lock:
    lock = _locks.get(url)
    if lock is None:
        lock = _locks[url] = asyncio.Lock()
    return lock


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def sync_catalog(session: AsyncSession, force: bool = False) -> list[ScheduleSource]:
    """Сверяет каталог сайта с таблицей источников -> список всех источников.

    Строки не удаляются: если файл с сайта пропал, пользовательский выбор и
    уже загруженное расписание из-за этого терять незачем.
    """
    catalog = await vstu_site.get_catalog(force=force)

    known = {row.url: row for row in await session.scalars(select(ScheduleSource))}
    missing = [item for item in catalog.files if item.url not in known]
    if missing:
        # На пустой базе фоновая синхронизация и первый /api/settings приходят
        # сюда одновременно, и обычная вставка роняла вторую IntegrityError'ом
        # по уникальному адресу. Проигравший такой вставки просто ничего не пишет.
        await _insert_missing(session, missing)
        known = {row.url: row for row in await session.scalars(select(ScheduleSource))}
    for item in catalog.files:
        row = known.get(item.url)
        if row is None:  # вставка не состоялась и никто другой не успел — следующий круг
            continue
        row.dep = item.dep
        row.dep_title = item.dep_title
        row.faculty = item.faculty
        row.program_level = LEVEL_BY_SITE[item.level]
        row.course = item.course
        row.title = item.title
        row.file_name = item.file_name
    await session.commit()

    if catalog.errors:
        log.warning("Каталог сайта прочитан не полностью: %s", "; ".join(catalog.errors))
    return await list_sources(session)


async def _insert_missing(session: AsyncSession, items: list[vstu_site.SiteFile]) -> None:
    """Добавляет новые файлы каталога; уже существующий адрес не ошибка."""
    rows = {
        item.url: dict(
            url=item.url,
            dep=item.dep,
            dep_title=item.dep_title,
            faculty=item.faculty,
            program_level=LEVEL_BY_SITE[item.level],
            course=item.course,
            title=item.title,
            file_name=item.file_name,
            enabled=False,
            status=STATUS_NEW,
            message="",
            groups_count=0,
            lessons_count=0,
            etag="",
            last_modified="",
            date_basis="",
        )
        for item in items
    }
    stmt = pg_insert(ScheduleSource).on_conflict_do_nothing(index_elements=["url"])
    await session.execute(stmt, list(rows.values()))


async def list_sources(session: AsyncSession) -> list[ScheduleSource]:
    stmt = select(ScheduleSource).order_by(
        ScheduleSource.program_level,
        ScheduleSource.faculty,
        ScheduleSource.course,
        ScheduleSource.title,
    )
    return list(await session.scalars(stmt))


async def get_source(
    session: AsyncSession, url: str, *, refresh: bool = False
) -> ScheduleSource | None:
    """Источник по адресу. refresh — прочитать из базы заново, а не из памяти.

    Сессия держит уже загруженные объекты (identity map), а expire_on_commit
    выключен: обычный запрос вернул бы тот же объект со старыми атрибутами,
    даже если файл тем временем загрузил кто-то другой.
    """
    stmt = select(ScheduleSource).where(ScheduleSource.url == url)
    if refresh:
        stmt = stmt.execution_options(populate_existing=True)
    return await session.scalar(stmt)


async def groups_of_source(session: AsyncSession, source_id: int) -> list[Group]:
    stmt = select(Group).where(Group.source_id == source_id).order_by(Group.name)
    return list(await session.scalars(stmt))


async def load_source(session: AsyncSession, source: ScheduleSource) -> ScheduleSource:
    """Сверяет файл источника с сайтом и при изменении перезаливает его.

    Валидаторы прошлого ответа (ETag, Last-Modified) отправляются вместе с
    запросом: если сайт ответил 304, разбирать нечего — только отмечаем
    время проверки.
    """
    url = source.url
    async with _lock_for(url):
        # Пока ждали замок, файл мог загрузить кто-то другой — перечитываем
        # по-настоящему: обычный запрос отдал бы тот же объект из памяти сессии.
        source = await get_source(session, url, refresh=True) or source
        etag, last_modified = source.etag or "", source.last_modified or ""
        # Битый прошлый разбор перепроверяем без валидаторов: иначе сайт
        # ответит 304, и ошибка застрянет до следующей правки файла. То же,
        # если с тех пор поменялись правила расчёта дат (границы семестра,
        # версия алгоритма): сайт скажет «не менялся», а даты в базе посчитаны
        # по-старому и сами не пересчитаются.
        if source.status != STATUS_OK or source.date_basis != dates_basis():
            etag = last_modified = ""
        # Всё нужное для запроса берём заранее: после rollback атрибуты
        # объекта устаревают, а дочитать их в асинхронной сессии нельзя.
        params = dict(
            level=source.program_level,
            faculty=source.faculty,
            course=source.course,
            source_id=source.id,
        )
        source.status = STATUS_LOADING
        await session.commit()

        try:
            result, download = await import_from_url(
                session, url, etag, last_modified, **params
            )
        except Exception as exc:  # noqa: BLE001 — причину показываем в настройках
            log.exception("Источник %s не загрузился", url)
            return await _record_failure(session, source, url, exc)

        source = await get_source(session, url, refresh=True) or source
        source.status = STATUS_OK
        source.etag = download.etag
        source.last_modified = download.last_modified
        source.fetched_at = _now()
        if result is not None:
            source.message = "; ".join(result.warnings[:5])
            source.groups_count = len(result.groups)
            source.lessons_count = result.lessons_count
            log.info(
                "Расписание %s: %s групп, %s занятий",
                source.file_name, len(result.groups), result.lessons_count,
            )
        await session.commit()
        return source


async def _record_failure(
    session: AsyncSession, source: ScheduleSource, url: str, exc: Exception
) -> ScheduleSource:
    """Отмечает сбой загрузки у источника; статус error должен лечь в любом случае.

    Первым делом rollback. Ошибка могла случиться посреди записи пар: autoflush
    в следующем же запросе сбросил бы в базу половину новых занятий после
    удаления старых, а commit закрепил бы обрезанное расписание; а упавший
    flush оставляет сессию мёртвой (PendingRollbackError), и статус навсегда
    застревал бы на «loading». В message уходит короткая причина, а не текст
    исключения: в нём бывают SQL, пути и хосты, а настройки видят все.
    """
    reason = failure_reason(exc)
    for attempt in (1, 2):
        try:
            await session.rollback()
            row = await get_source(session, url, refresh=True) or source
            row.status = STATUS_ERROR
            row.message = reason
            await session.commit()
            # Не колонка, а пометка на объекте для refresh_all: сбой временный
            # (сеть, 5xx) — повторить скоро; иначе файл плох сам и ждёт правки.
            row.retry_soon = is_temporary_failure(exc)
            return row
        except Exception:  # noqa: BLE001 — база могла моргнуть, пробуем ещё раз
            log.exception("Статус error источника %s не записан (попытка %s)", url, attempt)
            if attempt == 2:
                raise
    raise AssertionError("недостижимо")  # pragma: no cover


async def set_enabled(
    session: AsyncSession, url: str, enabled: bool
) -> ScheduleSource | None:
    """Отмечает выбор источника; не загруженный ещё файл качается сразу."""
    source = await get_source(session, url)
    if source is None:
        return None
    source.enabled = enabled
    await session.commit()
    if enabled and source.status != STATUS_OK:
        source = await load_source(session, source)
    return source


def is_stale(source: ScheduleSource, max_age: timedelta) -> bool:
    if source.status != STATUS_OK or source.fetched_at is None:
        return True
    fetched = source.fetched_at
    if fetched.tzinfo is None:  # на случай базы без часового пояса
        fetched = fetched.replace(tzinfo=timezone.utc)
    return _now() - fetched > max_age


@dataclass
class RefreshReport:
    """Итог обхода каталога: сколько проверили, обновили и сколько не вышло.

    Сбои разделены по тому, поможет ли повтор. `failed` — временные (сеть,
    таймаут, 5xx сайта, непредвиденный сбой самого обхода): обход стоит
    повторить скоро. `rejected` — файл плох сам (не разобран, повреждён, не
    Excel, слишком большой, ответ 4xx): повтор до правки файла ничего не даст,
    такие ждут обычного периода.
    """

    checked: int = 0
    changed: int = 0
    failed: int = 0
    rejected: int = 0


async def refresh_all(max_age: timedelta) -> RefreshReport:
    """Сверяет с сайтом все источники, которые давно не проверялись.

    Никогда не загружавшиеся качаются целиком, остальные — условным запросом.
    Каждый файл берёт свою сессию БД: загрузка идёт параллельно, а одна
    сессия SQLAlchemy для одновременной работы не предназначена.

    Сбой одного файла остальных не касается: исключение ловится на месте,
    пишется в журнал с адресом, а итоговая строка выходит всегда. Раньше
    gather бросал первое исключение наружу, и остальные загрузки оставались
    бежать сиротами без итога.
    """
    async with SessionLocal() as session:
        urls = [
            row.url for row in await list_sources(session) if is_stale(row, max_age)
        ]
    # Отвергнутые навсегда ждут своего периода, а не каждого быстрого повтора.
    now = time.monotonic()
    urls = [
        url for url in urls
        if url not in _rejected_at or now - _rejected_at[url] > max_age.total_seconds()
    ]
    if not urls:
        return RefreshReport()

    semaphore = asyncio.Semaphore(REFRESH_CONCURRENCY)
    report = RefreshReport(checked=len(urls))

    async def one(url: str) -> None:
        try:
            async with semaphore, SessionLocal() as session:
                source = await get_source(session, url)
                if source is None:
                    return
                before = (source.etag, source.last_modified, source.status)
                source = await load_source(session, source)
                if source.status == STATUS_ERROR:
                    # причину load_source уже записал и залогировал; пометки нет —
                    # считаем сбой временным, как было до разделения
                    if getattr(source, "retry_soon", True):
                        report.failed += 1
                        _rejected_at.pop(url, None)
                    else:
                        report.rejected += 1
                        _rejected_at[url] = time.monotonic()
                else:
                    _rejected_at.pop(url, None)
                if (source.etag, source.last_modified, source.status) != before:
                    report.changed += 1
        except Exception:  # noqa: BLE001 — один файл не должен остановить остальные
            report.failed += 1
            log.exception("Источник %s не обновился", url)

    results = await asyncio.gather(*(one(url) for url in urls), return_exceptions=True)
    for url, result in zip(urls, results):
        if isinstance(result, BaseException):  # отмена или сбой вне one()
            report.failed += 1
            log.error("Источник %s: обновление прервано: %r", url, result)
    log.info(
        "Проверено расписаний: %s, обновлено: %s, с ошибкой: %s, отвергнуто: %s",
        report.checked, report.changed, report.failed, report.rejected,
    )
    return report
