"""Асинхронный движок и фабрика сессий."""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ..config import settings
from .models import Base

engine = create_async_engine(settings.database_url, echo=False, pool_pre_ping=True)
SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


# Колонки, добавленные к уже существовавшим таблицам. create_all создаёт
# только недостающие таблицы и не трогает те, что есть, поэтому на базе,
# заведённой прошлой версией бота, такую колонку надо досоздать руками.
LATE_COLUMNS = [
    "ALTER TABLE groups ADD COLUMN IF NOT EXISTS source_id INTEGER "
    "REFERENCES schedule_sources(id) ON DELETE SET NULL",
    "ALTER TABLE schedule_sources ADD COLUMN IF NOT EXISTS etag VARCHAR(128) DEFAULT ''",
    "ALTER TABLE schedule_sources ADD COLUMN IF NOT EXISTS last_modified VARCHAR(64) DEFAULT ''",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS notify BOOLEAN DEFAULT TRUE NOT NULL",
    "ALTER TABLE lessons ADD COLUMN IF NOT EXISTS date_origin VARCHAR(8) "
    "DEFAULT 'calc' NOT NULL",
    "ALTER TABLE schedule_sources ADD COLUMN IF NOT EXISTS date_basis VARCHAR(64) DEFAULT ''",
    "ALTER TABLE lesson_notes ADD COLUMN IF NOT EXISTS remind_at TIMESTAMPTZ",
    "ALTER TABLE lesson_notes ADD COLUMN IF NOT EXISTS remind_sent BOOLEAN "
    "DEFAULT FALSE NOT NULL",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS prefs JSONB",
    "ALTER TABLE schedule_sources ADD COLUMN IF NOT EXISTS sem_start DATE",
    "ALTER TABLE schedule_sources ADD COLUMN IF NOT EXISTS sem_end DATE",
]

# Индексы и умолчания, в которых старая база разошлась с моделями. create_all
# не создаёт индексы у уже существовавших таблиц и не удаляет лишние, поэтому
# приводим базу к моделям руками. Всё идемпотентно: гоняется при каждом старте.
INDEX_FIXES = [
    # Рассылке нужны пользователи группы, а удаление группы (SET NULL) без
    # индекса обходит всю таблицу users.
    "CREATE INDEX IF NOT EXISTS ix_users_group_id ON users (group_id)",
    # В модели индекс есть, но колонку добавляла доливка, и индекса у неё нет.
    "CREATE INDEX IF NOT EXISTS ix_groups_source_id ON groups (source_id)",
    # Дубли: ведущий столбец уникального ограничения (uq_lesson_date,
    # uq_group_name_level, uq_note_place) тот же, поэтому запросы по нему идут
    # через ограничение, а отдельный индекс лишь замедляет запись.
    "DROP INDEX IF EXISTS ix_lesson_dates_lesson_id",
    "DROP INDEX IF EXISTS ix_groups_name",
    "DROP INDEX IF EXISTS ix_lesson_notes_telegram_id",
    # Умолчание уже стоит там, где колонку добавила доливка; на свежей базе
    # его даёт модель. Здесь же выравниваем базы, созданные до server_default.
    "ALTER TABLE users ALTER COLUMN notify SET DEFAULT TRUE",
]


async def init_db() -> None:
    """Создаёт таблицы, если их ещё нет (для MVP вместо миграций)."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        for statement in LATE_COLUMNS:
            await conn.execute(text(statement))
        for statement in INDEX_FIXES:
            await conn.execute(text(statement))
