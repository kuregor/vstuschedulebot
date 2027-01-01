"""JSON API для Mini App.

Структура ответа повторяет модель данных макета: недели -> дни -> пары,
сгруппированные по времени начала (в макете параллельные пары в одно время
показываются одним блоком с меткой «2 ПАРЫ»).
"""
from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from datetime import date, datetime, timedelta

from ..config import settings
from ..db.models import Exam, Group, Lesson, ProgramLevel, ScheduleSource
from ..parsing.semester import Semester
from ..services.exam_service import SessionWindow, merge_streams
from ..services.notes_service import fold_subject
from ..services.teacher_service import SUBJECTS_IN_DIRECTORY, TeacherSummary
from ..utils.formatting import (
    DOW_FULL,
    DOW_SHORT,
    MONTHS_NOM,
    plural_pairs,
    week_of,
)

MONTH_SHORT = [
    "янв", "фев", "мар", "апр", "мая", "июн",
    "июл", "авг", "сен", "окт", "ноя", "дек",
]


def semester_bounds() -> tuple[date, date]:
    return (
        date.fromisoformat(settings.semester_start),
        date.fromisoformat(settings.semester_end),
    )


# Версия формата ответа /api/schedule. Её поднимают руками, когда меняется
# структура JSON: файл на сайте при этом прежний, ETag совпал бы, и у людей
# в кэше остался бы ответ, который новое приложение уже не понимает.
SCHEDULE_FORMAT_VERSION = 3


def schedule_etag(group: Group, stamp: str, today: date) -> str:
    """Версия ответа /api/schedule — считается без чтения пар.

    В неё входит всё, от чего ответ зависит: сама группа, версия её файла на
    сайте (`stamp`), границы семестра и сегодняшняя дата. Дата обязательна:
    в ответе есть is_today, current_week и подпись «· сейчас», поэтому даже с
    неизменившимся файлом вчерашний ответ уже не годится.

    Значение уезжает клиенту и в заголовке ETag, и полем `version` в теле:
    из тела его достать проще, а в заголовке он нужен для условного запроса.
    """
    start, end = semester_bounds()
    raw = "|".join(
        [
            str(SCHEDULE_FORMAT_VERSION),
            str(group.id),
            stamp,
            today.isoformat(),
            start.isoformat(),
            end.isoformat(),
        ]
    )
    return '"' + hashlib.sha1(raw.encode()).hexdigest()[:16] + '"'


_ETAG = re.compile(r'(?:W/)?"[^"]*"')


def etag_matches(header: str | None, etag: str) -> bool:
    """Подходит ли наша версия под заголовок If-None-Match.

    В заголовке может быть список через запятую (`"a", "b"`), слабые метки
    `W/"a"` (прокси и браузеры приписывают их при пересжатии) и `*`. Для
    условного GET сравнение слабое: префикс W/ в счёт не идёт.
    """
    if not header:
        return False
    if header.strip() == "*":
        return True
    ours = etag.removeprefix("W/")
    return any(tag.removeprefix("W/") == ours for tag in _ETAG.findall(header))


LEVEL_TITLES = [
    (ProgramLevel.bachelor, "Бакалавриат"),
    (ProgramLevel.master, "Магистратура"),
]


def _updated_label(moment: datetime | None) -> str:
    if moment is None:
        return ""
    local = moment.astimezone() if moment.tzinfo else moment
    return f"{local.day:02d}.{local.month:02d} в {local.hour:02d}:{local.minute:02d}"


# Дольше причину ошибки на экране настроек не показать, а отдавать лишнее незачем.
SOURCE_MESSAGE_MAX = 300


