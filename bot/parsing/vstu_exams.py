"""Парсер расписаний экзаменов ВолгГТУ (.xls и .xlsx).

Это не «шахматка» занятий: ни дней недели, ни номеров пар здесь нет. Лист
устроен проще — колонка на группу, а под названием группы друг за другом стоят
экзамены, каждый ровно в пять строк:

    ФИЗИКА                  предмет (ячейка объединена по группам потока)
    доц. Аршинов А.В.       преподаватель (тоже бывает объединён)
    16.01                   дата; во «2 курс» — одно число: «16»
    с 13.40                 время, если оно не обычное
    В-1003                  аудитория

Обычное время начала написано сноской под таблицей («Начало экзаменов в 8:30»),
учебный год и сессия — в шапке. Строки разбираются по месту, а не по виду
текста: аудитория «107» или «КАФЕДРА» и день «13» по форме ни от чего не
отличаются. Опорой служит строка дат: она одна на все группы сразу.

Чего в файле не разобрать, то остаётся как есть и попадает в предупреждения:
экзамен без даты студенту полезнее, чем пропавший экзамен.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from .classify import clean_subject
from .grid import MergedGrid
from .workbook import open_sheet

WINTER = "winter"
SUMMER = "summer"

ROWS_PER_EXAM = 5
DATE_ROW = 2  # строка даты внутри экзамена, считая с нуля
# Заголовок с группами — в верхней части листа, ниже уже сами экзамены.
MAX_HEADER_ROW = 30
# Сессия с пересдачами длится до полутора месяцев. Дата дальше от начала —
# опечатка в месяце, и верить ей нельзя: по последнему экзамену приложение
# решает, когда возвращать расписание пар.
SESSION_DAYS = 60
# До этого числа января в университете каникулы: одинокое «1» или «2» в строке
# дат зимней сессии — это февраль.
WINTER_FIRST_DAY = 9

# «ИВТ-160», «ПрИн-166», «МиР - 423», «Э-157/1», «ПП-451а», «ТЭРА - 2Н»,
# «ХТОВ-1.1н», «ФТКМ-3Св». Пробелы и уточнение в скобках убраны заранее.
GROUP_RE = re.compile(
    r"^[А-ЯЁA-Z][А-ЯЁA-Zа-яё]{0,6}-?\d+(?:\.\d+)?[А-ЯЁA-Zа-яё]{0,2}(?:/\d+)?$"
)
DAY_MONTH_RE = re.compile(
    r"^(\d{1,2})\s*[.,/]\s*(\d{1,2})(?:\s*[.,/]\s*(?:20)?\d{2})?\s*\.?\s*г?\.?$"
)
DAY_ONLY_RE = re.compile(r"^\d{1,2}$")
TIME_RE = re.compile(r"(\d{1,2})\s*[.:\-]\s*(\d{2})")
YEARS_RE = re.compile(r"(20\d{2})\s*[-–—]\s*(20\d{2})")
FULL_DATE_RE = re.compile(r"(\d{1,2})\s*\.\s*(\d{1,2})\s*\.\s*(20\d{2})")
DEFAULT_TIME_RE = re.compile(
    r"начало\s+экзаменов\s+в\s+(\d{1,2})\s*[.:]\s*(\d{2})", re.IGNORECASE
)
# Подписи под таблицей попадают в те же колонки, что и экзамены.
FOOTNOTE_RE = re.compile(r"^(?:и\.?\s*о\.?\s*)?(?:начало\s+экз|начальник)", re.IGNORECASE)
# «МАШИ- НОСТ- РОЕНИЯ»: перенос слова внутри узкой ячейки. «ЭНЕРГО- И
# РЕСУРСОСБЕРЕЖЕНИЕ» переносом не считается.
WORD_BREAK_RE = re.compile(r"(?<=[А-ЯЁа-яё])-\s+(?!(?:и|или)\b)(?=[А-ЯЁа-яё])", re.IGNORECASE)

# Латинские буквы, неотличимые на глаз от русских.
LOOKALIKES = str.maketrans("ABCEHKMOPTXY", "АВСЕНКМОРТХУ")


@dataclass
class ParsedExam:
    group: str
    subject: str
    teacher: str = ""
    room: str = ""
    on_date: date | None = None  # None — дату разобрать не удалось
    date_text: str = ""  # как записано в файле; нужно, когда on_date пуст
    start_time: str = ""  # «13:40»; пусто — в файле не сказано


@dataclass
class ParsedExams:
    season: str = WINTER
    year: int = 0  # год, на который приходится сессия: зима 2026/27 — 2027
    groups: list[str] = field(default_factory=list)
    exams: list[ParsedExam] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def session(self) -> str:
        """Метка сессии; метки сравниваются как строки: «2027-1» < «2027-2»."""
        return f"{self.year}-{1 if self.season == WINTER else 2}"


def group_key(name: str) -> str:
    """Название группы для сравнения: «ППМ 2», «ППМ-2» и «ппм - 2» — одно и то же."""
    core = re.sub(r"\([^)]*\)", "", name).upper().replace("Ё", "Е")
    return re.sub(r"[\s\-–—]", "", core).translate(LOOKALIKES)


def _tidy(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _groups_in(text: str) -> list[str]:
    """Группы из ячейки заголовка: обычно одна, но бывает «ЭКОМ-1, ЭКОМ-1В»."""
    names = [_tidy(re.sub(r"\s*([-/])\s*", r"\1", part)) for part in text.split(",")]
    names = [name for name in names if name]
    cores = [re.sub(r"\([^)]*\)|\s", "", name) for name in names]
    return names if names and all(GROUP_RE.match(core) for core in cores) else []


# ── дата и время ───────────────────────────────────────────────────────


def _raw_date(value) -> date | tuple[int, int] | int | None:
    """Ячейка даты -> готовая дата, (день, месяц), одно число дня или None."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value > 40000:  # дата, сохранённая числом Excel
            return date(1899, 12, 30) + timedelta(days=int(value))
        if value == int(value):
            return int(value) if 1 <= value <= 31 else None
        value = f"{value:.2f}"
    text = _tidy(str(value or ""))
    match = DAY_MONTH_RE.match(text)
    if match:
        day, month = int(match.group(1)), int(match.group(2))
        return (day, month) if 1 <= day <= 31 and 1 <= month <= 12 else None
    if DAY_ONLY_RE.match(text) and 1 <= int(text) <= 31:
        return int(text)
    return None


