"""Точка входа: запуск бота (long polling)."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time
from datetime import timedelta

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand

from .config import settings
from .db.session import SessionLocal, engine, init_db
from .handlers import schedule
from .services import button_service, exam_service, notify_service, source_service
from .webapp import public_url
from .webapp.server import start_webapp

# Как часто сверяться с адресом, который публикует туннель. Это чтение файла,
# в Telegram уходит только смена адреса, поэтому опрос можно держать частым:
# после переподключения туннеля кнопки чинятся за несколько секунд.
POLL_PUBLIC_URL_SECONDS = 5
# Как часто заглядывать в очередь сообщений — изменений расписания и
# напоминаний. Появляются они редко, но ждать их в очереди незачем: проверка —
# два запроса по индексу.
NOTIFY_POLL_SECONDS = 30
# Через сколько повторить обход сайта после сбоя: ждать целый период
# SCHEDULE_REFRESH_HOURS (по умолчанию шесть часов), пока файл не обновится
# из-за минутного отказа сайта, незачем.
REFRESH_RETRY_SECONDS = 15 * 60
# Сколько ждём остановки веб-сервера: docker stop даёт процессу десять секунд,
# а aiohttp по умолчанию дожидается закрытия соединений до минуты.
WEBAPP_STOP_TIMEOUT = 5

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger(__name__)


async def _set_commands(bot: Bot) -> None:
    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Открыть расписание"),
            BotCommand(command="app", description="Открыть приложение"),
        ]
    )


async def _keep_buttons_alive(bot: Bot) -> None:
    """Держит кнопки приложения на актуальном адресе туннеля.

    Адрес быстрого туннеля меняется при каждом переподключении, а кнопки
    живут на стороне Telegram: пока их не переставить, они открывают мёртвую
    страницу. Кнопок два вида — меню чата и кнопки под сообщениями бота
    (приветствие, уведомления, напоминания), — и обе переводятся на новый
    адрес здесь же, см. button_service. Без этого после каждого перезапуска
    приходилось заново нажимать /start.

    Ставит кнопки сразу и дальше проверяет адрес по кругу. Одно чтение адреса
    на проход — иначе кнопка и запомненное значение расходятся: при старте
    контейнеров бот и туннель поднимаются одновременно, и между двумя
    чтениями адрес успевает смениться. Тогда кнопка осталась бы на старом
    адресе, а сторож считал бы, что всё в порядке.

    Меню и сообщения помнят свой адрес раздельно: сообщение, упёршееся в
    сеть, повторяется на следующем круге, и переставлять ради него кнопку
    меню во всех чатах незачем.

    Адрес, доставленный не полностью, не считается доставленным, но и не
    повторяется каждые пять секунд: пауза растёт, а попыток не больше
    UrlSync.MAX_ATTEMPTS (дальше ждём новой смены адреса). Сам цикл не должен
    умирать: упавшая задача молчит, и кнопки перестали бы переезжать вовсе.
    """
    menu = UrlSync()
    messages = UrlSync()
    while True:
        try:
            url = public_url.current()
            now = _now()
            if menu.due(url, now):
                try:
                    complete = await button_service.point_menu(bot, url)
                except Exception:  # сеть или лимиты Telegram
                    log.exception("Не удалось обновить кнопку меню")
                    complete = False
                if complete:
                    log.info("Кнопка меню ведёт на %s", url or "список команд")
                    menu.delivered()
                else:
                    menu.fail("кнопки меню", now)

            # сообщение запомнено уже после обхода, и его кнопка осталась на
            # прежнем адресе — пройти по таблице придётся ещё раз
            if url and button_service.take_recheck():
                messages.reset()
            if url and messages.due(url, now):
                try:
                    complete = await button_service.point_messages(bot, url)
                except Exception:  # база или сеть
                    log.exception("Не удалось обновить кнопки под сообщениями")
                    complete = False
                if complete:
                    messages.delivered()
                else:
                    messages.fail("кнопки под сообщениями", now)
        except Exception:  # noqa: BLE001 — сторож не должен умереть от одного сбоя
            log.exception("Сбой сторожа кнопок, продолжаю")
        await asyncio.sleep(POLL_PUBLIC_URL_SECONDS)


def _now() -> float:
    """Монотонное время для пауз между повторами (в тестах подменяется)."""
    return time.monotonic()


class UrlSync:
    """Учёт доставки одного адреса: доставлен, когда повторить, когда бросить.

    Новый адрес начинает всё с нуля. Неудачная доставка откладывает повтор на
    30, 60, 120 … секунд (не дольше десяти минут); после MAX_ATTEMPTS неудач
    адрес больше не пробуем, пока он не сменится, — вечный повтор каждые пять
    секунд долбил бы Telegram, а при постоянной ошибке (отозван токен) ничего
    бы не менял.
    """

    MAX_ATTEMPTS = 6
    BASE_PAUSE = 30.0
    MAX_PAUSE = 600.0

    def __init__(self) -> None:
        self.url: str | None = None
        self.done = False
        self.attempts = 0
        self.next_at = 0.0

    def reset(self) -> None:
        self.done = False
        self.attempts = 0
        self.next_at = 0.0

    def due(self, url: str, now: float) -> bool:
        """Пора ли доставлять этот адрес."""
        if url != self.url:
            self.url = url
            self.reset()
        return (
            not self.done and self.attempts < self.MAX_ATTEMPTS and now >= self.next_at
        )

    def delivered(self) -> None:
        self.done = True

    def failed(self, now: float) -> bool:
        """Записывает неудачу -> True, когда попытки кончились."""
        self.attempts += 1
        self.next_at = now + min(
            self.BASE_PAUSE * 2 ** (self.attempts - 1), self.MAX_PAUSE
        )
        return self.attempts >= self.MAX_ATTEMPTS

    def fail(self, what: str, now: float) -> None:
        """failed() с записью в журнал."""
        if self.failed(now):
            log.error(
                "%s: доставка на %s не удалась %s раз, больше не пробую до смены адреса",
                what, self.url, self.attempts,
            )
        else:
            log.warning(
                "%s: доставка на %s неполная, повтор через %.0f с",
                what, self.url, self.next_at - now,
            )


async def _refresh_round() -> float:
    """Один обход сайта -> через сколько секунд идти снова.

    После временного сбоя (сеть, таймаут, 5xx сайта) — через
    REFRESH_RETRY_SECONDS, а не через весь период: сайт университета отвечает
    неровно, и минутный отказ не должен оставлять расписания без проверки на
    шесть часов. Файл, плохой сам (не разобран, повреждён, не Excel), быстрого
    повтора не получает: он остался бы тем же, а каждая попытка добавляла бы
    строку в import_logs — до девяноста шести в сутки на файл.
    """
    normal = settings.refresh_hours * 3600
    try:
        async with SessionLocal() as session:
            await source_service.sync_catalog(session, force=True)
        report = await source_service.refresh_all(
            timedelta(hours=settings.refresh_hours)
        )
    except Exception:  # сеть или сайт недоступны — попробуем скоро
        log.exception("Обновление расписаний не удалось")
        return REFRESH_RETRY_SECONDS
    if report.failed:
        log.warning(
            "Не обновилось расписаний: %s, повторим через %s мин",
            report.failed, REFRESH_RETRY_SECONDS // 60,
        )
        return REFRESH_RETRY_SECONDS
    if report.rejected:
        log.warning(
            "Отвергнуто расписаний: %s (файл плох сам), повтор в обычный срок",
            report.rejected,
        )
    return normal


async def _refresh_exams_round() -> float:
    """Один обход раздела экзаменов -> через сколько секунд идти снова.

    Своим шагом, а не внутри `_refresh_round`: сбой экзаменов не должен
    объявлять неудачным обновление пар, и наоборот.
    """
    try:
        if await exam_service.refresh_exams():
            return settings.refresh_hours * 3600
    except Exception:  # сеть или база — попробуем скоро
        log.exception("Обновление экзаменов не удалось")
    return REFRESH_RETRY_SECONDS


async def _keep_schedules_fresh() -> None:
    """Держит в базе все расписания каталога.

    При старте докачивается всё, чего ещё нет, — после этого в настройках
    группы любого факультета видны сразу, без ожидания. Дальше раз в
    SCHEDULE_REFRESH_HOURS сверяемся с сайтом условными запросами: учебный
    отдел правит файлы по тем же адресам, и пока файл не менялся, проверка
    стоит один ответ 304 без тела. Новые группы из обновлённого файла
    добавляются в таблицу groups, старые не удаляются.

    Экзамены обходятся следом тем же кругом: их полтора десятка файлов, и
    отдельная задача со своим расписанием им не нужна.
    """
    while True:
        await asyncio.sleep(min(await _refresh_round(), await _refresh_exams_round()))


async def _deliver_messages(bot: Bot) -> None:
    """Разносит уведомления о правках расписания и напоминания о заметках.

    Отдельной задачей, а не сразу после разбора файла: обновление идёт пачкой
    по всему каталогу сайта, и рассылка посреди него растянула бы загрузку.
    Напоминания живут здесь же — им нужен тот же круг и тот же бот, а точность
    в полминуты для «напомнить за день до пары» с запасом достаточна.

    Две работы в разных try: сбой уведомлений не должен оставлять без
    напоминаний, а сбой напоминаний — без уведомлений.
    """
    while True:
        for what, job in (
            ("уведомления", notify_service.send_pending),
            ("напоминания", notify_service.send_reminders),
        ):
            try:
                await job(bot)
            except Exception:  # сеть, лимиты Telegram или база — повторим на следующем круге
                log.exception("Рассылка (%s) не удалась", what)
        await asyncio.sleep(NOTIFY_POLL_SECONDS)


def _stop_on_signals() -> None:
    """До старта опроса превращает SIGTERM и SIGINT в отмену главной задачи.

    Python в контейнере — процесс с PID 1, а ядро не доставляет такому
    процессу сигналы, на которые не поставлен обработчик: SIGTERM от
    `docker stop` молча игнорировался бы, и через десять секунд контейнер
    убивали бы SIGKILL'ом. Aiogram ставит свои обработчики (start_polling с
    handle_signals по умолчанию) и останавливает опрос штатно, но только когда
    опрос уже идёт. Остальное время — миграция БД, запуск веб-сервера — эти
    обработчики прикрывают. Когда опрос начнётся, aiogram заменит их своими.
    """
    task = asyncio.current_task()
    if task is None:
        return
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        # NotImplementedError: Windows не умеет, там остаётся Ctrl+C
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(sig, task.cancel)


async def _quietly(what: str, awaitable) -> None:
    """Дожидается шага остановки; сбой одного шага не должен пропускать следующие."""
    try:
        await awaitable
    except Exception:  # noqa: BLE001
        log.exception("Остановка: %s не закрылось как надо", what)


async def _shutdown(bot: Bot, tasks: list[asyncio.Task], runner) -> None:
    """Гасит всё, что подняла main(), в обратном порядке и до конца.

    Задачи не просто отменяются, а дожидаются: иначе они доживали бы до
    закрытия движка БД и падали на закрытом пуле.
    """
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    if runner is not None:
        await _quietly(
            "веб-сервер", asyncio.wait_for(runner.cleanup(), WEBAPP_STOP_TIMEOUT)
        )
    await _quietly("сессия бота", bot.session.close())
    await _quietly("движок БД", engine.dispose())


async def main() -> None:
    if not settings.bot_token:
        raise SystemExit("Не задан BOT_TOKEN — заполните .env (см. .env.example)")

    _stop_on_signals()

    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.include_router(schedule.router)

    tasks: list[asyncio.Task] = []
    runner = None
    try:
        await init_db()
        await _set_commands(bot)
        tasks = [
            asyncio.create_task(_keep_buttons_alive(bot), name="buttons"),
            asyncio.create_task(_keep_schedules_fresh(), name="schedules"),
            asyncio.create_task(_deliver_messages(bot), name="messages"),
        ]

        # Веб-сервер Mini App живёт в том же процессе, что и бот.
        runner = await start_webapp()
        logging.info("Бот запущен")
        await dp.start_polling(bot)
    finally:
        await _shutdown(bot, tasks, runner)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit, asyncio.CancelledError) as exc:
        logging.info("Остановлено: %s", exc or type(exc).__name__)