def source_json(source: ScheduleSource) -> dict:
    """Строка каталога для экрана настроек — только то, что он показывает.

    Текст предупреждений разбора отдаётся лишь при ошибке: у 45 файлов он
    весил больше ста килобайт на каждое открытие настроек, а на экране из
    него видна только причина, по которой файл не загрузился. Причина тоже
    режется по длине: сюда может попасть текст чужой ошибки целиком.
    """
    message = (source.message or "") if source.status == "error" else ""
    if len(message) > SOURCE_MESSAGE_MAX:
        message = message[: SOURCE_MESSAGE_MAX - 1].rstrip() + "…"
    return {
        "url": source.url,
        "level": source.program_level.value,
        "faculty": source.faculty,
        "course": source.course,
        "title": source.title,
        "enabled": source.enabled,
        "status": source.status,
        "message": message,
        "groups": source.groups_count,
        "lessons": source.lessons_count,
        "updated": _updated_label(source.fetched_at),
    }


def source_of_group(
    sources: list[ScheduleSource], group: Group | None
) -> ScheduleSource | None:
    """Файл, к которому относится группа, — по уже прочитанному списку источников.

    Обычно это `group.source_id`. Но перезалив файла отвязывает группы, которых
    в нём больше нет (`source_id = NULL`), а выбор у людей остаётся. Тогда ищем
    файл по тем же трём значениям, что `save_schedule` кладёт в группу из
    источника: уровень, факультет, курс. Если таких файлов несколько, гадать не
    станем и вернём None: неверный список групп хуже пустого.

    Связь `group.source` не трогаем: у асинхронной сессии дозагрузка вне
    `await` запрещена, поэтому ищем только в списке.
    """
    if group is None:
        return None
    if group.source_id:
        for source in sources:
            if source.id == group.source_id:
                return source
    matches = [
        s
        for s in sources
        if s.program_level is group.program_level
        and (s.faculty or "") == (group.faculty or "")
        and s.course == group.course
    ]
    return matches[0] if len(matches) == 1 else None


def settings_json(
    sources: list[ScheduleSource],
    groups: list[Group],
    selected_group: Group | None,
    notify: bool = True,
    selected_source: ScheduleSource | None = None,
) -> dict:
    """Данные экрана настроек: уровень -> факультет -> курс (файл) -> группа.

    Факультеты собираются из самих файлов, а не из списка разделов сайта: у
    магистратуры все расписания лежат на одной странице, и факультет там
    известен только по названию файла («1 курс ФЭВТ»).
    """
    levels = []
    for level, title in LEVEL_TITLES:
        by_faculty: dict[str, dict] = {}
        for source in sources:
            if source.program_level is not level:
                continue
            key = source.faculty or source.dep
            faculty = by_faculty.get(key)
            if faculty is None:
                faculty = by_faculty[key] = {
                    "key": key,
                    "short": source.faculty or source.dep_title,
                    "title": source.dep_title,
                    "files": [],
                }
            faculty["files"].append(source_json(source))
        levels.append(
            {
                "key": level.value,
                "title": title,
                "faculties": sorted(by_faculty.values(), key=lambda f: f["short"]),
            }
        )

    # Источник приходит готовым (см. source_of_group). Не передали — ищем сами
    # в уже прочитанном списке, а не через связь группы: у асинхронной сессии
    # дозагрузка связи вне await запрещена.
    if selected_source is None:
        selected_source = source_of_group(sources, selected_group)
    return {
        "levels": levels,
        "groups": [{"id": g.id, "name": g.name} for g in groups],
        "notify": notify,
        "selected": {
            "level": selected_source.program_level.value if selected_source else "",
            "faculty": (selected_source.faculty or selected_source.dep)
            if selected_source
            else "",
            "url": selected_source.url if selected_source else "",
            "group_id": selected_group.id if selected_group else None,
            "group_name": selected_group.name if selected_group else "",
        },
    }


# Длиннее имя преподавателя быть не может: столько вмещает lessons.teacher.
TEACHER_NAME_MAX = 128
# И адрес файла: столько вмещает schedule_sources.url.
SOURCE_URL_MAX = 500


# Уровни, у каждого из которых приложение помнит свою группу.
PICK_KEYS = ("pick_bachelor", "pick_master")
GROUP_NAME_MAX = 32  # столько вмещают groups.name и schedule_sources.faculty


