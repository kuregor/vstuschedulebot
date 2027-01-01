"""Веб-сервер Mini App: статика + JSON API. Работает в одном процессе с ботом."""
from __future__ import annotations

import hashlib
import json
import logging
import time
from collections import deque
from datetime import date, datetime, timedelta
from pathlib import Path

from aiohttp import web
from sqlalchemy.exc import IntegrityError

from ..config import settings
from ..db.session import SessionLocal
from ..services import exam_service as exams_svc
from ..services import notes_service as notes_svc
from ..services import schedule_service as svc
from ..services import source_service as sources_svc
from ..services import teacher_service as teacher_svc
from . import public_url
from .api import (
    SOURCE_URL_MAX,
    TEACHER_NAME_MAX,
    clean_prefs,
    etag_matches,
    exams_etag,
    exams_json,
    schedule_etag,
    schedule_json,
    settings_json,
    source_json,
    source_of_group,
    teacher_etag,
    teacher_json,
    teachers_etag,
    teachers_json,
)
from .auth import InitDataError, user_id_from_init_data

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parents[2] / "webapp"
# Файлы, от которых зависит версия приложения в адресах статики.
VERSIONED_ASSETS = ("app.js", "app.css", "telegram-web-app.js")
# Год: адрес со старой версией никто больше не запросит, index на него не ссылается.
IMMUTABLE_MAX_AGE = 365 * 24 * 3600

# Id в базе — Integer (int32): число побольше уже не найдётся и роняет запрос.
INT32_MAX = 2**31 - 1
# Тела запросов у API крошечные (заметка — до 500 символов); больше не читаем.
MAX_BODY_BYTES = 64 * 1024
# Напоминание: чуть «в прошлом» допустимо (минута набирается дольше, чем
# приходит запрос), дальше года вперёд — опечатка в годе.
REMINDER_PAST_GRACE = timedelta(minutes=1)
REMINDER_HORIZON = timedelta(days=366)


def _init_data(request: web.Request) -> str:
    # Только заголовок. Из адреса (?init_data=) не берём: адрес попадает в
    # журнал доступа, а в initData лежит подпись, пригодная к повторному входу.
    return request.headers.get("X-Telegram-Init-Data", "")


def _unauthorized(message: str, reason: str = "") -> web.HTTPUnauthorized:
    """Ответ 401. С причиной (`expired`) тело — JSON, иначе простой текст, как раньше.

    Клиент показывает текст ответа как есть, а по `reason` решает, что делать:
    при `expired` просит перезапустить приложение. Поэтому в JSON текст лежит
    и в `error`, и в `message`.
    """
    if not reason:
        return web.HTTPUnauthorized(text=message)
    body = json.dumps(
        {"error": message, "message": message, "reason": reason}, ensure_ascii=False
    )
    return web.HTTPUnauthorized(text=body, content_type="application/json")


def _user_id(request: web.Request) -> int | None:
    """Telegram id из подписанных данных запуска; None — гостевой режим."""
    raw = _init_data(request)
    if not raw:
        if settings.webapp_allow_insecure:
            return None
        raise _unauthorized("Откройте приложение через Telegram")
    try:
        return user_id_from_init_data(raw, settings.bot_token)
    except InitDataError as exc:
        if settings.webapp_allow_insecure:
            log.warning("initData не прошла проверку (отладочный режим): %s", exc)
            return None
        raise _unauthorized(f"Проверка Telegram не пройдена: {exc}", exc.reason) from exc


# ── проверка входа ─────────────────────────────────────────────────────


def _bad_request(text: str) -> web.HTTPBadRequest:
    return web.HTTPBadRequest(text=text)


def _int_value(value, what: str, maximum: int = INT32_MAX) -> int:
    """Целое от 1 до `maximum` из JSON или адреса; иначе 400.

    `int()` сам по себе слишком добр: пускает `True`, `3.7`, «1_000» и
    «١٢٣», а слишком большое число проходит дальше и роняет запрос к базе.
    """
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise _bad_request(f"Неверно указан {what}")
    if isinstance(value, str):
        if not (value.isascii() and value.isdigit()):
            raise _bad_request(f"Неверно указан {what}")
        value = int(value)
    if not 1 <= value <= maximum:
        raise _bad_request(f"Неверно указан {what}")
    return value


