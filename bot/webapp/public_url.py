"""Публичный адрес Mini App.

Два источника, в порядке старшинства:

1. ``WEBAPP_URL`` из .env — постоянный адрес (свой домен за Cloudflare Tunnel
   или сервер с HTTPS). Задан явно, значит именно его и надо показывать.
2. Файл, который публикует контейнер туннеля localhost.run. Адрес быстрого
   туннеля меняется при каждом переподключении, поэтому из .env его брать
   нельзя: значение читается при импорте и устаревает молча. Контейнер пишет
   актуальный адрес на общий том, а бот читает его на каждое построение кнопки.

Ни того ни другого нет — адреса нет, бот работает текстовыми экранами.

Telegram принимает в кнопке web_app только https: с любым другим адресом
send_message падает целиком, и человек не получает даже текста. Поэтому
адрес не на https отбрасывается, а не отдаётся дальше.
"""
from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import urlsplit

from ..config import settings

log = logging.getLogger(__name__)

# Адреса, о которых уже предупредили: current() зовут каждые 5 секунд,
# и одно и то же предупреждение забило бы лог.
_warned: set[str] = set()


def _is_https(url: str) -> bool:
    if any(ch.isspace() for ch in url):
        return False
    parts = urlsplit(url)
    return parts.scheme == "https" and bool(parts.netloc)


def _warn_once(url: str, why: str) -> None:
    if url not in _warned:
        _warned.add(url)
        log.warning("Адрес приложения %r отброшен: %s", url, why)


def current() -> str:
    """Актуальный https-адрес приложения. Пустая строка — адреса нет."""
    fixed = settings.webapp_url.strip()
    if fixed:
        if _is_https(fixed):
            return fixed
        # Постоянный адрес негоден — пробуем адрес туннеля, а не остаёмся
        # совсем без кнопки.
        _warn_once(fixed, "WEBAPP_URL должен быть https-адресом")
    if settings.webapp_url_file:
        try:
            published = Path(settings.webapp_url_file).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            # нет файла, нет доступа или туннель пишет в нём не текст
            return ""
        if _is_https(published):
            return published
    return ""
