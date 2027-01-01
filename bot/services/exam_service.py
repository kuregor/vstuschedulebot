"""Экзамены: загрузка файлов с сайта, поиск экзаменов группы и границы сессии.

Файлы экзаменов живут своей жизнью, отдельно от расписания пар: другой раздел
сайта, другой вид листа, свои таблицы (`exam_sources`, `exams`). Связывает их
только название группы. В двух разделах оно местами записано по-разному
(«ППМ 2» и «ППМ-2», а то и «УТС-122» и «АДП-122»), поэтому группа ищется в
файлах экзаменов в момент запроса — см. `match_group`.

Границы сессии считаются по самим экзаменам. По ним приложение решает, что
показывать первым: в сессию — экзамены, после последнего экзамена в
университете — снова пары.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Iterable

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import Exam, ExamSource, Group, Lesson, ProgramLevel
from ..db.session import SessionLocal
from ..parsing.vstu_exams import ParsedExams, group_key, parse_exam_workbook
from . import teacher_service, vstu_site
from .import_service import (
    ImportRejected,
    download_xls,
    failure_reason,
    is_temporary_failure,
)
from .source_service import LEVEL_BY_SITE, STATUS_ERROR, STATUS_NEW, STATUS_OK

log = logging.getLogger(__name__)

# Поднимай, когда меняется разбор (bot/parsing/vstu_exams.py): файлы с прежней
# версией перечитаются, даже если на сайте они не менялись.
EXAM_PARSER_VERSION = 1
CONCURRENCY = 3
# Экзамены идут почти каждый день. Дата, оторванная от остальных дальше этого,
# — опечатка в файле, и конец сессии всему университету она не сдвигает.
MAX_GAP_DAYS = 7


# ── загрузка ───────────────────────────────────────────────────────────


async def sync_exam_catalog(session: AsyncSession) -> vstu_site.Catalog:
    """Дописывает в таблицу файлы, которых в ней ещё нет -> каталог сайта."""
    catalog = await vstu_site.fetch_exam_catalog()
    for item in catalog.files:
        values = dict(
            dep=item.dep, program_level=LEVEL_BY_SITE[item.level], title=item.title[:128]
        )
        stmt = pg_insert(ExamSource).values(
            url=item.url, status=STATUS_NEW, message="", session="", exams_count=0,
            etag="", last_modified="", parser_version=0, **values,
        )
        await session.execute(
            stmt.on_conflict_do_update(index_elements=["url"], set_=values)
        )
    await session.commit()
    return catalog


async def save_exams(session: AsyncSession, source: ExamSource, parsed: ParsedExams) -> None:
    """Заменяет экзамены файла новыми; пустой разбор прежние не стирает."""
    if not parsed.exams:
        raise ImportRejected("В файле не найдено ни одного экзамена — прежние оставлены")
    await session.execute(delete(Exam).where(Exam.source_id == source.id))
    session.add_all(
        Exam(
            source_id=source.id,
            group_name=item.group[:32],
            subject=item.subject,
            teacher=item.teacher,
            room=item.room,
            on_date=item.on_date,
            date_text=item.date_text,
            start_time=item.start_time,
        )
        for item in parsed.exams
    )
    source.session = parsed.session
    source.exams_count = len(parsed.exams)
    source.message = "; ".join(parsed.warnings[:5])


async def load_exam_source(session: AsyncSession, source_id: int) -> bool:
    """Сверяет файл с сайтом -> False, если сбой временный и стоит повторить."""
    source = await session.get(ExamSource, source_id)
    if source is None:
        return True
    url = source.url
    fresh = source.status == STATUS_OK and source.parser_version == EXAM_PARSER_VERSION
    try:
        download = await download_xls(
            url, source.etag if fresh else "", source.last_modified if fresh else ""
        )
        if not download.unchanged:
            try:
                parsed = await asyncio.to_thread(parse_exam_workbook, download.path)
            finally:
                os.unlink(download.path)
            await save_exams(session, source, parsed)
            for line in parsed.warnings:
                log.warning("Экзамены, %s: %s", source.title, line)
            log.info("Экзамены, %s: %s записей", source.title, len(parsed.exams))
        source.status = STATUS_OK
        source.etag = download.etag[:128]
        source.last_modified = download.last_modified[:64]
        source.fetched_at = datetime.now(timezone.utc)
        source.parser_version = EXAM_PARSER_VERSION
        await session.commit()
        return True
    except Exception as exc:  # noqa: BLE001 — один файл не должен остановить остальные
        log.exception("Файл экзаменов %s не загрузился", url)
        await session.rollback()
        source = await session.get(ExamSource, source_id, populate_existing=True)
        if source is not None:
            source.status = STATUS_ERROR
            source.message = failure_reason(exc)
            await session.commit()
        return not is_temporary_failure(exc)


async def _drop_gone(session: AsyncSession, catalog: vstu_site.Catalog) -> None:
    """Убирает файлы, которых на сайте больше нет, вместе с их экзаменами.

    Файл перевыложили под другим именем — экзамены его групп придут из нового,
    а старые остались бы вторым, неверным комплектом. Удаляем, только когда
    страница раздела открылась и все её нынешние файлы загружены: иначе
    группа на время осталась бы совсем без экзаменов.
    """
    for section in vstu_site.EXAM_SECTIONS:
        listed = {item.url for item in catalog.files if item.dep == section.dep}
        if section.dep in catalog.failed_deps or not listed:
            continue
        rows = list(
            await session.scalars(select(ExamSource).where(ExamSource.dep == section.dep))
        )
        if any(row.status != STATUS_OK for row in rows if row.url in listed):
            continue
        for row in rows:
            if row.url not in listed:
                log.info("Файла экзаменов больше нет на сайте: %s", row.title)
                await session.delete(row)
    await session.commit()


async def refresh_exams() -> bool:
    """Один обход раздела экзаменов -> True, если повторять раньше срока незачем."""
    async with SessionLocal() as session:
        catalog = await sync_exam_catalog(session)
        urls = [item.url for item in catalog.files]
        ids = list(await session.scalars(select(ExamSource.id).where(ExamSource.url.in_(urls))))

    semaphore = asyncio.Semaphore(CONCURRENCY)

    async def one(source_id: int) -> bool:
        async with semaphore, SessionLocal() as session:
            return await load_exam_source(session, source_id)

    results = await asyncio.gather(*(one(i) for i in ids), return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            log.error("Файл экзаменов: обход прерван: %r", result)
    async with SessionLocal() as session:
        await _drop_gone(session, catalog)
    log.info("Проверено файлов экзаменов: %s", len(ids))
    return not catalog.failed_deps and all(result is True for result in results)


# ── границы сессии ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class SessionWindow:
    """Сессия и дни, в которые приложение открывается на экзаменах."""

    key: str  # «2027-1»
    start: date
    end: date  # день последнего экзамена в университете, включительно

    @property
    def title(self) -> str:
        return "Зимняя сессия" if self.key.endswith("-1") else "Летняя сессия"

    def json(self) -> dict:
        return {
            "key": self.key,
            "title": self.title,
            "from": self.start.isoformat(),
            "to": self.end.isoformat(),
        }


def window_of(key: str, days: Iterable[date]) -> SessionWindow | None:
    """Границы сессии по датам всех экзаменов.

    Зимняя открывается 1 января: пары к этому дню кончились, даже если первый
    экзамен только после каникул. Летняя — с первого экзамена: у остальных в
    этот день ещё идут занятия, но общей для всех даты тут нет.
    """
    ordered = sorted(set(days))
    if not ordered:
        return None
    middle = len(ordered) // 2
    first = last = middle
    while first > 0 and (ordered[first] - ordered[first - 1]).days <= MAX_GAP_DAYS:
        first -= 1
    while last + 1 < len(ordered) and (ordered[last + 1] - ordered[last]).days <= MAX_GAP_DAYS:
        last += 1
    start = date(int(key[:4]), 1, 1) if key.endswith("-1") else ordered[first]
    return SessionWindow(key, start, max(start, ordered[last]))


async def current_window(session: AsyncSession, today: date) -> SessionWindow | None:
    """Последняя выложенная сессия; None — её нет или последний экзамен уже прошёл."""
    key = await session.scalar(
        select(func.max(ExamSource.session)).where(ExamSource.exams_count > 0)
    )
    if not key:
        return None
    days = await session.scalars(
        select(Exam.on_date)
        .join(ExamSource, ExamSource.id == Exam.source_id)
        .where(ExamSource.session == key, Exam.on_date.is_not(None))
        .distinct()
    )
    window = window_of(key, days)
    if window is None or today > window.end:
        return None
    return window


# ── чьи экзамены ───────────────────────────────────────────────────────

_KEY_PARTS = re.compile(r"^(\D+)(\d+)(.*)$")


def _hint(key: str, level: ProgramLevel) -> tuple | None:
    """По чему узнать группу, если названия в двух файлах разошлись.

    У бакалавров номер говорит сам за себя: «УТС-122» и «АДП-122» — одна группа
    до и после переименования направления. У магистров номер — это только курс
    и профиль, и там приметой служит направление с курсом: «ТОНСМ-2.1н» и
    «ТОНСМ-2.2п».
    """
    match = _KEY_PARTS.match(key)
    if match is None:
        return None
    letters, number, tail = match.groups()
    return (letters, number) if level is ProgramLevel.master else (number, tail)


def match_group(
    name: str, level: ProgramLevel, exam_groups: Iterable[str], lesson_groups: Iterable[str]
) -> str | None:
    """Как группа называется в файлах экзаменов; None — её там нет.

    Сначала то же название без оглядки на пробелы, дефисы и регистр. Не нашлось
    — по примете, но лишь когда она однозначна: ровно одна группа без пары и
    здесь, и там. Номера у факультетов повторяются («ЭР-153» и «ПП-153»), и
    показать чужой экзамен хуже, чем не показать никакого.
    """
    exams = {group_key(item): item for item in exam_groups}
    key = group_key(name)
    if key in exams:
        return exams[key]
    hint = _hint(key, level)
    if hint is None:
        return None
    lessons = {group_key(item) for item in lesson_groups} | {key}
    free_exams = [k for k in exams if k not in lessons and _hint(k, level) == hint]
    free_lessons = [k for k in lessons if k not in exams and _hint(k, level) == hint]
    return exams[free_exams[0]] if len(free_exams) == len(free_lessons) == 1 else None


async def _session_exams(
    session: AsyncSession, key: str, level: ProgramLevel | None = None, name: str | None = None
) -> list[Exam]:
    stmt = (
        select(Exam)
        .join(ExamSource, ExamSource.id == Exam.source_id)
        .where(ExamSource.session == key)
        .order_by(Exam.on_date.nulls_last(), Exam.start_time, Exam.id)
    )
    if level is not None:
        stmt = stmt.where(ExamSource.program_level == level)
    if name is not None:
        stmt = stmt.where(Exam.group_name == name)
    return list(await session.scalars(stmt))


async def exams_of_group(
    session: AsyncSession, group: Group, key: str
) -> tuple[str | None, list[Exam]]:
    """-> (название группы в файле экзаменов, её экзамены по порядку)."""
    level = group.program_level
    exam_groups = await session.scalars(
        select(Exam.group_name)
        .join(ExamSource, ExamSource.id == Exam.source_id)
        .where(ExamSource.session == key, ExamSource.program_level == level)
        .distinct()
    )
    lesson_groups = await session.scalars(
        select(Group.name).where(Group.program_level == level, Group.source_id.is_not(None))
    )
    name = match_group(group.name, level, exam_groups, lesson_groups)
    if name is None:
        return None, []
    return name, await _session_exams(session, key, level, name)


# Двое принимающих в одной ячейке: «доц. Артемьев А.А.;  проф. Зорин И.В.»
_TEACHERS_SPLIT = re.compile(r"[;,]")


def split_teachers(raw: str) -> list[str]:
    parts = [part.strip() for part in _TEACHERS_SPLIT.split(raw)]
    return [part for part in parts if teacher_service.clean_name(part)]


async def exams_of_teacher(session: AsyncSession, name: str, key: str) -> list[Exam]:
    """Экзамены преподавателя у всех групп; имена сводятся так же, как у пар."""
    exams = [exam for exam in await _session_exams(session, key) if exam.teacher]
    parts = {exam.id: split_teachers(exam.teacher) for exam in exams}
    lesson_raws = await session.scalars(
        select(Lesson.teacher).where(Lesson.teacher != "").distinct()
    )
    names = teacher_service.build_names(
        [*lesson_raws, *(part for items in parts.values() for part in items)]
    )
    mine = set(teacher_service.raws_of(names, name))
    return [exam for exam in exams if mine.intersection(parts[exam.id])]


def merge_streams(exams: list[Exam]) -> list[tuple[Exam, list[str]]]:
    """Экзамен потока, записанный каждой группе, -> одна строка со всеми группами."""
    merged: dict[tuple, list[Exam]] = defaultdict(list)
    for exam in exams:
        place = (exam.on_date, exam.date_text, exam.start_time, group_key(exam.subject), exam.room)
        merged[place].append(exam)
    return [
        (items[0], list(dict.fromkeys(item.group_name for item in items)))
        for items in merged.values()
    ]


async def exams_stamp(session: AsyncSession) -> str:
    """Версия всех файлов экзаменов разом — основа ETag ответа.

    Нужны все, а не только файл группы: последний экзамен в любом из них
    двигает конец сессии для всех.
    """
    rows = await session.execute(
        select(
            ExamSource.id, ExamSource.session, ExamSource.exams_count,
            ExamSource.parser_version, ExamSource.etag, ExamSource.last_modified,
            ExamSource.fetched_at,
        ).order_by(ExamSource.id)
    )
    parts = []
    for *fields, etag, last_modified, fetched_at in rows:
        version = [etag, last_modified] if etag or last_modified else [fetched_at]
        parts.append("|".join(str(item) for item in [*fields, *version]))
    return ";".join(parts)
