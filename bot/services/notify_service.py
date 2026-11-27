"""Рассылка уведомлений об изменениях в расписании.

Разницу считает импорт и складывает в schedule_changes; отсюда она уходит
тем, у кого эта группа выбрана. Отправка отделена от импорта намеренно:
файлы обновляются пачкой по 45 штук, а Telegram не любит очередь запросов
без передышки — и если бот перезапустится посреди рассылки, неотправленное
останется в таблице и уедет на следующем круге.
"""
from __future__ import annotations

import asyncio
import contextlib
import html
import logging
from datetime import datetime, timedelta, timezone

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
)
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import Group, Lesson, LessonNote, ScheduleChange, User
from ..db.session import SessionLocal
from ..utils.formatting import DOW_FULL
from . import button_service, notes_service

log = logging.getLogger(__name__)

# За один проход берём столько изменений: больше — только если бот долго
# лежал, и тогда остаток уедет следующим кругом.
BATCH = 50
# Пауза между сообщениями: Telegram считает частоту отправки.
SEND_PAUSE_SECONDS = 0.05
# Старое изменение уже не новость: в приложении его давно видно, а сообщение
# «аудитория 302 → 415» про позапрошлую неделю — просто шум.
STALE_AFTER = timedelta(days=3)
# Напоминание, опоздавшее на полдня (бот лежал), уже не помогает: пара либо
# прошла, либо вот-вот начнётся, и человек всё равно смотрит расписание сам.
REMINDER_STALE_AFTER = timedelta(hours=12)

# Сколько раз пробуем одно сообщение, прежде чем признать сбой временным, и
# пауза между попытками при сетевых сбоях и ответах 5xx (растёт с номером попытки).
RETRY_ATTEMPTS = 3
RETRY_PAUSE_SECONDS = 2.0
# Просьбу Telegram «подождите N секунд» выполняем, но не дольше: рассылка не
# должна стоять минутами на одном получателе.
MAX_RETRY_AFTER = 60
# Столько получателей подряд без ответа — и круг прерывается: Telegram или сеть
# лежат, а перебирать остальных, ожидая каждого по три попытки, значит
# простоять минуты впустую. Остаток уйдёт следующим кругом.
OUTAGE_LIMIT = 3

# Чем кончилась отправка одному получателю.
SENT = "sent"            # дошло
REFUSED = "refused"      # бот заблокирован, чат удалён: повтор не поможет
DROPPED = "dropped"      # Telegram отверг сам текст: повтор тот же текст не исправит
TEMPORARY = "temporary"  # сеть, 5xx, лимиты: не вышло сейчас, но может выйти позже

# Отказ BadRequest, после которого писать этому чату бесполезно.
DEAD_CHAT_MARKERS = (
    "chat not found",
    "user is deactivated",
    "bot was blocked",
    "bot was kicked",
    "peer_id_invalid",
    "have no rights to send",
)


async def _deliver(bot: Bot, chat_id: int, text: str) -> str:
    """Отправляет сообщение с кнопкой приложения -> SENT, REFUSED, DROPPED или TEMPORARY.

    Постоянный отказ (заблокировали бота, чата нет) повторять незачем. Просьбу
    подождать выполняем, сетевые сбои и 5xx повторяем с растущей паузой, всё
    остальное неизвестное считаем временным без повторов на месте: если это
    системная беда (отозван токен), круг оборвёт OUTAGE_LIMIT.

    Побочное следствие повторов — сообщение могло дойти, а ответ потеряться, и
    тогда получатель увидит его дважды. Лучше дважды, чем ни разу.
    """
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        last = attempt == RETRY_ATTEMPTS
        try:
            await button_service.send(bot, chat_id, text)
            return SENT
        except TelegramRetryAfter as exc:
            if last:
                log.warning("Сообщение для %s: Telegram всё ещё просит ждать", chat_id)
                return TEMPORARY
            await asyncio.sleep(min(exc.retry_after, MAX_RETRY_AFTER))
        except (TelegramForbiddenError, TelegramNotFound, TelegramMigrateToChat) as exc:
            log.info("Сообщение для %s не доставить: %s", chat_id, exc)
            return REFUSED
        except TelegramBadRequest as exc:
            if any(marker in (exc.message or "").lower() for marker in DEAD_CHAT_MARKERS):
                log.info("Сообщение для %s не доставить: %s", chat_id, exc)
                return REFUSED
            log.error("Telegram отверг сообщение для %s: %s", chat_id, exc)
            return DROPPED
        except (TelegramNetworkError, TelegramServerError) as exc:
            if last:
                log.warning("Сообщение для %s не ушло после %s попыток: %s",
                            chat_id, attempt, exc)
                return TEMPORARY
            await asyncio.sleep(RETRY_PAUSE_SECONDS * attempt)
        except TelegramAPIError as exc:
            log.warning("Сообщение для %s не ушло: %s", chat_id, exc)
            return TEMPORARY
    return TEMPORARY  # pragma: no cover


