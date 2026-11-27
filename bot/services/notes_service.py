"""Заметки к парам: чтение и запись.

Заметка живёт на месте пары в расписании (группа, дата, слот, предмет), а не
на строке `lessons`: строки пересоздаются при каждом перезаливе файла с
сайта. Приложению заметки отдаются уже привязанными к нынешним id пар — так
клиенту не нужно знать про это разделение.
"""
from __future__ import annotations

import re
from datetime import date, datetime

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import Group, Lesson, LessonDate, LessonNote

# Длиннее в карточку пары всё равно не влезет, а в базе такие тексты копятся.
MAX_TEXT = 500


def fold_subject(value: str) -> str:
    """Название предмета для привязки: регистр и лишние пробелы не в счёт."""
    return re.sub(r"\s+", " ", (value or "").strip()).casefold()[:200]


def _alive():
    """Условие «заметка ещё нужна»: есть текст или напоминание ждёт отправки.

    Строка без текста, чьё напоминание уже ушло (или снято), ничего не несёт:
    клиенту она показывала бы давно сработавшее напоминание.
    """
    return or_(
        LessonNote.text != "",
        and_(LessonNote.remind_at.is_not(None), LessonNote.remind_sent.is_(False)),
    )


async def _places(
    session: AsyncSession, group_id: int, days: set[date] | None = None
) -> dict[tuple, int]:
    """{(дата, слот, предмет): id пары} — по нынешнему расписанию группы.

    Если у подгрупп в один слот одинаковый предмет, ключ у них общий. Берём
    пару с меньшим id и порядок задаём явно: иначе при каждом запросе мог
    победить другой id, и заметка прыгала бы между парами.
    """
    stmt = (
        select(Lesson.id, Lesson.slot_from, Lesson.subject, LessonDate.on_date)
        .join(LessonDate, LessonDate.lesson_id == Lesson.id)
        .where(Lesson.group_id == group_id)
        .order_by(Lesson.id)
    )
    if days:
        stmt = stmt.where(LessonDate.on_date.in_(days))
    places: dict[tuple, int] = {}
    for lesson_id, slot_from, subject, on_date in await session.execute(stmt):
        places.setdefault((on_date, slot_from, fold_subject(subject)), lesson_id)
    return places


async def list_notes(
    session: AsyncSession, telegram_id: int, group_id: int
) -> list[dict]:
    """Заметки пользователя по этой группе -> [{lesson_id, date, text}].

    Заметку, под которую в нынешнем расписании пары не нашлось (учебный отдел
    убрал занятие), не показываем, но и не удаляем: файл правят туда-сюда, и
    занятие может вернуться.
    """
    notes = list(
        await session.scalars(
            select(LessonNote)
            .where(
                LessonNote.telegram_id == telegram_id,
                LessonNote.group_id == group_id,
                _alive(),
            )
            .order_by(LessonNote.id)
        )
    )
    if not notes:
        return []

    places = await _places(session, group_id, {note.on_date for note in notes})
    out: list[dict] = []
    for note in notes:
        lesson_id = places.get((note.on_date, note.slot_from, note.subject_key))
        if lesson_id is None:
            continue
        out.append(
            {
                "lesson_id": lesson_id,
                "date": note.on_date.isoformat(),
                "text": note.text,
                # «2026-09-27T09:00» — местное время, в нём же его и выбирали.
                # В базе момент лежит с часовым поясом и читается в UTC,
                # поэтому переводим обратно в пояс бота, а не печатаем как есть.
                "remind": note.remind_at.astimezone().strftime("%Y-%m-%dT%H:%M")
                if note.remind_at
                else "",
            }
        )
    return out


async def _place(
    session: AsyncSession, telegram_id: int, lesson_id: int, on_date: date
) -> dict | None:
    """Ключ заметки по паре и дате; None — такой пары в этот день нет.

    Дату проверяем по самой паре: заметка на день без занятия никогда не
    показалась бы, а напоминание пришло бы в пустоту. Одним запросом по
    колонкам, а не `session.get(Lesson)`: у пары даты грузятся следом
    (selectin), а нужны здесь только группа, слот и предмет.
    """
    row = (
        await session.execute(
            select(Lesson.group_id, Lesson.slot_from, Lesson.subject)
            .join(LessonDate, LessonDate.lesson_id == Lesson.id)
            .where(Lesson.id == lesson_id, LessonDate.on_date == on_date)
        )
    ).first()
    if row is None:
        return None
    group_id, slot_from, subject = row
    return dict(
        telegram_id=telegram_id,
        group_id=group_id,
        on_date=on_date,
        slot_from=slot_from,
        subject_key=fold_subject(subject),
    )


