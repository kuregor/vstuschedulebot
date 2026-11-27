"""Проверка initData, которую Telegram передаёт в Mini App.

Telegram подписывает параметры запуска приложения:
    secret = HMAC_SHA256(key="WebAppData", msg=<токен бота>)
    hash   = HMAC_SHA256(key=secret, msg=<пары ключ=значение, отсортированы, через \\n>)

Без этой проверки любой мог бы открыть API от чужого имени, подставив
произвольный telegram_id.

Любой мусор на входе — это отказ в доступе (`InitDataError`), а не падение:
данные приходят из заголовка запроса, и подделать их может кто угодно.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl

MAX_AGE_SECONDS = 24 * 60 * 60
# Часы телефона и сервера расходятся на минуты; auth_date «из будущего»
# дальше этого допуска — подделка или сломанные часы, пускать нельзя.
MAX_FUTURE_SKEW_SECONDS = 5 * 60
# Telegram id помещается в bigint (users.telegram_id).
MAX_USER_ID = 2**63 - 1


class InitDataError(Exception):
    """Данные запуска не прошли проверку."""

    # Машинная причина отказа: клиент по ней решает, что делать дальше.
    reason = ""


class InitDataExpiredError(InitDataError):
    """Подпись верна, но данные запуска старше допустимого срока.

    Это не подделка: человек просто давно не закрывал приложение. Клиенту
    нужно отличить такой отказ от остальных (`reason == "expired"`), чтобы
    предложить перезапустить приложение, а не показывать «ошибку доступа».
    """

    reason = "expired"


def _parse_auth_date(raw: str | None) -> int:
    if raw is None or raw == "":
        raise InitDataError("нет времени запуска")
    try:
        auth_date = int(raw)
    except ValueError as exc:
        raise InitDataError("время запуска не число") from exc
    if auth_date <= 0:
        raise InitDataError("время запуска неверно")
    return auth_date


def parse_init_data(init_data: str, bot_token: str, max_age: int = MAX_AGE_SECONDS) -> dict:
    """Проверяет подпись и возвращает разобранные данные запуска."""
    if not init_data:
        raise InitDataError("нет данных запуска")
    if not bot_token:
        # С пустым токеном секрет известен всем, и подпись подделывается.
        raise InitDataError("токен бота не задан")

    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", "")
    if not received_hash:
        raise InitDataError("нет подписи")

    check_string = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    try:
        expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
        # Сравниваем байты: compare_digest(str, str) на не-ASCII бросает
        # TypeError, и подделка превращалась бы в ответ 500.
        same = hmac.compare_digest(expected.encode(), received_hash.encode())
    except UnicodeEncodeError as exc:  # лишние суррогаты в заголовке
        raise InitDataError("подпись не совпадает") from exc
    if not same:
        raise InitDataError("подпись не совпадает")

    # Подпись верна, значит поля прислал Telegram — но формат проверяем всё
    # равно: auth_date обязателен, без него срок годности не проверить.
    auth_date = _parse_auth_date(pairs.get("auth_date"))
    now = time.time()
    if max_age and now - auth_date > max_age:
        raise InitDataExpiredError("данные запуска устарели")
    if auth_date - now > MAX_FUTURE_SKEW_SECONDS:
        raise InitDataError("время запуска в будущем")

    user_raw = pairs.get("user")
    if user_raw:
        try:
            user = json.loads(user_raw)
        except (ValueError, RecursionError) as exc:
            raise InitDataError("не удалось разобрать данные пользователя") from exc
        if not isinstance(user, dict):
            raise InitDataError("данные пользователя не объект")
        pairs["user"] = user
    return pairs


def user_id_from_init_data(init_data: str, bot_token: str) -> int:
    data = parse_init_data(init_data, bot_token)
    user = data.get("user") or {}
    if not isinstance(user, dict):
        raise InitDataError("данные пользователя не объект")
    user_id = user.get("id")
    # Только настоящее целое: True == 1, а строку «1» Telegram не присылает.
    if isinstance(user_id, bool) or not isinstance(user_id, int) or not 0 < user_id <= MAX_USER_ID:
        raise InitDataError("в данных запуска нет пользователя")
    return user_id
