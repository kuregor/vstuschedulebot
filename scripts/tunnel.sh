#!/bin/sh
# SSH-реверс до localhost.run + публикация выданного адреса.
#
# С зарегистрированным ключом (https://admin.localhost.run/) поддомен
# держится между переподключениями, пока жив контейнер. Без ключа скрипт
# работает анонимно, со случайным поддоменом на каждое соединение. Адрес в
# любом случае публикуется в общий том, откуда его читает бот и сам
# переставляет кнопки приложения.
#
# Против двух бед бесплатного localhost.run здесь приняты меры:
#
# * Сессию без трафика он рвёт примерно через полчаса («tunnel inactivity
#   timeout»). Поэтому скрипт раз в PING_EVERY секунд сам стучится в
#   опубликованный адрес: запрос проходит через их край и туннель и
#   считается трафиком.
# * Переподключение с ключом иногда получает адрес только через 2–4 минуты
#   (28.09.2026: 2 мин 13 с и 3 мин 44 с), и всё это время по адресу
#   приложения «no tunnel here». Поэтому попытка, не получившая адрес за
#   KEY_WAIT секунд, обрывается, и следующая идёт без ключа: адрес станет
#   другим, но бот переведёт на него кнопки сам. Следующее переподключение
#   снова пробует ключ.
set -u

STATE_FILE="${STATE_FILE:-/state/url}"
TARGET="${TARGET:-bot:7070}"
KEY_SRC="${KEY_SRC:-/key}"
KEY="/tmp/lhr_key"
# Сколько ждать адрес от сессии с ключом и без него, в секундах.
KEY_WAIT="${KEY_WAIT:-40}"
ANON_WAIT="${ANON_WAIT:-90}"
# Как часто стучаться в свой адрес, в секундах.
PING_EVERY="${PING_EVERY:-300}"
# Адрес, выданный текущей сессией. По нему сторож видит, что ждать нечего.
SESSION_URL="/tmp/session_url"

# Хост-ключи localhost.run, закреплённые заранее. С accept-new первый ключ
# принимался вслепую при каждом пересоздании контейнера (known_hosts живёт в
# нём же), и подменённый сервер получил бы весь трафик приложения.
# Сняты 04.10.2026 (сервер отвечал SSH-2.0-russh_0.63.3), отпечатки:
#   ED25519 SHA256:pG6qrBxubYfWa1Zadu/V0NUgjEDiBds/7e2xzte/QNM
#   RSA     SHA256:FV8IMJ4IYjYUTnd6on7PqbRjaZf4c1EhhEBgeUdE94I
# Опубликованных отпечатков у localhost.run нет — эти сняты ssh-keyscan с
# хоста. Если сервис сменит ключ, ssh будет падать с «Host key verification
# failed», а в логе появится подсказка. Тогда:
#   ssh-keyscan -t ed25519,rsa localhost.run
# (из Git Bash на хосте или в контейнере; в alpine он может быть отдельным
# пакетом: apk add openssh-keyscan), убедиться, что смена настоящая (тот же отпечаток из другой сети, например
# с телефона через мобильный интернет: ... | ssh-keygen -lf -), заменить
# строки PINNED_HOST_KEYS и пересоздать контейнер tunnel. Временно обойтись
# без проверки — LHR_HOST_KEYS= (пусто) в environment контейнера: тогда
# снова accept-new.
PINNED_HOST_KEYS='localhost.run ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAILVqOuSMnyeGDVO1lG6EaG5In/dXABCchhmHKkuRU2s9
localhost.run ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQC3lJnhW1oCXuAYV9IBdcJA+Vx7AHL5S/ZQvV2fhceOAPgO2kNQZla6xvUwoE4iw8lYu3zoE1KtieCU9yInWOVI6W/wFaT/ETH1tn55T2FVsK/zaxPiHZVJGLPPdEEid0vS2p1JDfc9onZ0pNSHLl1QusIOeMUyZ2bUMMLLgw46KOT9S3s/LmxgoJ3PocVUn5rVXz/Dng7Y8jYNe4IFrZOAUsi7hNBa+OYja6ceefpDvNDEJ1BdhbYfGolBdNA7f+FNl0kfaWru4Cblr843wBe2ckO/sNqgeAMXO/qH+SSgQxUXF2AgAw+TGp3yCIyYoOPvOgvcPsQziJLmDbUuQpnH'
# без двоеточия: заданная, но пустая переменная отключает закрепление
LHR_HOST_KEYS="${LHR_HOST_KEYS-$PINNED_HOST_KEYS}"
KNOWN_HOSTS="/tmp/lhr_known_hosts"
if [ -n "$LHR_HOST_KEYS" ]; then
    printf '%s\n' "$LHR_HOST_KEYS" > "$KNOWN_HOSTS"
    HOST_CHECK="yes"
else
    : > "$KNOWN_HOSTS"
    HOST_CHECK="accept-new"
    echo "[tunnel] хост-ключ localhost.run не закреплён: принимаю первый попавшийся"
fi
OPTS="-o StrictHostKeyChecking=$HOST_CHECK -o UserKnownHostsFile=$KNOWN_HOSTS \
-o ConnectTimeout=20 -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
-o ExitOnForwardFailure=yes"

