"""Экзамены на настоящем PostgreSQL: замена файла, уборка, выборки.

Нужна отдельная база в TEST_DATABASE_URL — см. test_webapp_fixes_db.py.

Запуск:  python -m pytest tests -q
"""
from __future__ import annotations

from datetime import date

from sqlalchemy import func, select

from bot.db.models import Exam, ExamSource, Group, Lesson, ProgramLevel, ScheduleSource
from bot.parsing.vstu_exams import ParsedExam, ParsedExams
from bot.services import exam_service as svc
from bot.services import vstu_site
from bot.services.import_service import Download
from test_webapp_fixes_db import pytestmark, run  # noqa: F401 — пропуск без тестовой базы

BACHELOR = ProgramLevel.bachelor


def parsed(*rows, year=2027, season="winter") -> ParsedExams:
    out = ParsedExams(season=season, year=year)
    for group, subject, teacher, day in rows:
        out.exams.append(ParsedExam(group, subject, teacher, "1", day, str(day), "08:30"))
    return out


def site(*names, failed=()) -> vstu_site.Catalog:
    files = [
        vstu_site.SiteFile(dep, "", "", level, 1, name, name, f"https://x/{name}")
        for dep, level, name in names
    ]
    return vstu_site.Catalog(files=files, failed_deps=set(failed))


def serve(monkeypatch, maker, catalog, books):
    """Сайт из памяти: каталог и разобранные книги по адресу файла."""

    async def fetch():
        return catalog

    async def download(url, etag="", last_modified=""):
        book = books[url.rsplit("/", 1)[-1]]
        if isinstance(book, Exception):
            raise book
        if etag == book[0]:
            return Download(None, url, etag)
        return Download(url, url, book[0])

    monkeypatch.setattr(svc, "SessionLocal", maker)
    monkeypatch.setattr(vstu_site, "fetch_exam_catalog", fetch)
    monkeypatch.setattr(svc, "download_xls", download)
    monkeypatch.setattr(svc, "parse_exam_workbook", lambda path: books[path.rsplit("/", 1)[-1]][1])
    monkeypatch.setattr(svc.os, "unlink", lambda path: None)


async def subjects(maker) -> list[str]:
    async with maker() as session:
        return sorted(await session.scalars(select(Exam.subject)))


def test_new_file_replaces_exams_and_an_empty_one_does_not(monkeypatch):
    day = date(2027, 1, 14)
    catalog = site(("all", "bachelor", "a.xls"))

    async def body(maker):
        books = {"a.xls": ("v1", parsed(("А-101", "ХИМИЯ", "", day), ("А-101", "ЛОГИКА", "", day)))}
        serve(monkeypatch, maker, catalog, books)
        steps = [await svc.refresh_exams(), await subjects(maker)]
        books["a.xls"] = ("v2", parsed(("А-101", "ФИЗИКА", "", day)))
        steps += [await svc.refresh_exams(), await subjects(maker)]
        books["a.xls"] = ("v3", parsed())  # шаблон без экзаменов
        steps += [await svc.refresh_exams(), await subjects(maker)]
        books["a.xls"] = OSError("сеть")
        steps += [await svc.refresh_exams(), await subjects(maker)]
        async with maker() as session:
            source = await session.scalar(select(ExamSource))
            return steps, source.status, source.message

    steps, status, message = run(body)
    assert steps == [
        True, ["ЛОГИКА", "ХИМИЯ"],
        True, ["ФИЗИКА"],
        True, ["ФИЗИКА"],  # файл плох сам — скорый повтор не поможет
        False, ["ФИЗИКА"],  # сеть — повторить скоро
    ]  # fmt: skip
    assert status == "error" and "сайтом университета" in message