async def _json_body(request: web.Request) -> dict:
    """Тело запроса как объект JSON; всё остальное — 400, а не 500."""
    try:
        body = await request.json()
    except (ValueError, RecursionError) as exc:  # не JSON, не UTF-8, слишком вложенный
        raise _bad_request("Тело запроса должно быть JSON") from exc
    if not isinstance(body, dict):
        raise _bad_request("Тело запроса должно быть объектом JSON")
    return body


def _query_group(request: web.Request) -> int | None:
    """Группа из адреса (?group_id=); пусто — группу назовёт сервер."""
    asked = request.query.get("group_id")
    return _int_value(asked, "номер группы") if asked else None


def _lesson_and_date(body: dict) -> tuple[int, date]:
    lesson_id = _int_value(body.get("lesson_id"), "номер пары")
    raw = body.get("date")
    try:
        if not isinstance(raw, str):
            raise ValueError
        return lesson_id, date.fromisoformat(raw)
    except ValueError as exc:
        raise _bad_request("Не указана дата заметки") from exc


# ── ограничение частоты ────────────────────────────────────────────────


class RateLimiter:
    """Не больше `limit` обращений за `window` секунд на ключ; хранится в памяти.

    Любой человек с Telegram проходит проверку подписи, поэтому подпись сама
    по себе от нагрузки не защищает: одна учётная запись могла бы гонять
    скачивание файла или сборку справочника по всем группам без передышки.
    Процесс один, потому и счётчики в памяти — общая база для этого не нужна.
    """

    PRUNE_ABOVE = 5000  # ключей; больше — вычищаем остывшие, чтобы не росло

    def __init__(self, limit: int, window: float, clock=time.monotonic) -> None:
        self.limit = limit
        self.window = window
        self._clock = clock
        self._hits: dict[object, deque[float]] = {}

    def retry_after(self, key: object) -> int:
        """0 — можно, обращение учтено; иначе через сколько секунд повторить."""
        now = self._clock()
        if len(self._hits) > self.PRUNE_ABOVE:
            self._prune(now)
        hits = self._hits.setdefault(key, deque())
        while hits and now - hits[0] >= self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            return max(1, int(self.window - (now - hits[0])) + 1)
        hits.append(now)
        return 0

    def _prune(self, now: float) -> None:
        for key in [k for k, h in self._hits.items() if not h or now - h[-1] >= self.window]:
            del self._hits[key]

    def reset(self) -> None:
        self._hits.clear()


# Скачивание файла с сайта: нормальному человеку хватает пары нажатий.
SOURCE_LIMITER = RateLimiter(limit=6, window=60)
# Справочник и расписание преподавателя при промахе кэша — тяжёлая выборка
# по всем группам. Ответы 304 в счёт не идут.
DIRECTORY_LIMITER = RateLimiter(limit=30, window=60)


def _throttle(limiter: RateLimiter, user_id: int | None) -> None:
    """429, если человек превысил лимит; гости (отладка) делят один счётчик."""
    wait = limiter.retry_after(user_id if user_id is not None else "guest")
    if wait:
        raise web.HTTPTooManyRequests(
            text=f"Слишком часто. Повторите через {wait} с",
            headers={"Retry-After": str(wait)},
        )


async def handle_settings(request: web.Request) -> web.Response:
    """Экран настроек: каталог сайта, состояние загрузок и текущий выбор.

    Каталог не сверяется с сайтом на каждый запрос — этим занимается фоновая
    задача. Только на пустой базе (первый запуск) читаем его сразу, иначе
    первый открывший настройки увидел бы пустой экран.
    """
    user_id = _user_id(request)
    async with SessionLocal() as session:
        sources = await sources_svc.list_sources(session)
        if not sources:
            sources = await sources_svc.sync_catalog(session)
        selected = None
        notify = True
        if user_id is not None:
            user = await svc.get_user(session, user_id)
            selected = user.group if user and user.group_id else None
            notify = user.notify if user is not None else True
        # Группа, которой уже нет в файле, отвязана от него (source_id пуст), но
        # выбор у человека остался: файл ищем по уровню, факультету и курсу, а
        # саму группу ставим в список первой, иначе клиент не найдёт её среди
        # групп и решит, что она «из другого курса».
        source = source_of_group(sources, selected)
        groups = (
            await sources_svc.groups_of_source(session, source.id) if source is not None else []
        )
        if selected is not None and all(g.id != selected.id for g in groups):
            groups = [selected, *groups]
        return web.json_response(
            settings_json(sources, groups, selected, notify, selected_source=source)
        )


