"""Схема БД: группы разнесены по уровням (бакалавриат / магистратура)."""
from __future__ import annotations

import enum
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class ProgramLevel(str, enum.Enum):
    bachelor = "bachelor"
    master = "master"


class LessonType(str, enum.Enum):
    lek = "lek"
    sem = "sem"
    lab = "lab"


class ScheduleSource(Base):
    """Файл расписания на сайте ВолгГТУ.

    Каталог сайта целиком складывается сюда, а `enabled` отмечает то, что
    пользователи выбрали в настройках приложения: именно эти файлы бот
    скачивает и потом обновляет сам.
    """

    __tablename__ = "schedule_sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    url: Mapped[str] = mapped_column(String(500), unique=True, index=True)
    dep: Mapped[str] = mapped_column(String(16), index=True)  # fevt, mag, ...
    dep_title: Mapped[str] = mapped_column(String(128), default="")
    faculty: Mapped[str] = mapped_column(String(32), default="")  # ФЭВТ
    program_level: Mapped[ProgramLevel] = mapped_column(
        Enum(ProgramLevel, name="program_level"), index=True
    )
    course: Mapped[int | None] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(128), default="")  # «2 курс»
    file_name: Mapped[str] = mapped_column(String(255), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    # new — ещё не скачивали, loading — качаем прямо сейчас, ok, error
    status: Mapped[str] = mapped_column(String(16), default="new")
    message: Mapped[str] = mapped_column(Text, default="")
    groups_count: Mapped[int] = mapped_column(Integer, default=0)
    lessons_count: Mapped[int] = mapped_column(Integer, default=0)
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # ETag и Last-Modified прошлого ответа сайта: с ними повторная проверка
    # файла стоит один запрос без тела (304), а не скачивание заново.
    etag: Mapped[str] = mapped_column(String(128), default="")
    last_modified: Mapped[str] = mapped_column(String(64), default="")
    # Правила расчёта дат на момент прошлого импорта: «начало|конец|версия».
    # Не совпали с нынешними — значит даты пересчитались от наших настроек, а
    # не от правки учебного отдела, и сравнивать их в этот раз нельзя.
    date_basis: Mapped[str] = mapped_column(String(64), default="")
    # Семестр этого файла (см. bot/parsing/semester.py). По одним и тем же
    # ссылкам сначала лежит осень, потом весна, и меняются файлы не разом.
    # Пусто — файл разобран до появления колонок: семестр из настроек.
    sem_start: Mapped[date | None] = mapped_column(Date)
    sem_end: Mapped[date | None] = mapped_column(Date)


class Group(Base):
    __tablename__ = "groups"
    __table_args__ = (UniqueConstraint("name", "program_level", name="uq_group_name_level"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Отдельного индекса по имени нет: его заменяет uq_group_name_level, у
    # которого `name` ведущий столбец.
    name: Mapped[str] = mapped_column(String(32))
    program_level: Mapped[ProgramLevel] = mapped_column(
        Enum(ProgramLevel, name="program_level"), index=True
    )
    faculty: Mapped[str | None] = mapped_column(String(32))
    course: Mapped[int | None] = mapped_column(Integer)
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("schedule_sources.id", ondelete="SET NULL"), index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    lessons: Mapped[list["Lesson"]] = relationship(
        back_populates="group", cascade="all, delete-orphan"
    )

    @property
    def level_title(self) -> str:
        return "Магистратура" if self.program_level is ProgramLevel.master else "Бакалавриат"


class Lesson(Base):
    __tablename__ = "lessons"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[int] = mapped_column(
        ForeignKey("groups.id", ondelete="CASCADE"), index=True
    )
    week: Mapped[int] = mapped_column(Integer)  # 1 = числитель, 2 = знаменатель
    weekday: Mapped[int] = mapped_column(Integer)  # 1 = понедельник ... 6 = суббота
    slot_from: Mapped[int] = mapped_column(Integer)
    slot_to: Mapped[int] = mapped_column(Integer)
    slot_label: Mapped[str] = mapped_column(String(16))
    start_time: Mapped[str] = mapped_column(String(5))
    end_time: Mapped[str] = mapped_column(String(5))
    subject: Mapped[str] = mapped_column(Text)
    teacher: Mapped[str] = mapped_column(String(128), default="")
    room: Mapped[str] = mapped_column(String(32), default="")
    lesson_type: Mapped[LessonType] = mapped_column(
        Enum(LessonType, name="lesson_type"), default=LessonType.sem
    )
    raw_note: Mapped[str] = mapped_column(Text, default="")
    # Откуда взялись даты занятия: note (перечень в заметке), file (колонки
    # месяцев) или calc (расчёт по чётности). Нужно при сравнении двух версий
    # расписания — см. bot/parsing/dates.py.
    date_origin: Mapped[str] = mapped_column(String(8), default="calc")

    group: Mapped[Group] = relationship(back_populates="lessons")
    dates: Mapped[list["LessonDate"]] = relationship(
        back_populates="lesson", cascade="all, delete-orphan", lazy="selectin"
    )


class LessonDate(Base):
    """Конкретные календарные даты занятия — из них строится вкладка «Календарь»."""

    __tablename__ = "lesson_dates"
    __table_args__ = (UniqueConstraint("lesson_id", "on_date", name="uq_lesson_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Без своего индекса: выборку по паре и каскадное удаление обслуживает
    # uq_lesson_date, у которого `lesson_id` ведущий столбец.
    lesson_id: Mapped[int] = mapped_column(ForeignKey("lessons.id", ondelete="CASCADE"))
    on_date: Mapped[date] = mapped_column(Date, index=True)

    lesson: Mapped[Lesson] = relationship(back_populates="dates")


class ExamSource(Base):
    """Файл расписания экзаменов на сайте ВолгГТУ.

    Отдельно от `schedule_sources` нарочно: тот каталог — это выбор курса в
    настройках и файлы для парсера занятий, и экзамены среди них показались бы
    лишними «курсами». Группу человек выбирает один раз, по расписанию пар, а
    её экзамены находятся по названию (см. exam_service).
    """

    __tablename__ = "exam_sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    url: Mapped[str] = mapped_column(String(500), unique=True)
    dep: Mapped[str] = mapped_column(String(16))  # раздел сайта: all или mag
    program_level: Mapped[ProgramLevel] = mapped_column(
        Enum(ProgramLevel, name="program_level")
    )
    title: Mapped[str] = mapped_column(String(128), default="")
    # new — ещё не скачивали, ok, error
    status: Mapped[str] = mapped_column(String(16), default="new")
    message: Mapped[str] = mapped_column(Text, default="")
    # Какой сессии файл: «2027-1» — зимняя 2026/27, «2027-2» — летняя. Файлы на
    # сайте меняют по одному, и прошлая сессия соседствует там с новой.
    session: Mapped[str] = mapped_column(String(8), default="")
    exams_count: Mapped[int] = mapped_column(Integer, default=0)
    etag: Mapped[str] = mapped_column(String(128), default="")
    last_modified: Mapped[str] = mapped_column(String(64), default="")
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Версия парсера, которой разобран файл: сменилась — файл разбирается
    # заново, хотя сайт и отвечает «не менялся».
    parser_version: Mapped[int] = mapped_column(Integer, default=0)


class Exam(Base):
    """Экзамен группы. Группа записана названием, а не ссылкой на `groups`:
    файлы экзаменов грузятся независимо от расписания пар, и группы в них
    бывают такие, которых там нет."""

    __tablename__ = "exams"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(
        ForeignKey("exam_sources.id", ondelete="CASCADE"), index=True
    )
    group_name: Mapped[str] = mapped_column(String(32))
    subject: Mapped[str] = mapped_column(Text)
    teacher: Mapped[str] = mapped_column(Text, default="")
    room: Mapped[str] = mapped_column(Text, default="")
    # пусто — дату в файле разобрать не удалось, тогда смотреть date_text
    on_date: Mapped[date | None] = mapped_column(Date)
    date_text: Mapped[str] = mapped_column(String(32), default="")
    start_time: Mapped[str] = mapped_column(String(5), default="")


class User(Base):
    __tablename__ = "users"

    telegram_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # Индекс нужен рассылке (кому писать про группу) и внешнему ключу: при
    # удалении группы SET NULL иначе обходит всю таблицу.
    group_id: Mapped[int | None] = mapped_column(
        ForeignKey("groups.id", ondelete="SET NULL"), index=True
    )
    # Писать ли человеку, когда расписание его группы изменилось. Умолчание
    # и на стороне БД: на старой базе колонку добавляла доливка с DEFAULT TRUE,
    # свежая база должна выглядеть так же.
    notify: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    # Личные настройки приложения: «Реальные пары», открытый преподаватель.
    # Бот в них не заглядывает, только хранит и отдаёт обратно. Держать их
    # на устройстве нельзя: localStorage привязан к адресу страницы, а адрес
    # туннеля меняется при каждом перезапуске. None — ещё ничего не сохраняли.
    prefs: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    group: Mapped[Group | None] = relationship(lazy="joined")


class AppButton(Base):
    """Сообщение бота с кнопкой, открывающей приложение.

    Кнопка хранит адрес приложения на стороне Telegram, а адрес быстрого
    туннеля меняется при каждом перезапуске. Историю чата бот читать не
    может, поэтому запоминает такие сообщения сам — и при смене адреса
    переписывает в них кнопку. Иначе человек жмёт её под вчерашним
    напоминанием и попадает на мёртвый поддомен («no tunnel here»).
    """

    __tablename__ = "app_buttons"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # куда кнопка ведёт сейчас: совпало с текущим адресом — править незачем
    url: Mapped[str] = mapped_column(Text, default="")
    sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ImportLog(Base):
    __tablename__ = "import_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(Text)  # URL или имя файла
    program_level: Mapped[ProgramLevel | None] = mapped_column(
        Enum(ProgramLevel, name="program_level")
    )
    faculty: Mapped[str | None] = mapped_column(String(32))
    course: Mapped[int | None] = mapped_column(Integer)
    groups_count: Mapped[int] = mapped_column(Integer, default=0)
    lessons_count: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="ok")
    message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ScheduleChange(Base):
    """Что изменилось в расписании группы, когда учебный отдел правил файл.

    Строка появляется при перезаливе файла, если разбор дал не то, что лежало
    в базе. Рассылка идёт отдельной задачей и отмечает `notified`: между
    импортом и отправкой бот может перезапуститься, а сообщение потеряться
    не должно.
    """

    __tablename__ = "schedule_changes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[int] = mapped_column(
        ForeignKey("groups.id", ondelete="CASCADE"), index=True
    )
    # готовый текст сообщения: собрать его проще там, где известны старые пары
    summary: Mapped[str] = mapped_column(Text, default="")
    count: Mapped[int] = mapped_column(Integer, default=0)
    notified: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    group: Mapped[Group] = relationship(lazy="joined")


class LessonNote(Base):
    """Заметка человека к паре на конкретную дату.

    Привязка не к строке `lessons`, а к месту пары в расписании: группа,
    дата, номер слота и название предмета. Строки `lessons` живут только до
    следующего перезалива файла — учебный отдел правит файл, старые пары
    удаляются и создаются заново с новыми id, и заметка, привязанная к id,
    исчезла бы вместе с ними.
    """

    __tablename__ = "lesson_notes"
    __table_args__ = (
        UniqueConstraint(
            "telegram_id",
            "group_id",
            "on_date",
            "slot_from",
            "subject_key",
            name="uq_note_place",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Без своего индекса: заметки человека ищет uq_note_place, у которого
    # `telegram_id` ведущий столбец.
    telegram_id: Mapped[int] = mapped_column(BigInteger)
    group_id: Mapped[int] = mapped_column(
        ForeignKey("groups.id", ondelete="CASCADE"), index=True
    )
    on_date: Mapped[date] = mapped_column(Date, index=True)
    slot_from: Mapped[int] = mapped_column(Integer)
    # название предмета в свёрнутом виде: регистр и лишние пробелы не в счёт
    subject_key: Mapped[str] = mapped_column(String(200))
    text: Mapped[str] = mapped_column(Text, default="")
    # Когда напомнить об этой заметке и ушло ли напоминание. Строка живёт,
    # пока есть хоть что-то одно: текст или неотправленное напоминание.
    remind_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    remind_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
