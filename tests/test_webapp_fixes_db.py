"""Запись пользователей, заметки и версия расписания — на настоящем PostgreSQL.

upsert, JSONB `||` и гонки двух сессий проверяются только на живой базе, как
и вся работа с ней. Тесты пропускаются, пока не задана TEST_DATABASE_URL, —
например, отдельная пустая база рядом с рабочей:

    TEST_DATABASE_URL=postgresql+asyncpg://schedule:schedule@localhost:5433/schedule_test

Таблицы в ней пересоздаются с нуля, поэтому имя базы обязано содержать
«test»: на рабочую базу этот файл не пустит сам себя.

Запуск:  python -m pytest tests -q
"""
from __future__ import annotations

import asyncio
import os
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from bot.db.models import (
    Base,
    Group,
    Lesson,
    LessonDate,
    LessonNote,
    ProgramLevel,
    ScheduleSource,
)
from bot.services import notes_service as notes
from bot.services import schedule_service as svc

URL = os.getenv("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="нужна TEST_DATABASE_URL (отдельная тестовая база)")

DAY = date(2026, 10, 5)


def run(coro_factory):
    """Один прогон на свежем движке: у asyncpg соединения привязаны к циклу событий."""

    async def main():
        assert "test" in URL.rsplit("/", 1)[-1], "TEST_DATABASE_URL должна указывать на тестовую базу"
        engine = create_async_engine(URL)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            return await coro_factory(maker)
        finally:
            await engine.dispose()

    return asyncio.run(main())


async def seed_lessons(maker, subjects=("Физика",), slot=2, dates=(DAY,)) -> tuple[int, list[int]]:
    """Группа и по паре на каждый предмет в один слот -> (id группы, id пар)."""
    async with maker() as session:
        source = ScheduleSource(
            url="https://x/y.xls", dep="d", program_level=ProgramLevel.bachelor, status="ok"
        )
        group = Group(name="АБВ-1", program_level=ProgramLevel.bachelor)
        session.add_all([source, group])
        await session.flush()
        ids = []
        for subject in subjects:
            lesson = Lesson(
                group_id=group.id, week=1, weekday=1, slot_from=slot, slot_to=slot,
                slot_label=str(slot), start_time="10:00", end_time="11:30", subject=subject,
            )
            lesson.dates = [LessonDate(on_date=d) for d in dates]
            session.add(lesson)
            await session.flush()
            ids.append(lesson.id)
        await session.commit()
        return group.id, ids


# ── users: upsert ──────────────────────────────────────────────────────


def test_parallel_first_requests_do_not_collide():
    async def body(maker):
        group_id, _ = await seed_lessons(maker)

        async def one(kind):
            async with maker() as session:
                if kind == "group":
                    await svc.set_user_group(session, 5, group_id)
                elif kind == "notify":
                    await svc.set_user_notify(session, 5, False)
                else:
                    await svc.set_user_prefs(session, 5, {"real": True})

        # раньше: «прочитал — нет строки — вставил» -> IntegrityError у второго
        await asyncio.gather(*(one(k) for k in ["group", "notify", "prefs"] * 4))
        async with maker() as session:
            user = await svc.get_user(session, 5)
            return user.group_id, user.notify, user.prefs

    assert run(body) == (1, False, {"real": True})


def test_same_group_does_not_rewrite_the_row():
    async def body(maker):
        group_id, _ = await seed_lessons(maker)
        async with maker() as session:
            await svc.set_user_group(session, 7, group_id)
            before = (await session.execute(text("select xmin from users where telegram_id=7"))).scalar()
        async with maker() as session:
            await svc.set_user_group(session, 7, group_id)
            await svc.set_user_notify(session, 7, True)  # уже true
            same = (await session.execute(text("select xmin from users where telegram_id=7"))).scalar()
        return before == same

    assert run(body) is True


def test_group_and_notify_change_when_they_really_change():
    async def body(maker):
        group_id, _ = await seed_lessons(maker)
        async with maker() as session:
            await svc.set_user_notify(session, 8, False)  # строки ещё нет
            await svc.set_user_group(session, 8, group_id)
            await svc.set_user_notify(session, 8, True)
            user = await svc.get_user(session, 8)
            return user.group_id, user.notify

    assert run(body) == (1, True)


def test_missing_group_is_an_integrity_error():
    from sqlalchemy.exc import IntegrityError

    async def body(maker):
        async with maker() as session:
            with pytest.raises(IntegrityError):
                await svc.set_user_group(session, 9, 12345)

    run(body)


def test_prefs_from_two_devices_do_not_overwrite_each_other():
    async def body(maker):
        # у человека уже есть строка: оба устройства идут по пути «обновить»
        async with maker() as session:
            await svc.set_user_prefs(session, 1, {"teacher": "Начальный"})

        async def device(prefs):
            async with maker() as session:
                return await svc.set_user_prefs(session, 1, prefs)

        lost = 0
        for _ in range(20):
            # каждый круг с нуля: затёртый ключ иначе не отличить от старого значения
            async with maker() as session:
                await session.execute(text("update users set prefs = '{}'::jsonb where telegram_id = 1"))
                await session.commit()
            await asyncio.gather(
                device({"real": True}), device({"teacher": "Королева И.Ю."})
            )
            async with maker() as session:
                prefs = (await svc.get_user(session, 1)).prefs
            lost += prefs != {"real": True, "teacher": "Королева И.Ю."}
        return lost

    assert run(body) == 0


def test_prefs_merge_return_value_and_idempotence():
    async def body(maker):
        async with maker() as session:
            assert await svc.set_user_prefs(session, 2, {"real": True}) == {"real": True}
            merged = await svc.set_user_prefs(session, 2, {"teacher": "Иванов А.Б."})
            assert merged == {"real": True, "teacher": "Иванов А.Б."}
            before = (await session.execute(text("select xmin from users where telegram_id=2"))).scalar()
            again = await svc.set_user_prefs(session, 2, {"teacher": "Иванов А.Б."})
            after = (await session.execute(text("select xmin from users where telegram_id=2"))).scalar()
            return again, before == after

    again, untouched = run(body)
    assert again == {"real": True, "teacher": "Иванов А.Б."}
    assert untouched  # ничего не изменилось — строка не переписывалась


def test_empty_prefs_do_not_create_a_row_or_turn_null_into_empty():
    async def body(maker):
        async with maker() as session:
            assert await svc.set_user_prefs(session, 3, {}) == {}
            assert await svc.get_user(session, 3) is None
            await svc.ensure_user(session, 3)
            assert await svc.set_user_prefs(session, 3, {}) == {}
            return (await svc.get_user(session, 3)).prefs

    assert run(body) is None  # «ещё ничего не сохраняли» осталось нулём


# ── версия расписания и порядок пар ───────────────────────────────────


def test_source_stamp_includes_date_basis_and_falls_back_to_fetched_at():
    async def body(maker):
        async with maker() as session:
            source = ScheduleSource(
                url="https://x/a.xls", dep="d", program_level=ProgramLevel.bachelor,
                etag='"e"', last_modified="Mon", date_basis="2026-09-01|2026-12-29|1",
            )
            bare = ScheduleSource(
                url="https://x/b.xls", dep="d", program_level=ProgramLevel.bachelor,
                fetched_at=datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc),
            )
            session.add_all([source, bare])
            await session.commit()
            first = await svc.source_stamp(session, source.id)
            source.date_basis = "2026-09-01|2026-12-29|2"  # правила дат поменялись
            await session.commit()
            second = await svc.source_stamp(session, source.id)

            bare_first = await svc.source_stamp(session, bare.id)
            bare.fetched_at = datetime(2026, 10, 2, 12, 0, tzinfo=timezone.utc)
            await session.commit()
            bare_second = await svc.source_stamp(session, bare.id)
            return first, second, bare_first, bare_second, await svc.source_stamp(session, None)

    first, second, bare_first, bare_second, none_stamp = run(body)
    assert first != second and "2026-09-01|2026-12-29|1" in first
    assert bare_first != "||" and bare_first != bare_second
    assert none_stamp == ""