async def handle_pick_source(request: web.Request) -> web.Response:
    """Выбор файла расписания в настройках.

    Обычно файл уже загружен фоновой задачей, и ответ — просто список его
    групп. Если нет (первые минуты после запуска на пустой базе), качаем сейчас.
    """
    user_id = _user_id(request)  # проверка подписи Telegram; сам выбор общий для всех
    body = await _json_body(request)
    url = body.get("url", "")
    if not isinstance(url, str):
        raise _bad_request("Неверно указан файл расписания")
    url = url.strip()
    if not url:
        raise _bad_request("Не указан файл расписания")
    if len(url) > SOURCE_URL_MAX:
        raise _bad_request("Неверно указан файл расписания")

    async with SessionLocal() as session:
        source = await sources_svc.get_source(session, url)
        if source is None:
            raise web.HTTPNotFound(text="Такого расписания нет в каталоге сайта")
        if source.status != sources_svc.STATUS_OK:
            # Не загруженный ещё файл set_enabled качает прямо сейчас с сайта
            # университета — это дорого. Гость (отладка без подписи) его не
            # запустит вовсе, остальным — не чаще нескольких раз в минуту.
            if user_id is None:
                raise web.HTTPForbidden(
                    text="Без входа через Telegram новое расписание не загрузить"
                )
            _throttle(SOURCE_LIMITER, user_id)
        if user_id is not None:  # гость выбор не сохраняет: файл общий для всех
            source = await sources_svc.set_enabled(session, url, True)
            if source is None:
                raise web.HTTPNotFound(text="Такого расписания нет в каталоге сайта")
        groups = await sources_svc.groups_of_source(session, source.id)
        return web.json_response(
            {
                "source": source_json(source),
                "groups": [{"id": g.id, "name": g.name} for g in groups],
            }
        )


async def handle_schedule(request: web.Request) -> web.Response:
    """Расписание группы; при неизменившемся файле — 304 без тела.

    Пары и их даты — самая тяжёлая часть запроса (сотни строк на группу), а
    меняются они только когда учебный отдел перевыложил файл на сайте.
    Поэтому сначала считаем версию ответа по лёгким полям и сверяем её с
    присланной: совпала — отвечаем 304, и ни lessons, ни lesson_dates из базы
    не читаются вовсе. Приложение в этот момент уже показывает расписание из
    своего кэша, так что для человека ответ мгновенный.

    Запрос только читает. Выбор группы сохраняет POST /api/group: раньше
    этот GET заодно переписывал выбор, и приложение со старым кэшем на
    другом устройстве молча возвращало прежнюю группу.
    """
    user_id = _user_id(request)
    group_id = _query_group(request)

    async with SessionLocal() as session:
        if group_id:
            group = await svc.get_group(session, group_id)
        else:
            user = await svc.get_user(session, user_id) if user_id is not None else None
            group = user.group if user and user.group_id else None

        if group is None:
            # Группа выбирается в настройках — туда и отправляем.
            return web.json_response(
                {
                    "empty": True,
                    "message": "Откройте «Настройки» и выберите факультет, курс и группу — "
                    "расписание загрузится с сайта ВолгГТУ.",
                }
            )

        today = date.today()
        stamp = await svc.source_stamp(session, group.source_id)
        etag = schedule_etag(group, stamp, today)
        if etag_matches(request.headers.get("If-None-Match"), etag):
            return web.Response(status=304, headers={"ETag": etag})

        lessons = await svc.lessons_of_group(session, group.id)
        semester = await svc.semester_of_source(session, group.source_id)
        payload = schedule_json(group, lessons, today, version=etag, semester=semester)

    return web.json_response(payload, headers={"ETag": etag})


def _dumps_utf8(payload) -> str:
    """JSON с кириллицей как есть, а не \\uXXXX: справочник преподавателей из
    одних имён и предметов, и с экранированием он весил вдвое с лишним больше."""
    return json.dumps(payload, ensure_ascii=False)