def _clean_pick(raw) -> dict | None:
    """Группа, выбранная на уровне образования: {faculty, url, id, name}."""
    if not isinstance(raw, dict):
        return None
    group_id = raw.get("id")
    if isinstance(group_id, bool) or not isinstance(group_id, int) or not 0 < group_id < 2**31:
        return None
    limits = {"faculty": GROUP_NAME_MAX, "url": SOURCE_URL_MAX, "name": GROUP_NAME_MAX}
    for key, limit in limits.items():
        if not isinstance(raw.get(key), str) or len(raw[key]) > limit:
            return None
    if not raw["url"] or not raw["name"]:
        return None
    return {"id": group_id, **{key: raw[key] for key in limits}}


def clean_prefs(raw) -> dict:
    """Личные настройки приложения из запроса — только известные ключи.

    Бот хранит их одним JSON и сам в них не заглядывает, поэтому всё, что
    пришло, проверяется здесь: чужой ключ или не тот тип просто отбрасываются,
    а не ложатся в базу как есть.

    * `teacher` — чьё расписание открыто вместо группы, пусто — своя группа.
      Имя приходит из справочника уже сведённым, и переписывать его нельзя:
      приложение узнаёт открытого преподавателя в списке по точному
      совпадению.
    * `pick_bachelor`, `pick_master` — группа, выбранная на этом уровне
      последней, с её факультетом и курсом. Это только память экрана настроек;
      чьё расписание открыто, по-прежнему решает `users.group_id`. Ключи
      раздельные, чтобы выбор с двух устройств сливался, а не затирался.

    Прежние версии приложения присылали ещё `real` — показ одних лишь реальных
    пар. Теперь список всегда такой, и ключ отбрасывается как незнакомый.
    """
    if not isinstance(raw, dict):
        return {}
    prefs: dict = {}
    if isinstance(raw.get("teacher"), str):
        prefs["teacher"] = raw["teacher"].strip()[:TEACHER_NAME_MAX]
    for key in PICK_KEYS:
        pick = _clean_pick(raw.get(key))
        if pick is not None:
            prefs[key] = pick
    return prefs


def group_json(group: Group) -> dict:
    return {
        "id": group.id,
        "name": group.name,
        "level": group.program_level.value,
        "level_title": group.level_title,
        "faculty": group.faculty or "",
        "course": group.course,
    }


def _lesson_json(lesson: Lesson) -> dict:
    days = sorted(d.on_date for d in lesson.dates)
    return {
        "id": lesson.id,
        "week": lesson.week,
        "weekday": lesson.weekday,
        "slot": lesson.slot_label,
        "start": lesson.start_time,
        "end": lesson.end_time,
        "type": lesson.lesson_type.value,
        "title": lesson.subject,
        "room": lesson.room,
        "teacher": lesson.teacher,
        "note": lesson.raw_note,
        "dates": [d.isoformat() for d in days],
    }


def _day_dates_label(
    week: int, weekday: int, start: date, end: date, today: date
) -> str:
    """«04 · 18 ноя» — даты этого дня недели в текущем месяце.

    Месяц берётся по сегодняшней дате, прижатой к границам семестра: до
    начала занятий — первый месяц, после конца — последний. Если в этом
    месяце такого дня нет (семестр кончается в его первых числах), берётся
    ближайший следующий месяц с датами, а за ним — последний.
    """
    first_monday = start - timedelta(days=start.weekday())
    anchor = first_monday + timedelta(days=7 if week == 2 else 0)
    by_month: dict[tuple[int, int], list[date]] = defaultdict(list)
    day = anchor + timedelta(days=weekday - 1)
    while day <= end:
        if day >= start:
            by_month[(day.year, day.month)].append(day)
        day += timedelta(days=14)
    if not by_month:
        return ""
    target = min(max(today, start), end)
    key = (target.year, target.month)
    if key not in by_month:
        later = [k for k in by_month if k > key]
        key = min(later) if later else max(by_month)
    days = by_month[key]
    return " · ".join(f"{d.day:02d}" for d in days) + f" {MONTH_SHORT[key[1] - 1]}"


