# Бот вместе со встроенным веб-сервером Mini App (webapp/ отдаётся из того же процесса).
#
# Тег закреплён до патча и выпуска Debian: «3.13-slim» сам переезжал бы на
# новую сборку Python и новый Debian при каждой пересборке без кэша. Обновлять
# руками — поднять номер патча (теги: hub.docker.com/_/python) и пересобрать.
# tzdata в slim-образе уже стоит, поэтому TZ ниже работает: «сегодня» в
# расписании и время напоминаний считаются по Москве, а не по UTC.
FROM python:3.13.16-slim-trixie

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Europe/Moscow

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# bot/webapp/server.py ищет статику в <корень проекта>/webapp — сохраняем раскладку.
COPY bot/ ./bot/
COPY webapp/ ./webapp/
COPY scripts/ ./scripts/

# Сжатые копии статики: aiohttp сам отдаёт app.js.gz вместо app.js, когда
# клиент понимает gzip. Мост Telegram худеет со 116 КБ до 18 — через узкий
# прокси Telegram Desktop это разница между «открылось» и вечной загрузкой.
# Делается только в образе: рядом с исходниками .gz быстро устарел бы.
RUN cd webapp && for f in *.js *.css; do gzip -9 -k -f "$f"; done

# Бот работает не от root. Всё в /app принадлежит root и пользователю доступно
# только на чтение — боту больше и не нужно: статика и .gz готовы выше,
# скачанные книги расписаний пишутся через tempfile в /tmp, а /state/url
# туннель создаёт с правами 644. Домашний каталог не нужен.
RUN useradd --system --uid 10001 --user-group --no-log-init \
        --home-dir /nonexistent --shell /usr/sbin/nologin app
USER app

CMD ["python", "-m", "bot.main"]