async def handle_teachers(request: web.Request) -> web.Response:
    """Справочник преподавателей для шторки выбора.

    Все преподаватели всех файлов — для поиска по фамилии, и отдельно те, кто
    ведёт у группы человека: с них шторка открывается. Имена уже сведены к
    одному виду (см. teacher_service), по ним же потом просят расписание.
    """
    user_id = _user_id(request)
    asked = _query_group(request)
    async with SessionLocal() as session:
        group_id = await _group_for(session, asked, user_id)
        # Справочник меняется только с перезаливом файлов: пока каталог тот
        # же, отвечаем 304 и пары не читаем — как у /api/schedule.
        etag = teachers_etag(group_id, await teacher_svc.catalog_stamp(session))
        if etag_matches(request.headers.get("If-None-Match"), etag):
            return web.Response(status=304, headers={"ETag": etag})
        _throttle(DIRECTORY_LIMITER, user_id)  # дальше — тяжёлая выборка
        group = await svc.get_group(session, group_id) if group_id else None
        names = await teacher_svc.all_names(session)
        everyone = teacher_svc.summarize(await teacher_svc.directory_rows(session), names)
        at_group = (
            teacher_svc.summarize(await teacher_svc.directory_rows(session, group.id), names)
            if group is not None
            else {}
        )
    return web.json_response(
        teachers_json(everyone, at_group, group, version=etag),
        headers={"ETag": etag},
        dumps=_dumps_utf8,
    )


def _query_teacher(request: web.Request) -> str:
    """Имя преподавателя из адреса (?name=), приведённое к виду справочника."""
    raw_name = request.query.get("name", "")
    if len(raw_name) > 2 * TEACHER_NAME_MAX:  # до чистки: регулярки на длинной строке ни к чему
        raise _bad_request("Слишком длинное имя преподавателя")
    name = teacher_svc.clean_name(raw_name)
    if not name:
        raise _bad_request("Не указан преподаватель")
    if len(name) > TEACHER_NAME_MAX:
        raise _bad_request("Слишком длинное имя преподавателя")
    return name


async def handle_exams(request: web.Request) -> web.Response:
    """Экзамены: группы (?group_id= или выбранной) либо преподавателя (?name=).

    Отдельно от /api/schedule: у экзаменов свои файлы и своя версия, и правка
    одного не должна сбрасывать кэш другого. Вместе с экзаменами уходят
    границы сессии — по ним приложение решает, что показывать первым.
    """
    user_id = _user_id(request)
    name = _query_teacher(request) if "name" in request.query else ""
    asked = None if name else _query_group(request)

    async with SessionLocal() as session:
        group = None
        if not name:
            group_id = await _group_for(session, asked, user_id)
            group = await svc.get_group(session, group_id) if group_id else None
        owner = f"teacher:{name}" if name else f"group:{group.id}:{group.name}" if group else ""
        today = date.today()
        etag = exams_etag(owner, await exams_svc.exams_stamp(session), today)
        if etag_matches(request.headers.get("If-None-Match"), etag):
            return web.Response(status=304, headers={"ETag": etag})

        window = await exams_svc.current_window(session, today)
        exams, exam_group = [], ""
        if window is not None and name:
            _throttle(DIRECTORY_LIMITER, user_id)  # выборка по всем группам
            exams = await exams_svc.exams_of_teacher(session, name, window.key)
        elif window is not None and group is not None:
            found, exams = await exams_svc.exams_of_group(session, group, window.key)
            if found and exams_svc.group_key(found) != exams_svc.group_key(group.name):
                exam_group = found
        payload = exams_json(
            window, exams, exam_group=exam_group, with_groups=bool(name), version=etag
        )
    return web.json_response(payload, headers={"ETag": etag}, dumps=_dumps_utf8)


async def handle_teacher(request: web.Request) -> web.Response:
    """Расписание преподавателя по всем группам; при неизменившемся каталоге — 304.

    Устроено как /api/schedule: версия считается по лёгкой строке на каждый
    файл каталога, и если она совпала с присланной, пары не читаются вовсе.
    """
    user_id = _user_id(request)  # проверка подписи Telegram; расписание общее для всех
    name = _query_teacher(request)

    async with SessionLocal() as session:
        today = date.today()
        etag = teacher_etag(name, await teacher_svc.catalog_stamp(session), today)
        if etag_matches(request.headers.get("If-None-Match"), etag):
            return web.Response(status=304, headers={"ETag": etag})
        _throttle(DIRECTORY_LIMITER, user_id)  # дальше — выборка по всем группам
        rows = await teacher_svc.lessons_of_teacher(session, name)
        if not rows:
            raise web.HTTPNotFound(text="Такого преподавателя в расписаниях нет")
        semesters = await svc.semesters_of_groups(session, {group for _, group in rows})
        payload = teacher_json(name, rows, today, version=etag, semesters=semesters)
    return web.json_response(payload, headers={"ETag": etag}, dumps=_dumps_utf8)