def week_occurrence(
    week: int, start: date, end: date, today: date
) -> tuple[date, date]:
    """Ближайшее повторение недели -> (понедельник, суббота).

    Неделя 1 и неделя 2 чередуются весь семестр, поэтому «01–05 сен» — это
    лишь первая из восьми одинаковых недель, и к октябрю такая подпись
    ничего не значит. Берём ту неделю, которая идёт сейчас, а если она уже
    прошла — следующую такую же. После конца занятий остаётся последняя.
    """
    anchor = start - timedelta(days=start.weekday()) + timedelta(
        days=7 if week == 2 else 0
    )
    spans: list[tuple[date, date]] = []
    step = 0
    while True:
        monday = anchor + timedelta(days=step * 14)
        if monday > end:
            break
        saturday = monday + timedelta(days=5)
        if saturday >= start:
            spans.append((max(monday, start), min(saturday, end)))
        step += 1
    if not spans:
        return start, end
    for span in spans:
        if today <= span[1]:
            return span
    return spans[-1]


def _week_range_label(span: tuple[date, date], today: date) -> str:
    left, right = span
    if left.month == right.month:
        label = f"{left.day:02d}–{right.day:02d} {MONTH_SHORT[left.month - 1]}"
    else:
        label = (
            f"{left.day:02d} {MONTH_SHORT[left.month - 1]} – "
            f"{right.day:02d} {MONTH_SHORT[right.month - 1]}"
        )
    if left <= today <= right:
        label += " · сейчас"
    return label


def _in_grid_order(lessons: list[Lesson]) -> list[Lesson]:
    """Порядок пар в списке: неделя, день, номер пары, время начала."""
    return sorted(lessons, key=lambda x: (x.week, x.weekday, x.slot_from, x.start_time))


def schedule_json(
    group: Group,
    lessons: list[Lesson],
    today: date | None = None,
    version: str = "",
    semester: Semester | None = None,
) -> dict:
    items = [_lesson_json(lesson) for lesson in _in_grid_order(lessons)]
    return {
        # По этой метке приложение потом спрашивает «не изменилось ли»
        # и в ответ получает 304 без тела.
        "version": version,
        "group": group_json(group),
        **_layout(items, today or date.today(), semester),
    }