# ssh в голом alpine нет, ставится при каждом старте контейнера. Без сети apk
# падает, и раньше скрипт шёл дальше без ssh, крутя «адреса нет» вечно.
# ssl_client нужен wget'у из busybox для https — в базовом образе он есть,
# но проверить дешевле, чем потом гадать, почему пинг не проходит.
until command -v ssh >/dev/null 2>&1 && [ -x /usr/bin/ssl_client ]; do
    if ! err=$(apk add --no-cache openssh-client ssl_client 2>&1); then
        echo "[tunnel] apk не поставил openssh-client: $(printf '%s' "$err" | tail -1)"
    elif command -v ssh >/dev/null 2>&1 && [ -x /usr/bin/ssl_client ]; then
        break
    else
        # apk отчитался об успехе, а нужного так и нет — без паузы цикл
        # молотил бы apk вхолостую
        echo "[tunnel] apk закончил без ошибок, но ssh или ssl_client не появились"
    fi
    echo "[tunnel] повтор через 15с"
    sleep 15
done

# Ключ приходит бинд-монтом с Windows и получает права 0777 — ssh такой
# отвергает («permissions are too open»). Права на самом монте не меняются,
# поэтому работаем с копией.
if [ -f "$KEY_SRC" ]; then
    cp "$KEY_SRC" "$KEY"
    chmod 600 "$KEY"
    HAVE_KEY=1
    echo "[tunnel] ключ найден: поддомен держится между переподключениями"
else
    HAVE_KEY=""
    echo "[tunnel] ключа нет: анонимный туннель, поддомен будет меняться"
    # Docker, не найдя файла для бинд-монта, создаёт на его месте каталог.
    # Работе без ключа он не мешает, но положить ключ поверх не выйдет.
    [ -d "$KEY_SRC" ] && echo "[tunnel] на месте ключа каталог (secrets/lhr_ed25519 не было при старте): удалите его, положите файл ключа и пересоздайте контейнер"
fi

# Читает вывод ssh: печатает его в лог контейнера и публикует выданный адрес.
read_session() {
    while IFS= read -r line; do
        printf '%s\n' "$line"
        case "$line" in
            *"Host key verification failed"*|*"REMOTE HOST IDENTIFICATION HAS CHANGED"*)
                echo "[tunnel] хост-ключ localhost.run не совпал с закреплённым — см. LHR_HOST_KEYS в scripts/tunnel.sh"
                continue ;;
            # адрес берём только из строки выдачи
            # «xxxx.lhr.life tunneled with tls termination, https://xxxx.lhr.life»:
            # в баннере и подсказках сервера бывают и другие ссылки
            *"tunneled with"*) ;;
            *) continue ;;
        esac
        url=$(printf '%s' "$line" | grep -oE 'https://[a-z0-9.-]+\.lhr\.life' | head -1)
        [ -n "$url" ] || continue
        printf '%s' "$url" > "$SESSION_URL"
        [ "$url" = "$(cat "$STATE_FILE" 2>/dev/null)" ] && continue
        # пишем через временный файл: пустой /state/url означал бы для бота
        # "адреса нет" и вернул бы текстовые экраны вместо приложения.
        # 644 явно: бот работает не от root и читает файл как «прочие»
        printf '%s' "$url" > "${STATE_FILE}.tmp" && chmod 644 "${STATE_FILE}.tmp" \
            && mv "${STATE_FILE}.tmp" "$STATE_FILE"
        echo "[tunnel] адрес опубликован: $url"
    done
}

# Обрывает сессию, если адрес не пришёл за $1 секунд; $2 — чем её найти в ps.
watchdog() {
    sleep "$1"
    [ -s "$SESSION_URL" ] && return
    echo "[tunnel] адрес не выдан за $1 с — обрываю попытку"
    pkill -f "$2"
}

# Стучится в опубликованный адрес, чтобы localhost.run не счёл туннель
# простаивающим. Пока туннель лежит, запрос просто не пройдёт — но об этом
# пишем в лог, иначе неработающий пинг (нет https у wget, сертификат) годами
# выглядел бы как работающий. Пишем только смену состояния, не каждый промах.
# Сертификат не проверяем: от ответа нужно лишь то, что запрос прошёл через
# край localhost.run, а перехват TLS антивирусом или прокси не должен ронять
# пинг.
keep_alive() {
    ping_ok=1
    while true; do
        sleep "$PING_EVERY"
        url=$(cat "$STATE_FILE" 2>/dev/null)
        [ -n "$url" ] || continue
        if err=$(wget -q -T 10 --no-check-certificate -O /dev/null "$url/api/health" 2>&1); then
            [ -n "$ping_ok" ] || echo "[tunnel] пинг $url снова проходит"
            ping_ok=1
        else
            [ -n "$ping_ok" ] && echo "[tunnel] пинг $url не прошёл: ${err:-нет ответа}"
            ping_ok=""
        fi
    done
}
keep_alive &

keyed="$HAVE_KEY"
while true; do
    rm -f "$SESSION_URL"
    if [ -n "$keyed" ]; then
        watchdog "$KEY_WAIT" "IdentitiesOnly=yes" &
        guard=$!
        # shellcheck disable=SC2086
        ssh -i "$KEY" -o IdentitiesOnly=yes $OPTS -R "80:${TARGET}" localhost.run 2>&1 | read_session
    else
        watchdog "$ANON_WAIT" "nokey@localhost.run" &
        guard=$!
        # shellcheck disable=SC2086
        ssh $OPTS -R "80:${TARGET}" nokey@localhost.run 2>&1 | read_session
    fi
    kill "$guard" 2>/dev/null

    if [ -s "$SESSION_URL" ]; then
        # сессия работала — в следующий раз снова с ключом, если он есть
        keyed="$HAVE_KEY"
        echo "[tunnel] соединение закрыто, переподключаюсь через 5с"
        sleep 5
    elif [ -n "$keyed" ]; then
        # с ключом адреса не дождались — сразу пробуем без ключа
        keyed=""
        echo "[tunnel] пробую без ключа"
    else
        keyed="$HAVE_KEY"
        echo "[tunnel] адреса нет и без ключа, повтор через 5с"
        sleep 5
    fi
done