def test_lessons_come_in_a_stable_order():
    async def body(maker):
        group_id, ids = await seed_lessons(maker, subjects=("Б", "А", "В", "Г"))
        async with maker() as session:
            return ids, [lesson.id for lesson in await svc.lessons_of_group(session, group_id)]

    ids, got = run(body)
    assert got == sorted(ids)


# ── заметки ────────────────────────────────────────────────────────────


def test_parallel_first_notes_on_one_place_do_not_collide():
    async def body(maker):
        _, (lesson_id,) = await seed_lessons(maker)

        async def write(i):
            async with maker() as session:
                if i % 2:
                    return await notes.set_text(session, 1, lesson_id, DAY, f"заметка {i}")
                return await notes.set_reminder(
                    session, 1, lesson_id, DAY, datetime.now(timezone.utc) + timedelta(days=1)
                )

        results = await asyncio.gather(*(write(i) for i in range(8)))
        async with maker() as session:
            rows = list(await session.scalars(select(LessonNote)))
        return results, rows

    results, rows = run(body)
    assert all(results)
    assert len(rows) == 1
    assert rows[0].remind_at is not None  # текст и напоминание сложились в одну строку


def test_empty_text_deletes_the_note_and_its_reminder():
    async def body(maker):
        _, (lesson_id,) = await seed_lessons(maker)
        async with maker() as session:
            at = datetime.now(timezone.utc) + timedelta(days=1)
            await notes.set_text(session, 1, lesson_id, DAY, "  принести тетрадь  ")
            await notes.set_reminder(session, 1, lesson_id, DAY, at)
            await notes.set_text(session, 1, lesson_id, DAY, "новый текст")
            kept = (await session.scalars(select(LessonNote))).one()
            assert kept.text == "новый текст" and kept.remind_at is not None  # напоминание не тронуто
            await notes.set_text(session, 1, lesson_id, DAY, "")
            return list(await session.scalars(select(LessonNote)))

    assert run(body) == []