async def _recipients(session: AsyncSession, group_id: int) -> list[int]:
    """Кому писать: выбравшие эту группу и не отключившие уведомления."""
    rows = await session.execute(
        select(User.telegram_id).where(
            User.group_id == group_id, User.notify.is_(True)
        )
    )
    return [row[0] for row in rows]


def _is_stale(change: ScheduleChange, now: datetime) -> bool:
    created = change.created_at
    if created is None:
        return False
    if created.tzinfo is None:  # на случай базы без часового пояса
        created = created.replace(tzinfo=timezone.utc)
    return now - created > STALE_AFTER


async def send_pending(bot: Bot) -> int:
    """Отправляет неразосланные изменения -> сколько сообщений ушло.

    Строка отмечается разосланной после обработки всех её получателей и
    фиксируется сразу, не после всей пачки: упади бот на сороковой строке, и
    первые тридцать девять не ушли бы людям второй раз.

    Заблокировавший бота получатель строку не держит: отказ постоянный, её
    всё равно отметят. Временный сбой (сеть, 5xx, лимиты) отметке не мешает,
    если сообщение дошло хоть до кого-то, — повтор разослал бы его заново тем,
    кто уже получил. Не дошло ни до кого — строка остаётся в очереди и уходит
    следующим кругом (пока не станет STALE_AFTER).

    Осознанный компромисс при срабатывании OUTAGE_LIMIT. Если к этому моменту
    сообщение уже дошло хотя бы до одного получателя, строка отмечается
    разосланной, и те, до кого очередь не дошла (их считает `lost`), не
    получат его никогда: догонять их значило бы слать копию тем, кто её уже
    видел, ведь кто получил, а кто нет, в базе не хранится. Если же до
    прерывания не дошло ни до кого, строка остаётся в очереди целиком. Тот же
    итог у любого временного сбоя, не дошедшего до части получателей.
    """
    now = datetime.now(timezone.utc)
    sent = 0
    async with SessionLocal() as session:
        pending = list(
            await session.scalars(
                select(ScheduleChange)
                .where(ScheduleChange.notified.is_(False))
                .order_by(ScheduleChange.id)
                .limit(BATCH)
            )
        )
        if not pending:
            return 0

        silent = 0  # получателей подряд, у которых не вышло по временной причине
        for change in pending:
            if _is_stale(change, now):
                log.info("Изменение %s устарело, не рассылаем", change.id)
                change.notified = True
                await session.commit()
                continue

            delivered = lost = 0
            recipients = await _recipients(session, change.group_id)
            for index, chat_id in enumerate(recipients):
                # с кнопкой «открыть расписание», которую бот потом сам
                # переводит на новый адрес туннеля
                outcome = await _deliver(bot, chat_id, change.summary)
                if outcome == SENT:
                    delivered += 1
                    silent = 0
                elif outcome == TEMPORARY:
                    lost += 1
                    silent += 1
                else:  # REFUSED, DROPPED — остальных это не касается
                    silent = 0
                await asyncio.sleep(SEND_PAUSE_SECONDS)
                if silent >= OUTAGE_LIMIT:
                    lost += len(recipients) - index - 1
                    break
            sent += delivered

            if lost and not delivered:
                log.warning("Изменение %s не доставлено никому, повторим", change.id)
            else:
                if lost:
                    log.warning(
                        "Изменение %s: не дошло до %s получателей (временный сбой)",
                        change.id, lost,
                    )
                change.notified = True
                await session.commit()
            if silent >= OUTAGE_LIMIT:
                log.warning("Telegram не отвечает, рассылка прервана до следующего круга")
                break

    if sent:
        log.info("Разослано уведомлений об изменениях: %s", sent)
    return sent


def _reminder_text(group: Group, lesson: Lesson, note: LessonNote) -> str:
    """Напоминание о заметке: когда пара, что за пара и что записано."""
    when = f"{DOW_FULL[lesson.weekday - 1].lower()}, {note.on_date:%d.%m}"
    place = f"{when} · {lesson.start_time}"
    if lesson.room:
        place += f" · ауд. {html.escape(lesson.room)}"
    lines = [
        f"⏰ Напоминание — <b>{html.escape(group.name)}</b>",
        "",
        f"<b>{html.escape(lesson.subject)}</b>",
        place,
    ]
    if note.text:
        lines += ["", html.escape(note.text)]
    return "\n".join(lines)


