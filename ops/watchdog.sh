#!/bin/bash
# Balashiha bot watchdog — runs on tensey_hostkey via cron every 5 min.
# Detects the failure classes the 2026-12-14 outage exposed:
#   1. worker alive but stuck in a dirty error loop   -> heartbeat stale
#   2. webhook alive but nothing processed            -> inbox pending grows
#   3. app container dead / unroutable                -> HTTP probe fails
#   4. any stack container down                       -> docker ps check
# Alerts go to the admin Telegram with dedup + recovery notice.
# Deployed by ops/deploy-watchdog.sh; config in /etc/balashiha-watchdog.env

set -u

ENV_FILE=/etc/balashiha-watchdog.env
[ -f "$ENV_FILE" ] && . "$ENV_FILE"

: "${TG_TOKEN:?missing TG_TOKEN in $ENV_FILE}"
: "${TG_CHAT:?missing TG_CHAT in $ENV_FILE}"
: "${PG_CONTAINER:=$(docker ps --format '{{.Names}}' | grep '^postgres-mbix28' | head -1)}"
: "${APP_CONTAINER:=$(docker ps --format '{{.Names}}' | grep '^app-mbix28' | head -1)}"
: "${WORKER_CONTAINER:=$(docker ps --format '{{.Names}}' | grep '^worker-mbix28' | head -1)}"
: "${HEARTBEAT_MAX_AGE_MIN:=5}"
: "${PENDING_ALERT_THRESHOLD:=5}"
: "${STATE_FILE:=/tmp/balashiha-watchdog.state}"

send_tg() {
    curl -s --max-time 15 -X POST "https://api.telegram.org/bot${TG_TOKEN}/sendMessage" \
        --data-urlencode "chat_id=${TG_CHAT}" \
        --data-urlencode "text=$1" >/dev/null 2>&1
}

psql_q() {
    docker exec "$PG_CONTAINER" sh -c "psql -U \$POSTGRES_USER -d \$POSTGRES_DB -tA -c \"$1\"" 2>/dev/null
}

problems=""

# --- 1. containers alive ---
for c in "$PG_CONTAINER" "$APP_CONTAINER" "$WORKER_CONTAINER"; do
    if [ -z "$c" ]; then
        problems="${problems}\n• контейнер не найден (ожидался postgres/app/worker-mbix28*)"
        continue
    fi
    state=$(docker inspect -f '{{.State.Status}}' "$c" 2>/dev/null || echo missing)
    [ "$state" = "running" ] || problems="${problems}\n• контейнер $c: статус $state"
done

# deep checks only when core containers are up
if [ -n "$PG_CONTAINER" ] && [ "$(docker inspect -f '{{.State.Status}}' "$PG_CONTAINER" 2>/dev/null)" = "running" ]; then

    # --- 2. heartbeat freshness (dirty-loop detector) ---
    hb=$(psql_q "SELECT value FROM settings WHERE key='worker_heartbeat'")
    if [ -z "$hb" ]; then
        problems="${problems}\n• heartbeat воркера отсутствует в БД"
    else
        hb_epoch=$(date -u -j -f "%Y-%m-%dT%H:%M:%S" "${hb%%.*}" "+%s" 2>/dev/null || date -u -d "${hb}" "+%s" 2>/dev/null || echo 0)
        now_epoch=$(date -u "+%s")
        age_min=$(( (now_epoch - hb_epoch) / 60 ))
        [ "$age_min" -gt "$HEARTBEAT_MAX_AGE_MIN" ] && \
            problems="${problems}\n• heartbeat воркера устарел: ${age_min} мин (норма ≤${HEARTBEAT_MAX_AGE_MIN}). Классический признак грязного цикла ошибок: процесс жив, но падает каждый тик"
    fi

    # --- 3. inbox pending growth ---
    pending=$(psql_q "SELECT count(*) FROM inbox_events WHERE processed_at IS NULL")
    pending=${pending:-0}
    if [ "$pending" -ge "$PENDING_ALERT_THRESHOLD" ]; then
        err=$(psql_q "SELECT substring(last_error from 1 for 200) FROM inbox_events WHERE last_error IS NOT NULL ORDER BY received_at DESC LIMIT 1")
        problems="${problems}\n• inbox: ${pending} необработанных апдейтов. Последняя ошибка: ${err:-нет}"
    fi
fi

# --- 4. app HTTP probe ---
http_code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 10 "https://bal.tensey.ru/admin/login" || echo 000)
case "$http_code" in
    200|303|301|302) ;;
    *) problems="${problems}\n• https://bal.tensey.ru/admin/login отвечает HTTP $http_code" ;;
esac

# --- dedup + recovery ---
if [ -n "$problems" ]; then
    fp=$(printf '%s' "$problems" | md5 -q 2>/dev/null || printf '%s' "$problems" | md5sum | cut -d' ' -f1)
    last_fp=""
    last_ts=0
    [ -f "$STATE_FILE" ] && . "$STATE_FILE" 2>/dev/null
    now=$(date -u "+%s")
    # re-alert same fingerprint at most every 2h
    if [ "$fp" != "${last_fp:-}" ] || [ $((now - ${last_ts:-0})) -gt 7200 ]; then
        send_tg "🔴 Бот Балашиха: проблема
$(printf '%b' "$problems")

Хост: tensey (185.149.146.115), $(date -u '+%Y-%m-%d %H:%M') UTC"
        printf 'last_fp=%q\nlast_ts=%s\n' "$fp" "$now" > "$STATE_FILE"
    fi
else
    # recovery notice once
    if [ -f "$STATE_FILE" ]; then
        send_tg "✅ Бот Балашиха: всё восстановилось, проверки зелёные. $(date -u '+%Y-%m-%d %H:%M') UTC"
        rm -f "$STATE_FILE"
    fi
fi
