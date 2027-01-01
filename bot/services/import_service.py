"""Импорт расписания: ссылка на файл с сайта -> разбор -> запись в БД."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import tempfile
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from urllib.parse import quote, unquote, urlparse

import aiohttp
from sqlalchemy import and_, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..db.models import (
    Group,
    ImportLog,
    Lesson,
    LessonDate,
    LessonType,
    ProgramLevel,
    ScheduleChange,
    ScheduleSource,
)
from ..parsing.dates import DATES_ALGO_VERSION, resolve_dates
from ..parsing.semester import Semester, detect_semester
from ..parsing.vstu_xls import LEVEL_MASTER, ParsedSchedule, parse_workbook
from ..parsing.workbook import OLE_MAGIC, ZIP_MAGIC
from . import changes as changes_svc

log = logging.getLogger(__name__)

DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=60)
MAX_FILE_BYTES = 20 * 1024 * 1024


@dataclass
class ImportResult:
    program_level: ProgramLevel
    faculty: str
    course: int | None
    groups: list[str]
    lessons_count: int
    dates_count: int
    warnings: list[str]


def _semester_bounds() -> tuple[date, date]:
    return (
        date.fromisoformat(settings.semester_start),
        date.fromisoformat(settings.semester_end),
    )


def semester_of(source: ScheduleSource | None) -> Semester:
    """Семестр, который сейчас лежит в файле источника; неизвестен — из настроек."""
    if source is not None and source.sem_start and source.sem_end:
        return Semester(source.sem_start, source.sem_end)
    return Semester(*_semester_bounds())


def dates_basis() -> str:
    """Отпечаток правил расчёта дат: границы семестра и версия алгоритма.

    Хранится у источника и сверяется на каждом импорте: пока он тот же, даты
    в базе и даты из нового разбора считались одинаково, и разницу между ними
    можно показывать людям. Не совпал — файл надо перекачать целиком, даже
    если сайт отвечает 304 (см. source_service.load_source).
    """
    start, end = _semester_bounds()
    return f"{start.isoformat()}|{end.isoformat()}|{DATES_ALGO_VERSION}"


_dates_basis = dates_basis  # прежнее имя


class ImportRejected(ValueError):
    """Разбор отвергнут целиком; текст написан для людей и уходит в настройки."""


_CYRILLIC = re.compile(r"[А-Яа-яЁё]")


def failure_reason(exc: BaseException) -> str:
    """Короткая понятная причина сбоя загрузки — то, что увидят в настройках.

    Текст самого исключения людям не отдаём: в нём бывают SQL, пути к
    временным файлам и адреса хостов. Подробности пишет в журнал вызывающий.
    Из ValueError берём сообщение, только если его писали мы (по-русски): так
    выглядят ошибки парсера шахматки и проверки скачанного файла.
    """
    if isinstance(exc, ImportRejected):
        return str(exc)
    # таймаут раньше OSError и ClientError: он наследует им обоим
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "Сайт университета не ответил вовремя"
    if isinstance(exc, aiohttp.ClientResponseError):
        return f"Сайт университета ответил ошибкой {exc.status}"
    if isinstance(exc, (aiohttp.ClientError, OSError)):
        return "Не удалось связаться с сайтом университета"
    if isinstance(exc, ValueError):
        text = str(exc).strip()[:200]
        if _CYRILLIC.search(text):
            return f"Файл не распознан: {text}"
        return "Файл не распознан"
    if isinstance(exc, zipfile.BadZipFile) or type(exc).__module__.split(".")[0] in (
        "xlrd",
        "openpyxl",
    ):
        return "Файл расписания повреждён или не читается"
    return "Внутренняя ошибка при загрузке, подробности — в журнале бота"


def is_temporary_failure(exc: BaseException) -> bool:
    """Стоит ли повторить загрузку скоро: сбой временный, а не в самом файле.

    Временные — сеть, таймаут и ответ 5xx сайта: через четверть часа сайт может
    ответить. Всё остальное — файл отвергнут (`ImportRejected`), не разобран
    (`ValueError` парсера), повреждён, ответ 4xx или наша внутренняя ошибка —
    от повтора не изменится, и перекачивать такой файл каждые четверть часа
    значит писать в import_logs по строке на каждую попытку.
    """
    if isinstance(exc, aiohttp.ClientResponseError):  # раньше ClientError: он его наследник
        return exc.status >= 500
    return isinstance(exc, (asyncio.TimeoutError, TimeoutError, aiohttp.ClientError, OSError))


def normalize_url(url: str) -> str:
    """В ссылках ВолгГТУ путь бывает с пробелами и кириллицей — кодируем его."""
    parts = urlparse(url.strip())
    return parts._replace(path=quote(unquote(parts.path), safe="/")).geturl()


@dataclass
class Download:
    """Результат обращения к файлу на сайте.

    path — None, когда сайт ответил 304: файл с прошлого раза не менялся,
    качать и разбирать нечего. etag и last_modified — валидаторы для
    следующей проверки.
    """

    path: str | None
    filename: str
    etag: str = ""
    last_modified: str = ""

    @property
    def unchanged(self) -> bool:
        return self.path is None


async def download_xls(url: str, etag: str = "", last_modified: str = "") -> Download:
    """Скачивает файл во временный каталог, если он изменился с прошлого раза.

    Сайт университета поддерживает условные запросы: с If-None-Match или
    If-Modified-Since он отвечает 304 без тела. Так плановое обновление
    45 файлов стоит 45 пустых ответов, пока учебный отдел ничего не правил.
    """
    url = normalize_url(url)
    filename = unquote(os.path.basename(urlparse(url).path)) or "schedule.xls"
    headers = {}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    async with aiohttp.ClientSession(timeout=DOWNLOAD_TIMEOUT) as session:
        async with session.get(url, headers=headers) as resp:
            if resp.status == 304:
                return Download(None, filename, etag, last_modified)
            resp.raise_for_status()
            new_etag = resp.headers.get("ETag", "")
            new_modified = resp.headers.get("Last-Modified", "")
            # Читаем кусками до конца ответа. Не `content.read(n)`: он отдаёт
            # столько, сколько уже пришло, и книга приезжала обрезанной по
            # первому буферу — примерно 16 КБ вместо сотни.
            chunks: list[bytes] = []
            size = 0
            async for chunk in resp.content.iter_chunked(64 * 1024):
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise ImportRejected("Файл слишком большой (> 20 МБ)")
                chunks.append(chunk)
    data = b"".join(chunks)
    if not data.startswith((OLE_MAGIC, ZIP_MAGIC)):
        raise ImportRejected(
            "По ссылке не книга Excel (ожидался .xls или .xlsx). "
            "Проверьте ссылку — она должна вести прямо на файл расписания."
        )
    suffix = ".xlsx" if data.startswith(ZIP_MAGIC) else ".xls"
    return Download(_write_temp(data, suffix), filename, new_etag, new_modified)


def _write_temp(data: bytes, suffix: str) -> str:
    """Кладёт книгу во временный файл -> путь. Не вышло записать — файла не остаётся."""
    fd, path = tempfile.mkstemp(suffix=suffix)
    os.close(fd)
    try:
        with open(path, "wb") as fh:
            fh.write(data)
    except BaseException:
        # диск полон или поток оборван: без этого файл лежал бы в /tmp вечно
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    return path


def _record_changes(
    session: AsyncSession,
    groups: dict[str, Group],
    before: dict[int, list[changes_svc.LessonSig]],
    after: dict[int, list[changes_svc.LessonSig]],
    *,
    with_dates: bool,
) -> None:
    """Складывает разницу по каждой группе в schedule_changes.

    Группы, которых в базе ещё не было, пропускаем: их «изменение» — это весь
    файл целиком, и рассылать такое некому и незачем.
    """
    for group in groups.values():
        was = before.get(group.id, [])
        if not was:
            continue
        now = after.get(group.id, [])
        diff = changes_svc.compare(was, now, with_dates=with_dates)
        if not diff:
            continue
        # Даты переехали у половины группы разом — это не учебный отдел.
        # Такой сдвиг отсеиваем отдельно, а настоящие правки в той же группе
        # оставляем: одна смена аудитории не должна тянуть за собой двадцать
        # строк про даты.
        real = changes_svc.without_mass_date_shift(diff, len(now))
        if real != diff:
            log.warning(
                "Группа %s: даты сдвинулись у половины пар (%s из %s), "
                "в уведомление они не входят",
                group.name, sum(1 for c in diff if c.dates), len(now),
            )
        if not real:
            continue
        session.add(
            ScheduleChange(
                group_id=group.id,
                summary=changes_svc.summarize(group.name, real),
                count=len(real),
            )
        )


async def save_schedule(
    session: AsyncSession,
    parsed: ParsedSchedule,
    source: str,
    *,
    level: ProgramLevel | None = None,
    faculty: str = "",
    course: int | None = None,
    source_id: int | None = None,
) -> ImportResult:
    """Перезаписывает расписание разобранных групп (старые занятия удаляются).

    Уровень, факультет и курс можно передать снаружи: когда файл взят с сайта,
    его раздел известен точно, а по шапке файла они определяются лишь на глаз
    (в «3 курс ФАСТиВ» из текста извлекается «ФИЗ» — кусок слова «ФИЗИКА»).
    """
    level = level or (
        ProgramLevel.master if parsed.program_level == LEVEL_MASTER else ProgramLevel.bachelor
    )
    faculty = faculty or parsed.faculty
    course = course or parsed.course
    semester = detect_semester(
        parsed.block_days, parsed.term, parsed.year_start, Semester(*_semester_bounds())
    )

    # Пустой разбор — это сбой чтения шахматки, а не «учебный отдел убрал все
    # пары»: иначе расписание всех групп файла стёрлось бы, а людям ушло бы
    # «убрана каждая пара». Проверяем до первого обращения к базе.
    names = list(dict.fromkeys(parsed.groups))
    wanted = set(names)
    per_group = Counter(item.group for item in parsed.lessons if item.group in wanted)
    if not per_group:
        raise ImportRejected(
            "В файле не найдено ни одной пары — прежнее расписание оставлено"
        )
    notes: list[str] = []

    # Даты сравниваем, только если правила их расчёта с прошлого импорта не
    # менялись: иначе разница между старыми и новыми — наша собственная.
    source_row = await session.get(ScheduleSource, source_id) if source_id else None
    basis = dates_basis()
    compare_dates = source_row is not None and source_row.date_basis == basis
    before_semester = semester_of(source_row)
    if source_row is not None:
        source_row.date_basis = basis
        source_row.sem_start, source_row.sem_end = semester.start, semester.end

    # Группы файла и группы, раньше принадлежавшие этому источнику, — одним
    # запросом: по запросу на группу выходило бы полсотни обращений к базе.
    scope = [and_(Group.program_level == level, Group.name.in_(names))]
    if source_id is not None:
        scope.append(Group.source_id == source_id)
    found = list(await session.scalars(select(Group).where(or_(*scope))))
    existing = {
        g.name: g for g in found if g.program_level == level and g.name in wanted
    }

    # Семестр, из которого сейчас пары каждой группы. Обычно это прошлый
    # семестр самого файла, но группа могла прийти из другого: новый семестр
    # иногда кладут под новым именем, а старый файл ещё висит рядом.
    held: dict[int, tuple[int, int]] = {}
    for group in existing.values():
        if group.source_id in (None, source_id):
            held[group.id] = before_semester.key
        else:
            other = await session.get(ScheduleSource, group.source_id)
            held[group.id] = semester_of(other).key
            if held[group.id] > semester.key:
                # там уже новый семестр — старый файл группу назад не забирает
                names.remove(group.name)
                notes.append(f"Группа {group.name}: новый семестр уже загружен из другого файла")

    # Группа пропала из файла (расформирована, переименована): в выборе группы
    # ей делать нечего, но данные и выбор людей остаются — только отвязываем.
    if source_id is not None:
        gone = [
            g for g in found
            if g.source_id == source_id and existing.get(g.name) is not g
        ]
        for old in gone:
            old.source_id = None
        if gone:
            log.info(
                "Файл %s: групп больше нет, отвязаны от источника: %s",
                source, ", ".join(g.name for g in gone),
            )

    groups: dict[str, Group] = {}
    for name in names:
        group = existing.get(name)
        if group is None:
            group = Group(name=name, program_level=level)
            session.add(group)
        group.faculty = faculty or group.faculty
        group.course = course or group.course
        if source_id is not None:
            group.source_id = source_id
        groups[name] = group
    await session.flush()

    # Снимок старых пар: после удаления сравнивать будет не с чем, а разница
    # нужна — из неё собирается уведомление «расписание изменилось».
    group_ids = [g.id for g in groups.values()]
    before = await changes_svc.snapshot(session, group_ids)

    # Группа без единой пары в новом разборе при непустом старом расписании —
    # сбой разбора её колонки, а не пустое расписание: оставляем старое.
    protected: set[int] = set()
    for name, group in groups.items():
        was = len(before.get(group.id, []))
        if held.get(group.id, semester.key) != semester.key:
            continue  # сменился семестр: прежние пары кончились, беречь нечего
        if not per_group[name] and was:
            protected.add(group.id)
            notes.append(f"Группа {name}: в файле нет пар, прежнее расписание оставлено")
        elif was >= 10 and per_group[name] * 3 < was:
            # Не отказ — учебный отдел и правда сокращает расписание, — но о
            # резком падении надо знать.
            notes.append(f"Группа {name}: пар стало {per_group[name]} вместо {was}")
    for line in notes:
        log.warning("Файл %s: %s", source, line)

    # Перезалив: у затронутых групп чистим старые занятия целиком. Даты удаляем
    # явно — не полагаемся на ON DELETE CASCADE, чтобы не зависеть от того,
    # включена ли в БД проверка внешних ключей.
    rewrite_ids = [gid for gid in group_ids if gid not in protected]
    if rewrite_ids:
        old_lessons = select(Lesson.id).where(Lesson.group_id.in_(rewrite_ids))
        await session.execute(
            delete(LessonDate).where(LessonDate.lesson_id.in_(old_lessons))
        )
        await session.execute(delete(Lesson).where(Lesson.group_id.in_(rewrite_ids)))

    dates_count = 0
    saved = 0
    after: dict[int, list[changes_svc.LessonSig]] = defaultdict(list)
    for item in parsed.lessons:
        group = groups.get(item.group)
        if group is None:
            continue
        origin, days = resolve_dates(
            item.raw_note, item.weekday, item.week, semester.start, semester.end,
            item.block_dates,
        )
        lesson = Lesson(
            group_id=group.id,
            week=item.week,
            weekday=item.weekday,
            slot_from=item.slot_from,
            slot_to=item.slot_to,
            slot_label=item.slot_label,
            start_time=item.start_time,
            end_time=item.end_time,
            subject=item.subject,
            teacher=item.teacher,
            room=item.room,
            lesson_type=LessonType(item.lesson_type),
            raw_note=item.raw_note,
            date_origin=origin,
        )
        session.add(lesson)
        saved += 1
        after[group.id].append(changes_svc.from_lesson(lesson, days))
        for day in days:
            lesson.dates.append(LessonDate(on_date=day))
            dates_count += 1

    # Новый семестр — это не правка старого: сравнение дало бы «убрана» и
    # «добавлена» на каждую пару. Вместо него одно сообщение на группу.
    switched = {
        name for name, g in groups.items() if held.get(g.id, semester.key) != semester.key
    }
    for name in switched:
        group = groups[name]
        if per_group[name] and before.get(group.id) and semester.key > held[group.id]:
            session.add(
                ScheduleChange(
                    group_id=group.id,
                    summary=changes_svc.new_semester(name, semester),
                    count=per_group[name],
                )
            )
    if switched:
        log.info("Файл %s: новый семестр %s — %s", source, semester.start, semester.end)

    _record_changes(
        session,
        {
            name: g for name, g in groups.items()
            if g.id not in protected and name not in switched
        },
        before,
        after,
        with_dates=compare_dates,
    )

    # наши замечания идут первыми: в настройки уезжают только первые пять
    warnings = [*notes, *parsed.warnings]
    session.add(
        ImportLog(
            source=source,
            program_level=level,
            faculty=faculty,
            course=course,
            groups_count=len(groups),
            lessons_count=saved,
            status="ok",
            message="; ".join(warnings[:20]),
        )
    )
    await session.commit()

    return ImportResult(
        program_level=level,
        faculty=faculty,
        course=course,
        groups=parsed.groups,
        lessons_count=saved,
        dates_count=dates_count,
        warnings=warnings,
    )


async def parse_in_thread(path: str, filename: str) -> ParsedSchedule:
    """Разбор книги в отдельном потоке.

    Шахматка на тысячу строк считается заметное время, а поток выполнения у
    бота и веб-сервера общий: в нём разбор останавливал бы и ответы Telegram,
    и отдачу приложения.
    """
    return await asyncio.to_thread(parse_workbook, path, filename)


async def import_from_url(
    session: AsyncSession,
    url: str,
    etag: str = "",
    last_modified: str = "",
    **overrides,
) -> tuple[ImportResult | None, Download]:
    """-> (результат, сведения о скачивании). Результат None — файл не менялся.

    Сбой оставляет в import_logs строку со статусом error: раньше там были
    одни успешные импорты, и по истории нельзя было понять, что файл месяц не
    загружается. Исключение после записи летит дальше — решает вызывающий.
    """
    try:
        download = await download_xls(url, etag, last_modified)
        if download.unchanged:
            return None, download
        assert download.path is not None
        try:
            parsed = await parse_in_thread(download.path, download.filename)
            return await save_schedule(session, parsed, source=url, **overrides), download
        finally:
            os.unlink(download.path)
    except Exception as exc:
        await _log_failure(session, url, overrides, exc)
        raise


async def _log_failure(
    session: AsyncSession, url: str, overrides: dict, exc: Exception
) -> None:
    """Записывает неудавшийся импорт в import_logs; сам не падает.

    Сессия после сбоя могла остаться посреди транзакции с половиной записей,
    поэтому сначала rollback. Тип исключения — для разбора по истории; текст
    самого исключения здесь не нужен, он есть в журнале бота.
    """
    try:
        await session.rollback()
        session.add(
            ImportLog(
                source=url,
                program_level=overrides.get("level"),
                faculty=overrides.get("faculty") or "",
                course=overrides.get("course"),
                groups_count=0,
                lessons_count=0,
                status="error",
                message=f"{failure_reason(exc)} [{type(exc).__name__}]",
            )
        )
        await session.commit()
    except Exception:  # noqa: BLE001 — запись об ошибке не должна скрыть саму ошибку
        log.exception("Запись об ошибке импорта %s не сохранилась", url)
        with contextlib.suppress(Exception):
            await session.rollback()