async def send_reminders(bot: Bot) -> int:
    """Отправляет напоминания, которым подошло время -> сколько ушло.

    Напоминание забирается условным UPDATE: отметка ставится, только если у
    строки всё ещё то время, что мы прочитали. Круг долгий, а человек за это
    время мог перенести напоминание (новое время, remind_sent снова False)
    или удалить заметку. Раньше отметку ставили на объекте в памяти: новое
    напоминание помечалось отправленным и пропадало, а удалённая строка валила
    весь commit (StaleDataError). Теперь перенесённое остаётся ждать своего
    часа, удалённое молча пропускается.

    Отметка остаётся, если пары в расписании уже нет или человек заблокировал
    бота: такое напоминание не должно возвращаться на каждом круге. Временный
    сбой (сеть, лимиты) отметку снимает — напоминание уйдёт следующим кругом,
    пока не станет REMINDER_STALE_AFTER.

    В конце круга, если хоть одно напоминание ушло, чистятся отработавшие
    строки без текста (`notes_service.purge_spent`): отметка отправки у них
    осталась, а нужды в строке больше нет. Снятая временным сбоем отметка
    строку от чистки бережёт — напоминание ещё ждёт отправки. Круг, в котором
    ничего не ушло (заблокированный получатель, пары уже нет), не чистит:
    такие строки уберёт ближайший круг с отправкой или правка заметок самим
    человеком, а лишний DELETE на пустом круге не нужен.
    """
    now = datetime.now().astimezone()
    sent = 0
    async with SessionLocal() as session:
        pending = await notes_service.due(session, now)
        if not pending:
            return 0

        silent = 0  # подряд не доставленных по временной причине
        for note in pending:
            if silent >= OUTAGE_LIMIT:
                log.warning("Telegram не отвечает, напоминания отложены до следующего круга")
                break
            if not await _claim(session, note):
                log.info("Напоминание %s перенесено или удалено, пропускаем", note.id)
                continue

            planned = note.remind_at
            if planned is not None and planned.tzinfo is None:
                planned = planned.replace(tzinfo=timezone.utc)
            if planned is not None and now - planned > REMINDER_STALE_AFTER:
                log.info("Напоминание %s опоздало, не шлём", note.id)
                continue

            place = await notes_service.lesson_of(session, note)
            if place is None:  # пару убрали из расписания — напоминать не о чем
                log.info("Напоминание %s: пары уже нет в расписании", note.id)
                continue

            group, lesson = place
            try:
                outcome = await _deliver(
                    bot, note.telegram_id, _reminder_text(group, lesson, note)
                )
            except BaseException:
                # упали посреди отправки (в том числе при остановке бота):
                # отметку снимаем, чтобы напоминание не пропало
                with contextlib.suppress(Exception):
                    await asyncio.shield(_release(session, note))
                raise
            if outcome == SENT:
                sent += 1
                silent = 0
            elif outcome == TEMPORARY:
                await _release(session, note)
                silent += 1
            else:
                silent = 0
            await asyncio.sleep(SEND_PAUSE_SECONDS)

        if sent:
            # уборка не должна отнимать у круга итог: сбой базы здесь повторится
            # на следующем круге, а отправленное уже не вернуть
            try:
                await notes_service.purge_spent(session)
                await session.commit()
            except Exception:  # noqa: BLE001
                log.exception("Уборка отработавших напоминаний не удалась")
                with contextlib.suppress(Exception):
                    await session.rollback()

    if sent:
        log.info("Отправлено напоминаний: %s", sent)
    return sent


def _same_reminder(note: LessonNote):
    """Условие «это то самое напоминание, что мы прочитали»."""
    return (LessonNote.id == note.id, LessonNote.remind_at == note.remind_at)


async def _claim(session: AsyncSession, note: LessonNote) -> bool:
    """Помечает напоминание отправленным -> True, если оно ещё наше.

    False — строку тем временем удалили или перенесли: UPDATE не нашёл её с
    прежним временем и неотправленной отметкой.
    """
    result = await session.execute(
        update(LessonNote)
        .where(*_same_reminder(note), LessonNote.remind_sent.is_(False))
        .values(remind_sent=True)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return result.rowcount == 1


async def _release(session: AsyncSession, note: LessonNote) -> None:
    """Снимает отметку об отправке, если напоминание за это время не меняли."""
    await session.execute(
        update(LessonNote)
        .where(*_same_reminder(note), LessonNote.remind_sent.is_(True))
        .values(remind_sent=False)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