def _layout(items: list[dict], today: date, semester: Semester | None = None) -> dict:
    """Недели, дни, месяцы календаря и индекс дат — из готовых строк пар.

    Общая часть расписания группы и преподавателя: чья это сетка, ей не
    важно. Пары приходят уже упорядоченными (см. `_in_grid_order`), внутри
    дня этот порядок сохраняется. Семестр — тот, за который файл; не передали —
    из настроек.
    """
    start, end = (semester.start, semester.end) if semester else semester_bounds()

    by_week: dict[int, dict[int, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for item in items:
        by_week[item["week"]][item["weekday"]].append(item)

    weeks = []
    for week in (1, 2):
        days_map = by_week.get(week, {})
        total = sum(len(v) for v in days_map.values())
        span = week_occurrence(week, start, end, today)
        days = []
        for weekday in range(1, 7):
            is_today = today.isoweekday() == weekday and week_of(today, start) == week
            days.append(
                {
                    "dow": weekday,
                    "short": DOW_SHORT[weekday - 1],
                    "name": DOW_FULL[weekday - 1],
                    "dates": _day_dates_label(week, weekday, start, end, today),
                    "is_today": is_today,
                    "lessons": days_map.get(weekday, []),
                }
            )
        weeks.append(
            {
                "id": week,
                "label": f"НЕДЕЛЯ {week}",
                "range": _week_range_label(span, today),
                # те же границы, но машинными датами: по ним приложение
                # оставляет в списке только пары, которые в это повторение
                # недели действительно идут
                "from": span[0].isoformat(),
                "to": span[1].isoformat(),
                "count": plural_pairs(total),
                "days": days,
            }
        )

    # индекс «дата -> id пар» для вкладки «Календарь»
    index: dict[str, list[int]] = defaultdict(list)
    for item in items:
        for on in item["dates"]:
            index[on].append(item["id"])

    months = []
    cursor = date(start.year, start.month, 1)
    while cursor <= end:
        months.append(
            {
                "year": cursor.year,
                "month": cursor.month,
                "name": MONTHS_NOM[cursor.month - 1],
            }
        )
        cursor = date(
            cursor.year + (cursor.month == 12), (cursor.month % 12) + 1, 1
        )

    busy_total = len({d for d in index})
    study_total = 0
    day = start
    while day <= end:
        if day.isoweekday() != 7:
            study_total += 1
        day += timedelta(days=1)

    return {
        "semester": {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "today": today.isoformat(),
            "current_week": week_of(today, start),
            "title": "Осенний семестр" if start.month >= 7 else "Весенний семестр",
        },
        "weeks": weeks,
        "months": months,
        "index": index,
        "busy": {"days": busy_total, "study_days": study_total},
    }


# ── экзамены ───────────────────────────────────────────────────────────

# Версия формата ответа /api/exams — то же, что SCHEDULE_FORMAT_VERSION выше.
EXAMS_FORMAT_VERSION = 1


def exams_etag(owner: str, stamp: str, today: date) -> str:
    """Версия ответа /api/exams. `owner` — чьи экзамены: группа или преподаватель.

    Дата входит в метку потому, что кончившуюся сессию сервер перестаёт
    отдавать, хотя файлы на сайте прежние.
    """
    raw = "|".join([str(EXAMS_FORMAT_VERSION), "exams", owner, stamp, today.isoformat()])
    return '"' + hashlib.sha1(raw.encode()).hexdigest()[:16] + '"'


def exams_json(
    window: SessionWindow | None,
    exams: list[Exam],
    *,
    exam_group: str = "",
    with_groups: bool = False,
    version: str = "",
) -> dict:
    """Экзамены группы или преподавателя и границы сессии.

    `session` — None, пока экзамены не выложены и после последнего экзамена:
    приложение тогда не показывает и самого переключателя. `exam_group` — как группа записана в
    файле экзаменов, если иначе, чем в расписании пар.
    """
    rows = merge_streams(exams) if with_groups else [(exam, []) for exam in exams]
    items = []
    for exam, groups in rows:
        item = {
            "id": exam.id,
            "date": exam.on_date.isoformat() if exam.on_date else "",
            "date_text": "" if exam.on_date else exam.date_text,
            "start": exam.start_time,
            "title": exam.subject,
            "teacher": exam.teacher,
            "room": exam.room,
        }
        if with_groups:
            item["groups"] = sorted(groups, key=_natural)
        items.append(item)
    return {
        "version": version,
        "session": window.json() if window is not None else None,
        "exam_group": exam_group,
        "exams": items,
    }


# ── преподаватель ──────────────────────────────────────────────────────


def teacher_etag(name: str, stamp: str, today: date) -> str:
    """Версия расписания преподавателя — как `schedule_etag`, только от
    всего каталога сразу: его пары собраны из разных файлов."""
    start, end = semester_bounds()
    raw = "|".join(
        [
            str(SCHEDULE_FORMAT_VERSION),
            "teacher",
            name,
            stamp,
            today.isoformat(),
            start.isoformat(),
            end.isoformat(),
        ]
    )
    return '"' + hashlib.sha1(raw.encode()).hexdigest()[:16] + '"'


def teachers_etag(group_id: int | None, stamp: str) -> str:
    """Версия справочника преподавателей: каталог файлов плюс группа, от
    которой считается «ведут у группы». От даты он не зависит."""
    raw = "|".join([str(SCHEDULE_FORMAT_VERSION), "teachers", str(group_id or ""), stamp])
    return '"' + hashlib.sha1(raw.encode()).hexdigest()[:16] + '"'


def _natural(value: str) -> list:
    """«САПР-1.10» после «САПР-1.9»: числа в названии группы сравниваются как числа."""
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", value)]


def teacher_json(
    name: str,
    rows: list[tuple[Lesson, str]],
    today: date | None = None,
    version: str = "",
    semesters: dict[str, Semester] | None = None,
) -> dict:
    """Расписание преподавателя по всем группам — в той же раскладке, что у группы.

    Лекция на поток лежит в базе строкой у каждой группы потока. Для
    преподавателя это одна пара, поэтому строки с одним местом в сетке,
    предметом, типом, аудиторией и одинаковыми датами сливаются в одну, а
    группы перечисляются в `groups`. Даты в ключе нарочно: лабы двух групп в
    одном слоте через неделю — это две разные пары, и пусть они стоят блоком
    «2 ПАРЫ», как у группы.

    `id` сводной пары — меньший из id её строк, `ids` — все: по ним
    приложение узнаёт пару своей группы и вешает на неё заметки.

    `semesters` — семестр файла каждой группы. Пока учебный отдел меняет файлы,
    у одних групп уже новый семестр, у других прошлый; показываем пары только
    самого нового — прошлые к этому времени кончились.
    """
    semester = None
    if semesters:
        newest = max(s.key for s in semesters.values())
        current = [s for s in semesters.values() if s.key == newest]
        semester = Semester(min(s.start for s in current), max(s.end for s in current))
        rows = [
            row for row in rows if row[1] not in semesters or semesters[row[1]].key == newest
        ]
    merged: dict[tuple, list[tuple[Lesson, str]]] = {}
    for lesson, group_name in rows:
        days = tuple(sorted(d.on_date for d in lesson.dates))
        key = (
            lesson.week,
            lesson.weekday,
            lesson.slot_from,
            lesson.slot_to,
            lesson.start_time,
            lesson.end_time,
            fold_subject(lesson.subject),
            lesson.lesson_type.value,
            fold_subject(lesson.room),
            days,
        )
        merged.setdefault(key, []).append((lesson, group_name))

    items = []
    for entries in merged.values():
        entries.sort(key=lambda entry: _natural(entry[1]))
        lessons = [lesson for lesson, _ in entries]
        item = _lesson_json(lessons[0])
        item["id"] = min(lesson.id for lesson in lessons)
        item["ids"] = sorted(lesson.id for lesson in lessons)
        item["groups"] = list(dict.fromkeys(group_name for _, group_name in entries))
        item["teacher"] = name
        item["note"] = next((lesson.raw_note for lesson in lessons if lesson.raw_note), "")
        items.append((lessons[0], item))

    items.sort(key=lambda pair: (pair[0].week, pair[0].weekday, pair[0].slot_from, pair[0].start_time))
    body = [item for _, item in items]
    groups = {group for item in body for group in item["groups"]}
    return {
        "version": version,
        "teacher": {"name": name, "lessons": len(body), "groups": len(groups)},
        **_layout(body, today or date.today(), semester),
    }


def teachers_json(
    everyone: dict[str, TeacherSummary],
    at_group: dict[str, TeacherSummary],
    group: Group | None,
    version: str = "",
) -> dict:
    """Справочник для шторки выбора преподавателя.

    `teachers` — все, кто есть в расписаниях, для поиска по фамилии; предметов
    у каждого не больше двух, иначе ответ раздувается в разы. `mine` — те, кто
    ведёт у выбранной группы: с этого списка шторка открывается, и число пар
    с предметами здесь про эту группу.
    """
    return {
        # как у расписания: по этой метке приложение потом спрашивает
        # «не изменилось ли» и держит ответ в своём кэше
        "version": version,
        "group": group.name if group is not None else "",
        "teachers": [
            summary.json(SUBJECTS_IN_DIRECTORY)
            for summary in sorted(everyone.values(), key=lambda s: s.name)
        ],
        "mine": [summary.json() for summary in sorted(at_group.values(), key=lambda s: s.name)],
    }
