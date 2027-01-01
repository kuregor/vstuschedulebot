"""Выборки расписания для API приложения."""
from __future__ import annotations

from sqlalchemy import func, literal_column, select
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..db.models import Group, Lesson, ScheduleSource, User
from ..parsing.semester import Semester
from .import_service import semester_of


async def get_group(session: AsyncSession, group_id: int) -> Group | None:
    return await session.get(Group, group_id)


async def get_user(session: AsyncSession, telegram_id: int) -> User | None:
    return await session.scalar(select(User).where(User.telegram_id == telegram_id))


async def all_user_ids(session: AsyncSession) -> list[int]:
    """Telegram id всех, кто уже пользовался ботом."""
    rows = await session.execute(select(User.telegram_id))
    return [row[0] for row in rows]


async def ensure_user(session: AsyncSession, telegram_id: int) -> None:
    """Заводит строку пользователя, если её ещё нет.

    По списку пользователей бот переставляет кнопку меню, когда меняется
    адрес приложения. Человек, который нажал /start и ещё не выбрал группу,
    в этот список иначе не попадал бы, и его кнопка осталась бы на мёртвом
    адресе: /start ставит кнопку лично его чату, а она главнее общей.
    """
    await session.execute(
        insert(User).values(telegram_id=telegram_id).on_conflict_do_nothing()
    )
    await session.commit()


async def set_user_group(session: AsyncSession, telegram_id: int, group_id: int) -> None:
    """Запоминает выбранную группу.

    Одним INSERT ... ON CONFLICT: два параллельных первых запроса человека
    («прочитал, потом вставил») иначе упирались бы в первичный ключ. Строка
    обновляется только при настоящей смене группы, как и раньше — совпавший
    выбор не порождает лишнего UPDATE.
    """
    stmt = insert(User).values(telegram_id=telegram_id, group_id=group_id)
    stmt = stmt.on_conflict_do_update(
        index_elements=[User.telegram_id],
        set_={"group_id": stmt.excluded.group_id},
        where=User.group_id.is_distinct_from(stmt.excluded.group_id),
    )
    await session.execute(stmt)
    await session.commit()


async def set_user_notify(session: AsyncSession, telegram_id: int, on: bool) -> None:
    """Включает или выключает сообщения об изменениях расписания."""
    stmt = insert(User).values(telegram_id=telegram_id, notify=on)
    stmt = stmt.on_conflict_do_update(
        index_elements=[User.telegram_id],
        set_={"notify": stmt.excluded.notify},
        where=User.notify.is_distinct_from(stmt.excluded.notify),
    )
    await session.execute(stmt)
    await session.commit()


async def set_user_prefs(session: AsyncSession, telegram_id: int, prefs: dict) -> dict:
    """Дописывает личные настройки приложения -> все настройки после записи.

    Ключи, которых в запросе нет, остаются как были: настройка, заведённая
    новой версией приложения, не должна пропадать из-за старой версии,
    оставшейся в кэше другого телефона. Не изменилось ничего — не пишем.

    Слияние делает сама база (`prefs || новые`) внутри ON CONFLICT: с двух
    устройств сразу можно писать разные ключи, и ни одно не затрёт другое,
    как затирало бы «прочитал, слил в памяти, записал».
    """
    if not prefs:
        # Нечего дописывать. Строку не заводим и NULL («ещё ничего не
        # сохраняли») в `{}` не превращаем: по этому признаку приложение
        # решает, отдавать ли боту свои настройки.
        user = await get_user(session, telegram_id)
        return dict((user.prefs if user is not None else None) or {})

    stmt = insert(User).values(telegram_id=telegram_id, prefs=prefs)
    merged = func.coalesce(User.prefs, literal_column("'{}'::jsonb")).op(
        "||", return_type=JSONB
    )(stmt.excluded.prefs)
    stmt = stmt.on_conflict_do_update(
        index_elements=[User.telegram_id],
        set_={"prefs": merged},
        where=merged.is_distinct_from(User.prefs),
    ).returning(User.prefs)
    result = (await session.execute(stmt)).scalar_one_or_none()
    await session.commit()
    if result is not None:
        return dict(result)
    # Условие не сработало: у человека уже ровно такие настройки.
    user = await get_user(session, telegram_id)
    return dict((user.prefs if user is not None else None) or {})


async def source_stamp(session: AsyncSession, source_id: int | None) -> str:
    """Метка версии файла, из которого собрано расписание группы.

    ETag и Last-Modified меняются только когда учебный отдел перевыложил файл
    на сайте, — в отличие от fetched_at, который обновляется на каждой
    проверке, даже если сайт ответил 304. Поэтому метка годится в основу
    ETag ответа: пока она та же, расписание группы не менялось.

    Две добавки. `date_basis` — отпечаток правил расчёта дат: файл тот же, а
    даты после перезалива с новыми правилами другие, и без него клиенты
    получали бы 304 со старыми датами. И `fetched_at` для файлов, у которых
    сайт не присылает ни ETag, ни Last-Modified: иначе метка была бы
    постоянной, и такое расписание не обновилось бы у людей никогда.

    Запрос лёгкий: одна строка по первичному ключу, без пар и их дат.
    """
    if source_id is None:
        return ""
    row = (
        await session.execute(
            select(
                ScheduleSource.etag,
                ScheduleSource.last_modified,
                ScheduleSource.date_basis,
                ScheduleSource.fetched_at,
            ).where(ScheduleSource.id == source_id)
        )
    ).first()
    if row is None:
        return ""
    etag, last_modified, date_basis, fetched_at = row
    stamp = f"{etag or ''}|{last_modified or ''}|{date_basis or ''}"
    if not etag and not last_modified:
        stamp += f"|{fetched_at.isoformat() if fetched_at else ''}"
    return stamp


async def semester_of_source(session: AsyncSession, source_id: int | None) -> Semester:
    """Семестр, за который сейчас лежит расписание в файле источника."""
    source = await session.get(ScheduleSource, source_id) if source_id else None
    return semester_of(source)


async def semesters_of_groups(
    session: AsyncSession, names: set[str]
) -> dict[str, Semester]:
    """{группа: семестр её файла} — преподавателю, чьи пары собраны из разных файлов."""
    rows = await session.execute(
        select(Group.name, ScheduleSource)
        .join(ScheduleSource, ScheduleSource.id == Group.source_id)
        .where(Group.name.in_(names))
    )
    return {name: semester_of(source) for name, source in rows}


async def lessons_of_group(session: AsyncSession, group_id: int) -> list[Lesson]:
    stmt = (
        select(Lesson)
        .where(Lesson.group_id == group_id)
        .options(selectinload(Lesson.dates))
        .order_by(Lesson.week, Lesson.weekday, Lesson.slot_from, Lesson.id)
    )
    return list(await session.scalars(stmt))