async def handle_select_group(request: web.Request) -> web.Response:
    user_id = _user_id(request)
    body = await _json_body(request)
    group_id = _int_value(body.get("group_id"), "номер группы")
    if user_id is None:
        return web.json_response({"ok": True, "saved": False})
    async with SessionLocal() as session:
        if await svc.get_group(session, group_id) is None:
            raise web.HTTPNotFound(text="Такой группы нет")
        try:
            await svc.set_user_group(session, user_id, group_id)
        except IntegrityError as exc:  # группу удалили между проверкой и записью
            raise web.HTTPNotFound(text="Такой группы нет") from exc
    return web.json_response({"ok": True, "saved": True})


async def _group_for(session, asked: int | None, user_id: int | None) -> int | None:
    """Группа запроса: названная в адресе (`asked`), иначе выбранная человеком."""
    if asked:
        return asked
    user = await svc.get_user(session, user_id) if user_id is not None else None
    return user.group_id if user else None


async def handle_notes(request: web.Request) -> web.Response:
    """Заметки человека по его группе.

    Отдельно от расписания нарочно: расписание меняется раз в несколько дней
    и живёт в кэше по ETag, а заметки человек правит прямо сейчас. Смешать их
    в один ответ значило бы сбрасывать кэш расписания на каждую правку.
    """
    user_id = _user_id(request)
    asked = _query_group(request)
    if user_id is None:
        return web.json_response({"notes": []})
    async with SessionLocal() as session:
        group_id = await _group_for(session, asked, user_id)
        if not group_id:
            return web.json_response({"notes": []})
        notes = await notes_svc.list_notes(session, user_id, group_id)
    return web.json_response({"notes": notes})


async def handle_set_note(request: web.Request) -> web.Response:
    """Запись заметки к паре на дату; пустой текст её удаляет."""
    user_id = _user_id(request)
    body = await _json_body(request)
    lesson_id, on_date = _lesson_and_date(body)
    text = body.get("text")
    if not isinstance(text, str):  # str(None) сохранил бы заметку «None»
        raise _bad_request("Текст заметки должен быть строкой")

    if user_id is None:  # отладка без подписи Telegram — сохранять некому
        return web.json_response({"ok": True, "saved": False})

    async with SessionLocal() as session:
        saved = await notes_svc.set_text(session, user_id, lesson_id, on_date, text)
    if not saved:
        raise web.HTTPNotFound(text="Такой пары в этот день в расписании нет")
    return web.json_response({"ok": True, "saved": True})


def _reminder_time(raw) -> datetime | None:
    """Время напоминания из запроса: пусто — снять, иначе момент с поясом.

    Крайние даты ломают перевод в местный пояс (OverflowError, на Windows
    OSError), а напоминание в прошлом или за горизонтом — ошибка ввода:
    первое сработало бы немедленно, второе не сработало бы никогда.
    """
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise _bad_request("Неверное время напоминания")
    try:
        at = datetime.fromisoformat(raw).astimezone()
        now = datetime.now().astimezone()
    except (ValueError, OverflowError, OSError) as exc:
        raise _bad_request("Неверное время напоминания") from exc
    if at < now - REMINDER_PAST_GRACE:
        raise _bad_request("Напоминание не может быть в прошлом")
    if at > now + REMINDER_HORIZON:
        raise _bad_request("Напоминание можно поставить не дальше чем на год вперёд")
    return at