def parse_time(value) -> str:
    """«с 13.40», «С 11:00», 0.5694 (доля суток) -> «13:40»; не время — пусто."""
    if isinstance(value, (datetime, time)):
        return f"{value.hour:02d}:{value.minute:02d}"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if 0 < value < 1:
            minutes = round(value * 24 * 60)
            return f"{minutes // 60:02d}:{minutes % 60:02d}"
        value = f"{value:.2f}"
    match = TIME_RE.search(str(value or ""))
    if not match:
        return ""
    hour, minute = int(match.group(1)), int(match.group(2))
    return f"{hour:02d}:{minute:02d}" if hour < 24 and minute < 60 else ""


@dataclass
class _Calendar:
    """Какому году и месяцу принадлежат даты файла."""

    season: str
    year: int
    start: date

    def resolve(self, raw) -> date | None:
        """Дата экзамена или None, если в эту сессию она не укладывается."""
        try:
            if isinstance(raw, tuple):
                day, month = raw
                day_of = date(self.year - (self.season == WINTER and month >= 9), month, day)
            elif isinstance(raw, int):
                day_of = self._day_only(raw)
            else:
                day_of = raw
        except ValueError:  # 31.02
            return None
        if day_of is None:
            return None
        early = self.start - timedelta(days=14)
        return day_of if early <= day_of <= self.start + timedelta(days=SESSION_DAYS) else None

    def _day_only(self, day: int) -> date | None:
        """Одно число без месяца: ближайший такой день от начала экзаменов."""
        first = self.start
        if self.season == WINTER:
            first = max(first, date(self.year, 1, WINTER_FIRST_DAY))
        for shift in range(62):
            candidate = first + timedelta(days=shift)
            if candidate.day == day:
                return candidate
        return None


def _calendar(header: str, today: date) -> _Calendar:
    """Сессия по шапке: «2026 – 2027 учебный год. Зимняя сессия. Начало 29.12.2026».

    В файлах сокращённых программ учебного года нет, есть только дата начала;
    нет и её — берём ближайшую к сегодняшнему дню сессию.
    """
    starts = []
    for day, month, year in FULL_DATE_RE.findall(header):
        try:
            starts.append(date(int(year), int(month), int(day)))
        except ValueError:
            continue
    start = min(starts) if starts else None
    years = YEARS_RE.search(header)

    lower = header.lower()
    if "летн" in lower:
        season = SUMMER
    elif "зимн" in lower:
        season = WINTER
    else:
        month = (start or today).month
        season = WINTER if month >= 9 or month <= 3 else SUMMER

    if years:
        year = int(years.group(2))
    else:
        base = start or today
        year = base.year + (season == WINTER and base.month >= 9)

    # Начало в шапке бывает с опечаткой в годе — тогда оно не от этой сессии
    usual = date(year - 1, 12, 23) if season == WINTER else date(year, 5, 25)
    if start is None or abs((start - usual).days) > 45:
        start = usual
    return _Calendar(season, year, start)


# ── сетка ──────────────────────────────────────────────────────────────