# Колонки уникального ключа места (uq_note_place): по ним ON CONFLICT
# находит уже существующую заметку.
_PLACE_COLUMNS = ("telegram_id", "group_id", "on_date", "slot_from", "subject_key")


def _at_place(key: dict) -> list:
    return [getattr(LessonNote, column) == key[column] for column in _PLACE_COLUMNS]


async def purge_spent(session: AsyncSession, telegram_id: int | None = None) -> None:
    """Удаляет строки без текста и без ждущего напоминания.

    Такая строка остаётся, когда напоминание ушло, а текста не было: рассыльщик
    отмечает отправку, но строку не трогает. Клиенту она уже не отдаётся
    (см. `_alive`), здесь она убирается из базы. При любой правке заметок
    человека чистим его строки — один запрос по индексу telegram_id;
    без аргумента чистятся строки всех (для рассыльщика после отправки).
    Коммит — на вызывающем.
    """
    stmt = delete(LessonNote).where(
        LessonNote.text == "",
        or_(LessonNote.remind_at.is_(None), LessonNote.remind_sent.is_(True)),
    )
    if telegram_id is not None:
        stmt = stmt.where(LessonNote.telegram_id == telegram_id)
    await session.execute(stmt)


async def set_text(
    session: AsyncSession,
    telegram_id: int,
    lesson_id: int,
    on_date: date,
    text: str,
) -> bool:
    """Пишет текст заметки; пустой стирает её вместе с напоминанием.

    Заметку убрали — напоминать больше не о чем, поэтому пустой текст снимает
    и напоминание, а строка удаляется. С непустым текстом напоминание, если
    оно стояло, остаётся как было.

    Запись — одним INSERT ... ON CONFLICT: два запроса на одно место (двойное
    нажатие, два устройства) иначе упирались бы в uq_note_place.
    """
    key = await _place(session, telegram_id, lesson_id, on_date)
    if key is None:
        return False

    text = (text or "").strip()[:MAX_TEXT]
    if text:
        stmt = insert(LessonNote).values(**key, text=text)
        stmt = stmt.on_conflict_do_update(
            index_elements=[getattr(LessonNote, c) for c in _PLACE_COLUMNS],
            set_={"text": stmt.excluded.text, "updated_at": func.now()},
        )
        await session.execute(stmt)
    else:
        await session.execute(delete(LessonNote).where(*_at_place(key)))
    await purge_spent(session, telegram_id)
    await session.commit()
    return True


async def set_reminder(
    session: AsyncSession,
    telegram_id: int,
    lesson_id: int,
    on_date: date,
    at: datetime | None,
) -> bool:
    """Ставит или снимает напоминание о заметке.

    Новое время снимает отметку об отправке: человек перенёс напоминание, и
    оно должно прийти заново. Снятое напоминание у заметки без текста
    стирает и саму строку.
    """
    key = await _place(session, telegram_id, lesson_id, on_date)
    if key is None:
        return False

    if at is not None:
        stmt = insert(LessonNote).values(**key, text="", remind_at=at, remind_sent=False)
        stmt = stmt.on_conflict_do_update(
            index_elements=[getattr(LessonNote, c) for c in _PLACE_COLUMNS],
            set_={
                "remind_at": stmt.excluded.remind_at,
                "remind_sent": False,
                "updated_at": func.now(),
            },
        )
        await session.execute(stmt)
    else:
        await session.execute(
            update(LessonNote)
            .where(*_at_place(key))
            .values(remind_at=None, remind_sent=False)
        )
    await purge_spent(session, telegram_id)
    await session.commit()
    return True


async def due(session: AsyncSession, now: datetime) -> list[LessonNote]:
    """Напоминания, которым пора уйти."""
    stmt = (
        select(LessonNote)
        .where(
            LessonNote.remind_at.is_not(None),
            LessonNote.remind_sent.is_(False),
            LessonNote.remind_at <= now,
        )
        .order_by(LessonNote.remind_at)
        .limit(50)
    )
    return list(await session.scalars(stmt))


async def lesson_of(session: AsyncSession, note: LessonNote) -> tuple[Group, Lesson] | None:
    """Группа и пара, к которым привязана заметка, — для текста напоминания."""
    stmt = (
        select(Group, Lesson)
        .join(Lesson, Lesson.group_id == Group.id)
        .join(LessonDate, LessonDate.lesson_id == Lesson.id)
        .where(
            Lesson.group_id == note.group_id,
            Lesson.slot_from == note.slot_from,
            LessonDate.on_date == note.on_date,
        )
    )
    for group, lesson in await session.execute(stmt):
        if fold_subject(lesson.subject) == note.subject_key:
            return group, lesson
    return None
