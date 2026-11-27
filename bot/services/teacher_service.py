"""Преподаватели: справочник по всем файлам расписания и выборка их пар.

В файлах учебного отдела преподаватель записан как попало: «доц. Королева
И.Ю.», «Королева  И. Ю.», «доц.Королева И.Ю» и просто «Королева». Для
приложения это один человек, поэтому имя сначала приводится к виду «Королева
И.Ю.»: без должности, с одним пробелом и слитными инициалами.

Запись одной фамилией без инициалов приклеивается к полному имени, если
такая фамилия с инициалами в расписаниях ровно одна. Две Кузнецовых с разными
инициалами — и «Кузнецова» остаётся отдельной строкой: угадывать, о какой из
них речь, хуже, чем показать как есть.

Своей таблицы у преподавателей нет: справочник собирается из `lessons` на
лету. Строк там несколько тысяч, и запрос с разбором занимает миллисекунды,
а хранить отдельно значило бы следить, чтобы копия не разошлась с парами при
каждом перезаливе файла.
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Iterable, NamedTuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..db.models import Group, Lesson, LessonDate, ScheduleSource
from .notes_service import fold_subject

# Должность, степень или звание перед фамилией: «доц.», «проф.», «ст.пр.»,
# «ст. преп.», «асс.», «преп.», «зав.каф.», «к.т.н.», «д.ф.-м.н.» — с точкой и
# без, с пробелом и слитно, через запятую. Слово срезается целиком: после него
# обязательны точка, пробел, запятая или конец строки, иначе «Доценко»
# превратилось бы в «енко», а «Ассонов» — в «онов». Одинокое «Ст.» — это
# «старший»; без точки оно не срезается.
TITLE = re.compile(
    r"^(?:"
    r"доц(?:ент)?|проф(?:ессор)?|ст\.?\s*преп(?:одаватель)?|ст\.?\s*пр"
    r"|асс(?:истент)?|преп(?:одаватель)?|зав\.?\s*каф|зав(?=\.)|ст(?=\.)"
    # учёная степень: к.т.н., д.т.н., к.пед.н., д.ф.-м.н.
    r"|[кд]\.\s*(?:[а-я]{1,5}\.-?\s*){1,3}н(?![а-яё])"
    r")(?:\.[\s,]*|[\s,]+|$)",
    re.IGNORECASE,
)
# «Е. И.» -> «Е.И.»: пробел между инициалами встречается через раз.
INITIALS_GAP = re.compile(r"(?<=[А-ЯЁ]\.)\s+(?=[А-ЯЁ]\.?$|[А-ЯЁ]\.[А-ЯЁ])")
# «А.В» -> «А.В.»: последняя точка тоже теряется.
INITIALS_TAIL = re.compile(r"(\s[А-ЯЁ]\.[А-ЯЁ])$")
# «Королева И» -> «Королева И.»: единственный инициал остаётся без точки.
INITIAL_SINGLE = re.compile(r"(?<=[а-яё])(\s[А-ЯЁ])$")
# «ГабельченкоН.И.» -> «Габельченко Н.И.»: бывает и без пробела после фамилии.
SURNAME_GLUED = re.compile(r"(?<=[а-яё])(?=[А-ЯЁ]\.)")

# Сколько предметов показывать под именем в общем справочнике. Весь список
# уходит в приложение одним ответом, и полный перечень предметов у шести
# сотен человек раздул бы его в разы, а на экране видны первые два.
SUBJECTS_IN_DIRECTORY = 2


def clean_name(raw: str) -> str:
    """«доц.  Королева И. Ю» -> «Королева И.Ю.»; пустая строка — нет имени."""
    name = re.sub(r"\s+", " ", raw or "").strip()
    while True:
        stripped = TITLE.sub("", name, count=1).strip()
        if stripped == name:
            break
        name = stripped
    name = SURNAME_GLUED.sub(" ", name)
    name = INITIALS_GAP.sub("", name)
    name = INITIALS_TAIL.sub(r"\1.", name)
    name = INITIAL_SINGLE.sub(r"\1.", name)
    return name


def fold_name(value: str) -> str:
    """Для сравнения имён: регистр и «ё» не в счёт."""
    return (value or "").casefold().replace("ё", "е")


def _surname(name: str) -> str:
    return fold_name(name.split(" ", 1)[0])


def _spelling_rank(name: str) -> tuple:
    """Какое из написаний одного имени оставить: с явной «ё», не из заглавных, по алфавиту."""
    return (-(name.count("ё") + name.count("Ё")), name.isupper(), name)


def build_names(raws: Iterable[str]) -> dict[str, str]:
    """{строка из файла: имя в приложении} для всех записей преподавателей.

    Сюда же сводятся записи одной фамилией — см. описание модуля. «Королёва»
    и «Королева» — один человек: из двух написаний остаётся то, где «ё»
    поставлена явно.
    """
    clean = {raw: clean_name(raw) for raw in set(raws)}
    clean = {raw: name for raw, name in clean.items() if name}

    spellings: dict[str, set[str]] = defaultdict(set)
    for name in clean.values():
        spellings[fold_name(name)].add(name)
    best = {key: min(variants, key=_spelling_rank) for key, variants in spellings.items()}
    clean = {raw: best[fold_name(name)] for raw, name in clean.items()}

    full_by_surname: dict[str, set[str]] = defaultdict(set)
    for name in clean.values():
        if " " in name:
            full_by_surname[_surname(name)].add(name)

    out: dict[str, str] = {}
    for raw, name in clean.items():
        if " " not in name:
            fulls = full_by_surname.get(fold_name(name), set())
            if len(fulls) == 1:
                name = next(iter(fulls))
        out[raw] = name
    return out


def raws_of(names: dict[str, str], name: str) -> list[str]:
    """Записи из файлов, которые в приложении называются `name` (регистр и «ё» не в счёт)."""
    target = fold_name(name)
    return [raw for raw, clean in names.items() if fold_name(clean) == target]


def pair_key(
    week: int,
    weekday: int,
    slot_from: int,
    slot_to: int | None,
    start_time: str | None,
    end_time: str | None,
    subject: str,
    lesson_type,
    room: str | None,
    dates: Iterable | None,
) -> tuple:
    """Ключ одной пары преподавателя; строки с равным ключом — одна пара.

    Тот же набор полей, что в ключе `teacher_json` (bot/webapp/api.py):
    справочник и расписание обязаны считать пары одинаково, иначе у человека
    в списке «3 пары», а на экране расписания их четыре. Лекция на поток —
    строка у каждой группы с одинаковыми полями, и она сливается в одну пару;
    лабы двух групп в одном слоте с разными датами остаются двумя.
    """
    return (
        week,
        weekday,
        slot_from,
        slot_to,
        start_time,
        end_time,
        fold_subject(subject),
        getattr(lesson_type, "value", lesson_type),
        fold_subject(room or ""),
        tuple(sorted(dates or ())),
    )


class DirectoryRow(NamedTuple):
    """Строка выборки для справочника; поля после слота можно не задавать."""

    teacher: str
    subject: str
    week: int
    weekday: int
    slot_from: int
    slot_to: int | None = None
    start_time: str | None = None
    end_time: str | None = None
    lesson_type: object = None
    room: str | None = None
    dates: tuple | None = None


@dataclass
class TeacherSummary:
    """Строка справочника: имя, сколько пар ведёт и какие предметы."""

    name: str
    places: set = field(default_factory=set)
    subjects: Counter = field(default_factory=Counter)
    titles: dict = field(default_factory=dict)

    def add(
        self,
        week: int,
        weekday: int,
        slot_from: int,
        subject: str,
        slot_to: int | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        lesson_type=None,
        room: str | None = None,
        dates: Iterable | None = None,
    ) -> None:
        key = fold_subject(subject)
        place = pair_key(
            week, weekday, slot_from, slot_to, start_time, end_time,
            subject, lesson_type, room, dates,
        )  # fmt: skip
        self.titles.setdefault(key, subject.strip())
        # Поток из нескольких групп на одной лекции — одна пара, а не пять.
        # Уже учтённую пару не считаем ни в `places`, ни в `subjects`:
        # иначе предмет потока обгонял бы предметы, у которых пар больше.
        if place in self.places:
            return
        self.places.add(place)
        self.subjects[key] += 1

    def json(self, subjects_limit: int | None = None) -> dict:
        # Равные счётчики упорядочиваются по названию: порядок строк из БД
        # без ORDER BY не гарантирован, а ответ кэшируется по ETag.
        ranked = sorted(self.subjects.items(), key=lambda pair: (-pair[1], pair[0]))
        ordered = [self.titles[key] for key, _ in ranked[:subjects_limit]]
        return {"name": self.name, "count": len(self.places), "subjects": ordered}


def summarize(rows: Iterable[tuple], names: dict[str, str]) -> dict[str, TeacherSummary]:
    """Строки справочника (см. `DirectoryRow`) -> справочник по именам.

    Короткая строка из пяти полей (преподаватель, предмет, неделя, день, слот)
    тоже годится: недостающие поля считаются одинаковыми у всех.
    """
    out: dict[str, TeacherSummary] = {}
    for row in rows:
        raw, subject, *place = DirectoryRow(*row)
        name = names.get(raw)
        if not name:
            continue
        summary = out.get(name)
        if summary is None:
            summary = out[name] = TeacherSummary(name)
        week, weekday, slot_from, *rest = place
        summary.add(week, weekday, slot_from, subject, *rest)
    return out


def directory_stmt(group_id: int | None = None):
    """Запрос справочника: пара с набором дат одной строкой.

    Даты нужны для ключа пары (см. `pair_key`). Собираем их `array_agg` по
    пересечению, а не JOIN-ом на каждую дату: строк пар несколько тысяч, а
    дат у них на порядок больше. ORDER BY по id — чтобы при равных пар
    написание названия предмета не зависело от порядка выдачи БД.
    """
    stmt = (
        select(
            Lesson.teacher,
            Lesson.subject,
            Lesson.week,
            Lesson.weekday,
            Lesson.slot_from,
            Lesson.slot_to,
            Lesson.start_time,
            Lesson.end_time,
            Lesson.lesson_type,
            Lesson.room,
            func.array_agg(LessonDate.on_date)
            .filter(LessonDate.on_date.is_not(None))
            .label("dates"),
        )
        .outerjoin(LessonDate, LessonDate.lesson_id == Lesson.id)
        .where(Lesson.teacher != "")
        .group_by(Lesson.id)
        .order_by(Lesson.id)
    )
    if group_id is not None:
        stmt = stmt.where(Lesson.group_id == group_id)
    return stmt


async def directory_rows(session: AsyncSession, group_id: int | None = None) -> list[tuple]:
    """Преподаватель, предмет и место пары — по всем группам или по одной."""
    return [tuple(row) for row in await session.execute(directory_stmt(group_id))]


async def all_names(session: AsyncSession) -> dict[str, str]:
    """Сопоставление «как записано в файле -> имя» по всей базе.

    Нужна вся база, а не одна группа: запись одной фамилией сводится к полному
    имени, только если однофамильцев с инициалами нигде больше нет.
    """
    rows = await session.execute(select(Lesson.teacher).where(Lesson.teacher != "").distinct())
    return build_names(row[0] for row in rows)


def teacher_lessons_stmt(raws: list[str]):
    """Пары преподавателя во всех группах. `id` последним ключом — порядок детерминирован."""
    return (
        select(Lesson, Group.name)
        .join(Group, Group.id == Lesson.group_id)
        .where(Lesson.teacher.in_(raws))
        .options(selectinload(Lesson.dates))
        .order_by(Lesson.week, Lesson.weekday, Lesson.slot_from, Lesson.start_time, Lesson.id)
    )


async def lessons_of_teacher(
    session: AsyncSession, name: str
) -> list[tuple[Lesson, str]]:
    """Пары преподавателя во всех группах: (пара, название группы)."""
    raws = raws_of(await all_names(session), name)
    if not raws:
        return []
    result = await session.execute(teacher_lessons_stmt(raws))
    return [(lesson, group_name) for lesson, group_name in result]


async def catalog_stamp(session: AsyncSession) -> str:
    """Версия всех загруженных файлов разом — основа ETag расписания преподавателя.

    Пары одного преподавателя разбросаны по разным файлам, и ответ устаревает,
    когда перевыложили любой из них. ETag и Last-Modified сайта меняются
    только при настоящей правке файла, `date_basis` — при смене правил дат.
    Для файлов, у которых сайт не присылает ни ETag, ни Last-Modified, в метку
    входит `fetched_at` (как у `schedule_service.source_stamp`): иначе метка
    такого файла была бы постоянной, и после перезалива люди получали бы 304
    со старыми данными. У остальных `fetched_at` не берём — он меняется на
    каждой проверке, даже при ответе 304, и сбрасывал бы кэш без причины.
    Запрос лёгкий: по строке на файл каталога, без пар.
    """
    rows = await session.execute(
        select(
            ScheduleSource.id,
            ScheduleSource.etag,
            ScheduleSource.last_modified,
            ScheduleSource.date_basis,
            ScheduleSource.lessons_count,
            ScheduleSource.fetched_at,
        )
        .where(ScheduleSource.status == "ok")
        .order_by(ScheduleSource.id)
    )
    parts = []
    for source_id, etag, last_modified, date_basis, lessons_count, fetched_at in rows:
        part = [source_id, etag, last_modified, date_basis, lessons_count]
        if not etag and not last_modified:
            part.append(fetched_at.isoformat() if fetched_at else "")
        parts.append("|".join(str(item) for item in part))
    raw = ";".join(parts)
    return hashlib.sha1(raw.encode()).hexdigest()[:16]