def test_file_gone_from_the_site_leaves_only_after_the_new_one_loads(monkeypatch):
    day = date(2027, 1, 14)

    async def body(maker):
        books = {
            "old.xls": ("v1", parsed(("А-101", "СТАРЫЙ", "", day))),
            "new.xls": OSError("сеть"),
        }
        serve(monkeypatch, maker, site(("all", "bachelor", "old.xls")), books)
        await svc.refresh_exams()
        serve(monkeypatch, maker, site(("all", "bachelor", "new.xls")), books)
        await svc.refresh_exams()
        before = await subjects(maker)
        books["new.xls"] = ("v1", parsed(("А-101", "НОВЫЙ", "", day)))
        serve(monkeypatch, maker, site(failed=("all",)), books)  # страница не открылась
        await svc.refresh_exams()
        kept = await subjects(maker)
        serve(monkeypatch, maker, site(("all", "bachelor", "new.xls")), books)
        await svc.refresh_exams()
        return before, kept, await subjects(maker)

    assert run(body) == (["СТАРЫЙ"], ["СТАРЫЙ"], ["НОВЫЙ"])


def test_only_the_latest_session_is_shown(monkeypatch):
    catalog = site(("all", "bachelor", "summer.xls"), ("mag", "master", "winter.xls"))
    books = {
        "summer.xls": ("v1", parsed(("А-101", "ХИМИЯ", "", date(2026, 6, 9)), year=2026, season="summer")),
        "winter.xls": ("v1", parsed(("А-101", "ФИЗИКА", "", date(2027, 1, 20)))),
    }

    async def body(maker):
        serve(monkeypatch, maker, catalog, books)
        await svc.refresh_exams()
        async with maker() as session:
            group = Group(name="А-101", program_level=BACHELOR)
            session.add(group)
            await session.commit()
            window = await svc.current_window(session, date(2027, 1, 20))
            found = await svc.exams_of_group(session, group, window.key)
            # на следующий день после последнего экзамена сессии уже нет
            gone = await svc.current_window(session, date(2027, 1, 21))
            return window.key, window.end, found, gone

    # экзамен магистров бакалавру не достался, а прошлое лето не показано
    assert run(body) == ("2027-1", date(2027, 1, 20), (None, []), None)


def test_group_and_teacher_selection(monkeypatch):
    days = [date(2027, 1, 20), date(2027, 1, 14), None]
    rows = [("АДП-122", name, "доц. Королева И. Ю", day) for name, day in zip("АБВ", days)]
    rows += [("МС-128", "Б", "доц.Королева И.Ю.; Волчков", days[1]), ("МС-128", "Г", "Иванов И.И.", days[0])]
    books = {"a.xls": ("v1", parsed(*rows))}

    async def body(maker):
        serve(monkeypatch, maker, site(("all", "bachelor", "a.xls")), books)
        await svc.refresh_exams()
        async with maker() as session:
            source = ScheduleSource(url="u", dep="d", program_level=BACHELOR)
            session.add(source)
            await session.flush()
            group = Group(name="УТС-122", program_level=BACHELOR, source_id=source.id)
            session.add_all([group, Group(name="МС-128", program_level=BACHELOR, source_id=source.id)])
            await session.flush()
            session.add(Lesson(group_id=group.id, week=1, weekday=1, slot_from=0, slot_to=0,
                               slot_label="1-2", start_time="08:30", end_time="10:00",
                               subject="Х", teacher="Волчков П.П."))  # fmt: skip
            await session.commit()
            name, exams = await svc.exams_of_group(session, group, "2027-1")
            koroleva = svc.merge_streams(await svc.exams_of_teacher(session, "Королева И.Ю.", "2027-1"))
            # «Волчков» без инициалов узнаётся по парам, где он записан полностью
            volchkov = await svc.exams_of_teacher(session, "Волчков П.П.", "2027-1")
            count = await session.scalar(select(func.count(Exam.id)))
            return (name, [e.subject for e in exams], [(e.subject, g) for e, g in koroleva],
                    [e.group_name for e in volchkov], count)  # fmt: skip

    name, subjects_, koroleva, volchkov, count = run(body)
    assert name == "АДП-122" and subjects_ == ["Б", "А", "В"]  # без даты — в конце
    assert koroleva == [("Б", ["АДП-122", "МС-128"]), ("А", ["АДП-122"]), ("В", ["АДП-122"])]
    assert volchkov == ["МС-128"] and count == 5
