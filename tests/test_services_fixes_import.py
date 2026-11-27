"""Запись разобранного расписания: пустой разбор, исчезнувшие группы, запросы.

Сессию изображает заглушка: она хранит «таблицу» групп и записывает, какие
запросы на удаление и обновление ушли в базу.

Запуск:  python -m pytest tests -q
"""
from __future__ import annotations

import asyncio
import os
import tempfile
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from bot.db.models import Group, ImportLog, Lesson, ProgramLevel, ScheduleChange, ScheduleSource
from bot.parsing.vstu_xls import ParsedLesson, ParsedSchedule
from bot.services import changes as changes_svc
from bot.services import import_service
from bot.services.import_service import ImportRejected, save_schedule

LEVEL = ProgramLevel.bachelor


def lesson(group: str, n: int = 1, **over) -> ParsedLesson:
    base = dict(group=group, week=1, weekday=1 + n % 5, slot_from=n % 5, slot_to=n % 5,
                subject=f"Предмет {n}", teacher="Иванов И.И.", room="101")
    base.update(over)
    return ParsedLesson(**base)


def parsed(groups: list[str], lessons: list[ParsedLesson]) -> ParsedSchedule:
    return ParsedSchedule(program_level="bachelor", groups=groups, lessons=lessons)


def old_sig(n: int = 1) -> changes_svc.LessonSig:
    return changes_svc.LessonSig(
        week=1, weekday=1 + n % 5, slot_from=n % 5, slot_label="1", start="08:30",
        end="10:05", subject=f"Предмет {n}", teacher="Иванов И.И.", room="101", kind="sem",
    )


class FakeSession:
    def __init__(self, groups: list[Group], source: ScheduleSource | None = None):
        self.groups = groups
        self.source = source
        self.added: list = []
        self.executed: list = []
        self.queries = 0
        self.commits = 0
        self._ids = iter(range(1000, 2000))

    async def get(self, model, pk):
        return self.source

    async def scalar(self, stmt):  # поиск группы по одной — N+1, не должно быть
        self.queries += 1
        return None

    async def scalars(self, stmt):
        self.queries += 1
        return list(self.groups)

    def add(self, obj):
        self.added.append(obj)
        if isinstance(obj, Group):
            self.groups.append(obj)

    async def flush(self):
        for group in self.groups:
            if group.id is None:
                group.id = next(self._ids)

    async def execute(self, stmt):
        self.executed.append(stmt)
        return SimpleNamespace(rowcount=0)

    async def commit(self):
        self.commits += 1

    def deleted_group_ids(self) -> list[int]:
        """id групп, у которых удалялись занятия."""
        out: list[int] = []
        for stmt in self.executed:
            compiled = stmt.compile(dialect=postgresql.dialect())
            if str(compiled).startswith("DELETE FROM lessons"):
                for value in compiled.params.values():
                    out.extend(value if isinstance(value, (list, tuple)) else [value])
        return out


def group(name: str, gid: int, source_id: int | None = 7) -> Group:
    return Group(id=gid, name=name, program_level=LEVEL, source_id=source_id)


def patch_snapshot(monkeypatch, before: dict[int, list]):
    async def fake(_session, group_ids):
        return {gid: list(before.get(gid, [])) for gid in group_ids}

    monkeypatch.setattr(changes_svc, "snapshot", fake)


def save(session, data, source_id=7):
    return asyncio.run(save_schedule(session, data, "https://x/a.xls", level=LEVEL,
                                     faculty="ФЭВТ", course=1, source_id=source_id))


# --- 2. пустой разбор ----------------------------------------------------------


def test_group_without_pairs_keeps_its_old_schedule(monkeypatch):
    full, empty = group("ИВТ-1", 1), group("ИВТ-2", 2)
    patch_snapshot(monkeypatch, {1: [old_sig()], 2: [old_sig(1), old_sig(2)]})
    session = FakeSession([full, empty])

    result = save(session, parsed(["ИВТ-1", "ИВТ-2"], [lesson("ИВТ-1")]))

    assert session.deleted_group_ids() == [1]  # у ИВТ-2 пары не тронуты
    assert any("ИВТ-2" in w for w in result.warnings)
    assert not any(
        isinstance(o, ScheduleChange) and o.group_id == 2 for o in session.added
    )  # «все пары убраны» людям не рассылаем