def test_removing_a_reminder_from_a_textless_note_deletes_the_row():
    async def body(maker):
        _, (lesson_id,) = await seed_lessons(maker)
        async with maker() as session:
            at = datetime.now(timezone.utc) + timedelta(days=1)
            await notes.set_reminder(session, 1, lesson_id, DAY, at)
            assert len(list(await session.scalars(select(LessonNote)))) == 1
            await notes.set_reminder(session, 1, lesson_id, DAY, None)
            gone = list(await session.scalars(select(LessonNote)))

            await notes.set_text(session, 1, lesson_id, DAY, "с текстом")
            await notes.set_reminder(session, 1, lesson_id, DAY, at)
            await notes.set_reminder(session, 1, lesson_id, DAY, None)
            kept = list(await session.scalars(select(LessonNote)))
            return gone, [(n.text, n.remind_at) for n in kept]

    gone, kept = run(body)
    assert gone == []
    assert kept == [("с текстом", None)]


def test_new_reminder_time_resets_the_sent_flag():
    async def body(maker):
        _, (lesson_id,) = await seed_lessons(maker)
        async with maker() as session:
            await notes.set_text(session, 1, lesson_id, DAY, "x")
            await notes.set_reminder(session, 1, lesson_id, DAY, datetime.now(timezone.utc) + timedelta(hours=1))
            note = (await session.scalars(select(LessonNote))).one()
            note.remind_sent = True
            await session.commit()
            await notes.set_reminder(session, 1, lesson_id, DAY, datetime.now(timezone.utc) + timedelta(hours=2))
            await session.refresh(note)
            return note.remind_sent

    assert run(body) is False


def test_spent_reminder_without_text_is_hidden_and_purged():
    async def body(maker):
        group_id, (lesson_id,) = await seed_lessons(maker)
        async with maker() as session:
            await notes.set_reminder(session, 1, lesson_id, DAY, datetime.now(timezone.utc) + timedelta(hours=1))
            waiting = await notes.list_notes(session, 1, group_id)
            note = (await session.scalars(select(LessonNote))).one()
            note.remind_sent = True  # рассыльщик отправил и отметил
            await session.commit()
            shown = await notes.list_notes(session, 1, group_id)
            still_in_db = len(list(await session.scalars(select(LessonNote))))
            await notes.purge_spent(session)
            await session.commit()
            left = len(list(await session.scalars(select(LessonNote))))
            return len(waiting), shown, still_in_db, left

    waiting, shown, still_in_db, left = run(body)
    assert waiting == 1  # неотправленное напоминание отдаётся как раньше
    assert shown == []
    assert still_in_db == 1 and left == 0