async def handle_set_reminder(request: web.Request) -> web.Response:
    """Напоминание о заметке: «2026-09-27T09:00» ставит, пустое снимает.

    Время приходит местное, без часового пояса, — таким его и выбирали в
    приложении. Пояс приписываем свой: бот живёт в Europe/Moscow, в нём же
    идут и занятия.
    """
    user_id = _user_id(request)
    body = await _json_body(request)
    lesson_id, on_date = _lesson_and_date(body)
    at = _reminder_time(body.get("at"))

    if user_id is None:
        return web.json_response({"ok": True, "saved": False})

    async with SessionLocal() as session:
        saved = await notes_svc.set_reminder(session, user_id, lesson_id, on_date, at)
    if not saved:
        raise web.HTTPNotFound(text="Такой пары в этот день в расписании нет")
    return web.json_response({"ok": True, "saved": True})


async def handle_notify(request: web.Request) -> web.Response:
    """Переключатель «писать ли об изменениях расписания».

    В гостевом режиме (отладка без подписи Telegram) сохранять некому —
    отвечаем честно, что не сохранили.
    """
    user_id = _user_id(request)
    body = await _json_body(request)
    on = body.get("on")
    if not isinstance(on, bool):  # bool("false") == True: строки не принимаем
        raise _bad_request("Нужно true или false")
    if user_id is None:
        return web.json_response({"ok": True, "saved": False, "on": on})
    async with SessionLocal() as session:
        await svc.set_user_notify(session, user_id, on)
    return web.json_response({"ok": True, "saved": True, "on": on})


async def handle_prefs(request: web.Request) -> web.Response:
    """Личные настройки приложения: «Реальные пары», открытый преподаватель.

    Раньше они жили только в localStorage, а он привязан к адресу страницы:
    туннель после каждого перезапуска выдаёт новый поддомен, и настройки
    обнулялись. Теперь их хранит бот, а приложение держит лишь копию для
    первого кадра. `prefs: null` — человек ещё ничего не сохранял, и
    приложение в ответ отдаёт боту свои.
    """
    user_id = _user_id(request)
    if user_id is None:
        return web.json_response({"prefs": None})
    async with SessionLocal() as session:
        user = await svc.get_user(session, user_id)
        prefs = user.prefs if user is not None else None
    return web.json_response({"prefs": prefs}, dumps=_dumps_utf8)


async def handle_set_prefs(request: web.Request) -> web.Response:
    """Запись личных настроек. Ключи, которых нет в запросе, не трогаются."""
    user_id = _user_id(request)
    prefs = clean_prefs(await _json_body(request))
    if user_id is None:  # отладка без подписи Telegram — сохранять некому
        return web.json_response({"ok": True, "saved": False, "prefs": prefs})
    async with SessionLocal() as session:
        prefs = await svc.set_user_prefs(session, user_id, prefs)
    return web.json_response(
        {"ok": True, "saved": True, "prefs": prefs}, dumps=_dumps_utf8
    )


async def handle_health(_: web.Request) -> web.Response:
    return web.json_response({"ok": True})


def asset_version() -> str:
    """Версия статики — от самих файлов приложения.

    Встроенный браузер Telegram (особенно на iPhone) берёт app.js и app.css из
    кэша, не спрашивая сервер, даже при Cache-Control: no-cache. Единственное,
    что он перечитывает, — сама страница. Поэтому адреса статики несут версию:
    изменился файл — изменился адрес, и старая копия в кэше просто не нужна.
    """
    digest = hashlib.sha1()
    for name in VERSIONED_ASSETS:
        try:
            stat = (STATIC_DIR / name).stat()
        except FileNotFoundError:
            continue
        digest.update(f"{name}:{stat.st_mtime_ns}:{stat.st_size};".encode())
    return digest.hexdigest()[:10]


async def handle_index(_: web.Request) -> web.Response:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    return web.Response(
        text=html.replace("{{v}}", asset_version()),
        content_type="text/html",
        charset="utf-8",
    )


# Личные ответы: заметки, настройки, выбор группы. Их нельзя оставлять ни в
# общем кэше прокси, ни в диске браузера: no-store, а не просто no-cache.
PERSONAL_PATHS = frozenset(
    {
        "/api/notes",
        "/api/note",
        "/api/reminder",
        "/api/prefs",
        "/api/settings",
        "/api/group",
        "/api/notify",
    }
)
# Ответы, зависящие от выбранной человеком группы: кэшировать можно только
# у него самого и с обязательной перепроверкой по ETag.
PRIVATE_REVALIDATE_PATHS = frozenset({"/api/schedule", "/api/teachers", "/api/exams"})