def test_empty_group_without_old_pairs_is_still_listed(monkeypatch):
    patch_snapshot(monkeypatch, {})
    session = FakeSession([])

    result = save(session, parsed(["ИВТ-1", "ИВТ-2"], [lesson("ИВТ-1")]))

    assert {g.name for g in session.groups} == {"ИВТ-1", "ИВТ-2"}
    assert result.groups == ["ИВТ-1", "ИВТ-2"]


def test_file_without_any_pair_is_an_error_and_touches_nothing(monkeypatch):
    patch_snapshot(monkeypatch, {1: [old_sig()]})
    source = ScheduleSource(id=7, date_basis="старое")
    session = FakeSession([group("ИВТ-1", 1)], source=source)

    with pytest.raises(ImportRejected):
        save(session, parsed(["ИВТ-1"], []))

    assert session.executed == []
    assert session.added == []
    assert session.commits == 0
    assert source.date_basis == "старое"  # отпечаток правил не тронут


def test_lessons_of_unknown_groups_do_not_make_the_file_non_empty(monkeypatch):
    patch_snapshot(monkeypatch, {})
    with pytest.raises(ImportRejected):
        save(FakeSession([]), parsed(["ИВТ-1"], [lesson("ЧУЖАЯ-9")]))


# --- 3. исчезнувшие группы -----------------------------------------------------


def test_group_gone_from_the_file_is_detached_from_the_source(monkeypatch):
    stays, gone = group("ИВТ-1", 1), group("ИВТ-9", 9)
    other_source = group("ХХХ-1", 5, source_id=8)  # группа чужого файла
    patch_snapshot(monkeypatch, {})
    session = FakeSession([stays, gone, other_source])

    save(session, parsed(["ИВТ-1"], [lesson("ИВТ-1")]))

    assert gone.source_id is None
    assert stays.source_id == 7
    assert other_source.source_id == 8
    assert gone in session.groups  # данные не удаляются


# --- 15. ImportLog и реальное число пар ----------------------------------------


def test_import_log_counts_only_saved_lessons(monkeypatch):
    patch_snapshot(monkeypatch, {})
    session = FakeSession([])
    data = parsed(
        ["ИВТ-1"],
        [lesson("ИВТ-1", 1), lesson("ИВТ-1", 2), lesson("ЧУЖАЯ-9", 3)],
    )

    result = save(session, data)

    log = next(o for o in session.added if isinstance(o, ImportLog))
    assert log.lessons_count == 2
    assert result.lessons_count == 2
    assert sum(isinstance(o, Lesson) for o in session.added) == 2


# --- 16. один запрос на группы ---------------------------------------------------


def test_groups_are_found_with_a_single_query(monkeypatch):
    names = [f"ИВТ-{i}" for i in range(1, 21)]
    patch_snapshot(monkeypatch, {})
    session = FakeSession([])

    save(session, parsed(names, [lesson(n, i) for i, n in enumerate(names)]))

    assert session.queries == 1


# --- 15. временный файл ------------------------------------------------------------


def test_temp_file_is_removed_when_writing_fails(monkeypatch):
    made: list[str] = []
    real = tempfile.mkstemp

    def spy(*args, **kwargs):
        fd, path = real(*args, **kwargs)
        made.append(path)
        return fd, path

    monkeypatch.setattr(tempfile, "mkstemp", spy)

    with pytest.raises(TypeError):
        import_service._write_temp(object(), ".xls")  # записать это в файл нельзя

    assert made and not os.path.exists(made[0])


def test_temp_file_is_written_when_all_is_well():
    path = import_service._write_temp(b"abc", ".xls")
    try:
        assert open(path, "rb").read() == b"abc"
        assert path.endswith(".xls")
    finally:
        os.unlink(path)
