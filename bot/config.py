"""Конфигурация бота: всё читается из переменных окружения (.env)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date

try:  # .env необязателен, но с ним удобнее
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass

# Семестр длиннее этого — опечатка в годе: по его дням каждый запрос
# к расписанию строит календарь и считает учебные дни.
MAX_SEMESTER_DAYS = 400


class ConfigError(ValueError):
    """Переменная окружения задана неверно; в тексте — какая и что не так."""


def _env_int(name: str, default: int, minimum: int | None = None, maximum: int | None = None) -> int:
    raw = os.getenv(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name}={raw!r}: нужно целое число") from None
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name}={value}: не меньше {minimum}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{name}={value}: не больше {maximum}")
    return value


def _check_semester(start: str, end: str) -> None:
    """Границы семестра: ГГГГ-ММ-ДД, начало не позже конца, срок разумный."""
    parsed: dict[str, date] = {}
    for name, raw in (("SEMESTER_START", start), ("SEMESTER_END", end)):
        try:
            parsed[name] = date.fromisoformat(raw)
        except ValueError:
            raise ConfigError(f"{name}={raw!r}: нужна дата в формате ГГГГ-ММ-ДД") from None
    if parsed["SEMESTER_START"] > parsed["SEMESTER_END"]:
        raise ConfigError(
            f"SEMESTER_START={start} позже SEMESTER_END={end}: семестр заканчивается раньше, чем начинается"
        )
    if (parsed["SEMESTER_END"] - parsed["SEMESTER_START"]).days > MAX_SEMESTER_DAYS:
        raise ConfigError(
            f"между SEMESTER_START={start} и SEMESTER_END={end} больше {MAX_SEMESTER_DAYS} дней: "
            "проверьте год"
        )


@dataclass(frozen=True)
class Settings:
    bot_token: str = field(default_factory=lambda: os.getenv("BOT_TOKEN", ""))
    database_url: str = field(
        default_factory=lambda: os.getenv(
            "DATABASE_URL",
            "postgresql+asyncpg://schedule:schedule@localhost:5432/schedule",
        )
    )
    # Как часто перекачивать выбранные в настройках расписания с сайта ВолгГТУ.
    refresh_hours: int = field(
        default_factory=lambda: max(1, _env_int("SCHEDULE_REFRESH_HOURS", 6))
    )
    # Границы семестра для расчёта конкретных дат занятий.
    semester_year: int = field(default_factory=lambda: _env_int("SEMESTER_YEAR", 2026))
    semester_start: str = field(
        default_factory=lambda: os.getenv("SEMESTER_START", "2026-09-01").strip()
    )
    semester_end: str = field(
        default_factory=lambda: os.getenv("SEMESTER_END", "2026-12-29").strip()
    )

    # Mini App: публичный https-адрес (его Telegram открывает внутри себя)
    # и локальный сокет, который слушает встроенный веб-сервер.
    # WEBAPP_URL — постоянный адрес (домен). Задан — он и используется.
    webapp_url: str = field(default_factory=lambda: os.getenv("WEBAPP_URL", ""))
    # Файл, куда контейнер туннеля localhost.run пишет актуальный адрес.
    # Читается только когда WEBAPP_URL пуст: адрес быстрого туннеля меняется
    # при каждом переподключении, а из .env он читался бы один раз при импорте.
    webapp_url_file: str = field(
        default_factory=lambda: os.getenv("WEBAPP_URL_FILE", "/state/url")
    )
    webapp_host: str = field(default_factory=lambda: os.getenv("WEBAPP_HOST", "0.0.0.0"))
    webapp_port: int = field(
        default_factory=lambda: _env_int("WEBAPP_PORT", 8080, minimum=1, maximum=65535)
    )
    # Открывать приложение без подписи Telegram (для отладки в браузере).
    webapp_allow_insecure: bool = field(
        default_factory=lambda: os.getenv("WEBAPP_ALLOW_INSECURE", "0") == "1"
    )

    def __post_init__(self) -> None:
        # Проверяем один раз при сборке: кривая дата иначе роняла бы каждый
        # запрос к расписанию ответом 500, а не бота при старте.
        _check_semester(self.semester_start, self.semester_end)


def load_settings() -> Settings:
    return Settings()


settings = load_settings()
