"""Схема БД: индексы и значения по умолчанию на свежей и на старой базе.

Живой базы тесты не касаются: сверяются модели и тексты DDL из `init_db`.
Главное — чтобы свежая база (create_all) и старая (create_all + доливки)
приходили к одной схеме.

Запуск:  python -m pytest tests -q
"""
from __future__ import annotations

import re

from sqlalchemy import UniqueConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex

from bot.db import session as db_session
from bot.db.models import Base, Lesson, User


def _table(name: str):
    return Base.metadata.tables[name]


def _indexes(table_name: str) -> dict[str, tuple[str, ...]]:
    """{имя индекса: (столбцы)} по модели."""
    return {
        index.name: tuple(column.name for column in index.columns)
        for index in _table(table_name).indexes
    }


def _statements(prefix: str) -> list[str]:
    return [s for s in db_session.INDEX_FIXES if s.startswith(prefix)]


def _name_of(statement: str) -> str:
    return re.search(r"INDEX IF (?:NOT )?EXISTS (\w+)", statement).group(1)


def test_users_group_id_is_indexed():
    assert _indexes("users").get("ix_users_group_id") == ("group_id",)


def test_users_index_is_created_on_old_database():
    assert any(
        s.startswith("CREATE INDEX IF NOT EXISTS ix_users_group_id ON users (group_id)")
        for s in db_session.INDEX_FIXES
    )


def test_groups_source_index_exists_in_model_and_is_created_on_old_database():
    assert _indexes("groups").get("ix_groups_source_id") == ("source_id",)
    assert any(
        s.startswith("CREATE INDEX IF NOT EXISTS ix_groups_source_id ON groups (source_id)")
        for s in db_session.INDEX_FIXES
    )


def test_every_create_matches_the_index_in_the_model():
    # DDL для старой базы и модель для свежей обязаны давать один индекс
    for statement in _statements("CREATE INDEX"):
        name = _name_of(statement)
        table_name = re.search(r" ON (\w+) ", statement).group(1)
        columns = tuple(re.search(r"\(([\w, ]+)\)", statement).group(1).replace(" ", "").split(","))
        assert _indexes(table_name).get(name) == columns, statement
        index = next(i for i in _table(table_name).indexes if i.name == name)
        compiled = str(CreateIndex(index).compile(dialect=postgresql.dialect()))
        assert f"CREATE INDEX {name} ON {table_name}" in compiled


# индекс-дубль -> таблица, где его закрывает уникальное ограничение
DUPLICATES = {
    "ix_lesson_dates_lesson_id": ("lesson_dates", "lesson_id", "uq_lesson_date"),
    "ix_groups_name": ("groups", "name", "uq_group_name_level"),
    "ix_lesson_notes_telegram_id": ("lesson_notes", "telegram_id", "uq_note_place"),
}


def test_duplicate_indexes_are_dropped_on_old_database():
    dropped = {_name_of(s) for s in _statements("DROP INDEX")}
    assert dropped == set(DUPLICATES)
    for statement in _statements("DROP INDEX"):
        assert statement.startswith("DROP INDEX IF EXISTS "), statement


def test_duplicate_indexes_are_gone_from_models():
    for name, (table_name, column, _) in DUPLICATES.items():
        assert name not in _indexes(table_name)
        assert not _table(table_name).c[column].index


def test_dropped_index_is_a_prefix_of_a_unique_constraint():
    # DROP безопасен, только пока уникальное ограничение начинается с того же столбца
    for name, (table_name, column, constraint_name) in DUPLICATES.items():
        constraint = next(
            c
            for c in _table(table_name).constraints
            if isinstance(c, UniqueConstraint) and c.name == constraint_name
        )
        assert [c.name for c in constraint.columns][0] == column, name


def test_dropping_never_touches_indexes_that_serve_lookups():
    dropped = {_name_of(s) for s in _statements("DROP INDEX")}
    # по этим столбцам нет уникального ограничения с ведущим тем же столбцом
    for table_name, column in [
        ("lesson_dates", "on_date"),
        ("lesson_notes", "group_id"),
        ("lesson_notes", "on_date"),
        ("lessons", "group_id"),
        ("groups", "program_level"),
    ]:
        assert f"ix_{table_name}_{column}" not in dropped
        assert f"ix_{table_name}_{column}" in _indexes(table_name)


def test_notify_default_is_the_same_on_fresh_and_old_database():
    default = User.__table__.c.notify.server_default
    assert default is not None
    assert str(default.arg).lower() in {"true", "1"}
    assert any(
        s.replace("  ", " ") == "ALTER TABLE users ALTER COLUMN notify SET DEFAULT TRUE"
        for s in db_session.INDEX_FIXES
    )


def test_notify_stays_not_null():
    assert User.__table__.c.notify.nullable is False


def test_index_fixes_are_idempotent_statements():
    # init_db гоняет их при каждом старте
    for statement in db_session.INDEX_FIXES:
        assert re.match(
            r"(CREATE INDEX IF NOT EXISTS|DROP INDEX IF EXISTS|ALTER TABLE \w+ ALTER COLUMN \w+ SET DEFAULT)",
            statement,
        ), statement


def test_lesson_dates_keep_loading_with_the_lesson():
    # Lesson.dates читают api.py и changes.py без явной загрузки; пока там
    # нет selectinload везде, ленивой дозагрузки в async-сессии быть не должно
    assert Lesson.dates.property.lazy == "selectin"