def _date_cells(grid: MergedGrid, row: int, columns: list[int], day_only: bool) -> int:
    """Сколько колонок в строке похожи на дату."""
    count = 0
    for col in columns:
        raw = _raw_date(grid.value(row, col))
        if raw is not None and (day_only or not isinstance(raw, int)):
            count += 1
    return count


def _find_header(grid: MergedGrid) -> tuple[int, list[tuple[int, list[str]]]]:
    """Строка с группами -> (номер, [(колонка, группы), …]).

    Аудитории «В-703», «А 302» по форме те же группы, и строка аудиторий
    бывает не короче заголовка. Поэтому берётся не самая длинная строка, а
    первая, под которой на своём месте стоят даты.
    """
    for row in range(min(grid.nrows, MAX_HEADER_ROW)):
        found = []
        for col in range(grid.ncols):
            if grid.is_top_left(row, col):
                names = _groups_in(grid.text(row, col))
                if names:
                    found.append((col, names))
        if found and _date_cells(grid, row + 1 + DATE_ROW, [c for c, _ in found], True):
            return row, found
    raise ValueError("не найдена строка с названиями групп")


def _sheet_text(grid: MergedGrid, rows: range) -> str:
    return " ".join(
        grid.text(r, c)
        for r in rows
        for c in range(grid.ncols)
        if grid.is_top_left(r, c) and grid.text(r, c)
    )


def _date_row(grid: MergedGrid, start: int, columns: list[int], day_only: bool) -> int | None:
    """Строка дат экзамена, который начинается со строки start.

    Обычно она третья. Вставили в файл лишнюю строку — ищем её рядом, чтобы
    сдвиг не превратил аудитории в предметы у всех групп до конца листа.
    """
    usual = start + DATE_ROW
    for row in (usual, usual + 1, usual - 1, usual + 2):
        if row < grid.nrows and _date_cells(grid, row, columns, day_only):
            return row
    return None


def parse_exam_grid(grid: MergedGrid, today: date | None = None) -> ParsedExams:
    header_row, header = _find_header(grid)
    calendar = _calendar(_sheet_text(grid, range(header_row)), today or date.today())
    out = ParsedExams(season=calendar.season, year=calendar.year)
    columns = [col for col, _ in header]
    known = set(columns)
    for col in range(grid.ncols):
        text = grid.text(header_row, col)
        if text and grid.is_top_left(header_row, col) and col not in known:
            out.warnings.append(f"Колонка «{_tidy(text)}» не похожа на группу и пропущена")
    for _, names in header:
        out.groups.extend(name for name in names if name not in out.groups)

    footnote = DEFAULT_TIME_RE.search(_sheet_text(grid, range(header_row + 1, grid.nrows)))
    usual_time = f"{int(footnote.group(1)):02d}:{footnote.group(2)}" if footnote else ""

    # Одни числа без месяца — только если месяца нет во всём первом экзамене:
    # иначе за дату сошла бы и аудитория «12».
    first = header_row + 1
    day_only = not _date_cells(grid, first + DATE_ROW, columns, False)

    while first < grid.nrows:
        on_row = _date_row(grid, first, columns, day_only)
        if on_row is None:
            break
        if on_row != first + DATE_ROW:
            out.warnings.append(f"Строка {on_row + 1}: даты не на обычном месте")
        for col, names in header:
            # строк предмета больше одной только при сдвиге
            subject = clean_subject(
                " ".join(
                    dict.fromkeys(
                        t for r in range(first, max(first + 1, on_row - 1)) if (t := grid.text(r, col))
                    )
                )
            )
            subject = WORD_BREAK_RE.sub("", subject)
            if not subject or FOOTNOTE_RE.match(subject):
                continue
            teacher = _tidy(grid.text(on_row - 1, col))
            room = _tidy(grid.text(on_row + 2, col))
            raw = _raw_date(grid.value(on_row, col))
            on_date = calendar.resolve(raw) if raw is not None else None
            date_text = _tidy(grid.text(on_row, col))
            if on_date is None:
                out.warnings.append(
                    f"{names[0]}, {subject}: дата «{date_text or 'пусто'}» не разобрана"
                )
            for name in names:
                out.exams.append(
                    ParsedExam(
                        group=name,
                        subject=subject,
                        teacher="" if FOOTNOTE_RE.match(teacher) else teacher,
                        room="" if FOOTNOTE_RE.match(room) else room,
                        on_date=on_date,
                        date_text=date_text[:32],
                        start_time=parse_time(grid.value(on_row + 1, col)) or usual_time,
                    )
                )
        first = on_row - DATE_ROW + ROWS_PER_EXAM
    return out


def parse_exam_workbook(path: str, today: date | None = None) -> ParsedExams:
    return parse_exam_grid(MergedGrid(open_sheet(path)), today)