def test_spent_row_is_cleaned_on_the_next_edit_of_the_same_person():
    async def body(maker):
        _, (first, second) = await seed_lessons(maker, subjects=("Физика", "Химия"))
        async with maker() as session:
            await notes.set_reminder(session, 1, first, DAY, datetime.now(timezone.utc) + timedelta(hours=1))
            note = (await session.scalars(select(LessonNote))).one()
            note.remind_sent = True
            await session.commit()
            await notes.set_text(session, 1, second, DAY, "другая заметка")
            return [n.text for n in await session.scalars(select(LessonNote))]

    assert run(body) == ["другая заметка"]


def test_spent_reminder_with_text_stays():
    async def body(maker):
        group_id, (lesson_id,) = await seed_lessons(maker)
        async with maker() as session:
            await notes.set_text(session, 1, lesson_id, DAY, "важно")
            await notes.set_reminder(session, 1, lesson_id, DAY, datetime.now(timezone.utc) + timedelta(hours=1))
            note = (await session.scalars(select(LessonNote))).one()
            note.remind_sent = True
            await session.commit()
            await notes.purge_spent(session)
            await session.commit()
            return [n["text"] for n in await notes.list_notes(session, 1, group_id)]

    assert run(body) == ["важно"]


def test_note_for_a_day_without_the_lesson_is_refused():
    async def body(maker):
        _, (lesson_id,) = await seed_lessons(maker)
        async with maker() as session:
            wrong_day = await notes.set_text(session, 1, lesson_id, DAY + timedelta(days=1), "x")
            no_lesson = await notes.set_text(session, 1, 99999, DAY, "x")
            reminder = await notes.set_reminder(session, 1, lesson_id, DAY + timedelta(days=1), None)
            return wrong_day, no_lesson, reminder, list(await session.scalars(select(LessonNote)))

    assert run(body) == (False, False, False, [])


def test_place_does_not_load_lesson_dates():
    """_place берёт три колонки, а не пару целиком вместе с её датами."""

    async def body(maker):
        _, (lesson_id,) = await seed_lessons(maker)
        statements: list[str] = []
        async with maker() as session:
            from sqlalchemy import event

            engine = session.bind.sync_engine
            event.listen(
                engine, "before_cursor_execute",
                lambda conn, cur, stmt, params, ctx, many: statements.append(stmt),
            )
            key = await notes._place(session, 1, lesson_id, DAY)
        return key, statements

    key, statements = run(body)
    assert key["subject_key"] == "физика" and key["slot_from"] == 2
    assert len(statements) == 1  # session.get(Lesson) добавил бы выборку дат


def test_subgroups_with_one_key_give_one_stable_lesson_id():
    async def body(maker):
        group_id, ids = await seed_lessons(maker, subjects=("Физика", "физика ", "ФИЗИКА"))
        async with maker() as session:
            await notes.set_text(session, 1, ids[-1], DAY, "общая заметка")
            first = await notes.list_notes(session, 1, group_id)
            second = await notes.list_notes(session, 1, group_id)
            return ids, first, second

    ids, first, second = run(body)
    assert first == second
    assert [n["lesson_id"] for n in first] == [min(ids)]
    assert first[0]["text"] == "общая заметка"


def test_notes_come_out_in_creation_order():
    async def body(maker):
        group_id, ids = await seed_lessons(
            maker, subjects=("А", "Б", "В"), dates=(DAY, DAY + timedelta(days=1))
        )
        async with maker() as session:
            for lesson_id in reversed(ids):
                await notes.set_text(session, 1, lesson_id, DAY, f"к {lesson_id}")
            return ids, await notes.list_notes(session, 1, group_id)

    ids, out = run(body)
    assert [n["lesson_id"] for n in out] == list(reversed(ids))