# Страница грузит только свои файлы (скрипты, стили, мост Telegram — локальная
# копия) и шрифты Google. 'unsafe-inline' в script-src нужен из-за onload в
# <link> со шрифтами, а в style-src — из-за стилей, которые приложение
# ставит атрибутами. frame-ancestors нарочно нет: Telegram Web показывает
# приложение во фрейме со своих доменов, и неверный список сломал бы его.
CONTENT_SECURITY_POLICY = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self' 'unsafe-inline'",
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
        "font-src 'self' https://fonts.gstatic.com data:",
        "img-src 'self' data:",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'none'",
    ]
)


def _add_vary(response: web.StreamResponse, name: str) -> None:
    present = {v.strip().lower() for v in response.headers.get("Vary", "").split(",")}
    if name.lower() not in present:
        response.headers["Vary"] = ", ".join(
            part for part in (response.headers.get("Vary", ""), name) if part
        )


def _decorate(request: web.Request, response: web.StreamResponse) -> None:
    """Заголовки кэша и безопасности — и ответу, и исключению (401, 404...)."""
    versioned_static = request.path.startswith("/static/") and "v" in request.query
    if versioned_static:
        response.headers["Cache-Control"] = f"public, max-age={IMMUTABLE_MAX_AGE}, immutable"
    elif request.path in PERSONAL_PATHS:
        response.headers["Cache-Control"] = "private, no-store"
    elif request.path in PRIVATE_REVALIDATE_PATHS:
        response.headers.setdefault("Cache-Control", "private, no-cache")
    else:
        response.headers.setdefault("Cache-Control", "no-cache")
    if request.path.startswith("/static/"):
        _add_vary(response, "Accept-Encoding")  # рядом лежит сжатая копия .gz
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if getattr(response, "content_type", "") == "text/html":
        response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)


@web.middleware
async def delivery_middleware(request: web.Request, handler):
    """Кэш, сжатие и заголовки безопасности.

    * Страница и API — no-cache: перепроверяются каждый раз, а 304 дешёвый.
      Личные ответы (заметки, настройки) — private, no-store.
    * Статика с версией в адресе — immutable на год: повторное открытие не
      качает ни мост Telegram, ни скрипты приложения. Для узкого канала это
      главное: 116 КБ моста через такой прокси приходят кусками и не всегда.
    * JSON и страница сжимаются на лету (Vary: Accept-Encoding). Статика
      сжата заранее: рядом с файлом лежит его .gz, и aiohttp отдаёт его сам,
      если клиент понимает gzip.
    * nosniff, Referrer-Policy и CSP страницы — ответам об ошибках тоже:
      aiohttp отдаёт их исключением, мимо обычного возврата из обработчика.
    """
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        _decorate(request, exc)
        raise
    _decorate(request, response)
    if isinstance(response, web.Response) and response.content_type in (
        "application/json",
        "text/html",
    ):
        response.enable_compression()
        _add_vary(response, "Accept-Encoding")
    return response


def create_app() -> web.Application:
    app = web.Application(
        middlewares=[delivery_middleware], client_max_size=MAX_BODY_BYTES
    )
    app.add_routes(
        [
            web.get("/", handle_index),
            web.get("/api/health", handle_health),
            web.get("/api/schedule", handle_schedule),
            web.get("/api/exams", handle_exams),
            web.get("/api/teachers", handle_teachers),
            web.get("/api/teacher", handle_teacher),
            web.get("/api/settings", handle_settings),
            web.post("/api/source", handle_pick_source),
            web.post("/api/group", handle_select_group),
            web.post("/api/notify", handle_notify),
            web.get("/api/prefs", handle_prefs),
            web.post("/api/prefs", handle_set_prefs),
            web.get("/api/notes", handle_notes),
            web.post("/api/note", handle_set_note),
            web.post("/api/reminder", handle_set_reminder),
            web.static("/static", STATIC_DIR),
        ]
    )
    return app


async def start_webapp() -> web.AppRunner:
    runner = web.AppRunner(create_app())
    await runner.setup()
    site = web.TCPSite(runner, settings.webapp_host, settings.webapp_port)
    await site.start()
    log.info(
        "Mini App слушает http://%s:%s (публичный адрес: %s), версия статики %s",
        settings.webapp_host,
        settings.webapp_port,
        public_url.current() or "не задан — кнопка в боте не появится",
        asset_version(),
    )
    return runner
