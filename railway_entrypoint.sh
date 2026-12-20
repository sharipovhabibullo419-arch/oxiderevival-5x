#!/usr/bin/env bash
# OxideRevival 5X — Railway (Docker) entrypoint.
# Один режим: survival_1x, внутренний порт 7778, слушает 0.0.0.0.
#
# Схема: код в образе, состояние на volume.
# Volume монтируется ПРЯМО в /app/01_SURVIVAL_1X_7778 (Railway → Settings → Volumes).
# Тогда пути server.py (00_SHARED_STATIC рядом, общая база и т.д.) работают как обычно,
# а мир / игроки / wipe.json остаются между перезапусками.
set -uo pipefail

APP="${APP_DIR:-/app}"
cd "$APP" || exit 1

MODE="${SERVER_MODE:-survival_1x}"
DIR="${MODE_DIR:-$APP/01_SURVIVAL_1X_7778}"
IMAGE_DIR="$APP/.image_mode"
PORT="${PORT:-7778}"

export PYTHONUNBUFFERED=1
export REVOKED_PAID_ACCESS=0            # Telegram-проходка отключена
export REVOKED_TELEGRAM_ENABLED=0       # бот на сервере не нужен
export REVOKED_BOT_BRIDGE_DB="$APP/telegram_bridge.sqlite3"
export REVOKED_PORT="$PORT"

echo "== OxideRevival 5X / Railway =="
echo "mode=$MODE  port=$PORT  dir=$DIR"

# --- секрет PlayFab только из переменных окружения (в git его быть не должно)
if [ -z "${PLAYFAB_SECRET_KEY:-}" ]; then
    if [ -f "$APP/playfab_secret.txt" ]; then
        export PLAYFAB_SECRET_KEY="$(cat "$APP/playfab_secret.txt")"
    else
        echo "WARN: PLAYFAB_SECRET_KEY не задан — статистика сервера в PlayFab не пойдёт"
    fi
fi
[ -f "$APP/telegram_grants.sqlite3" ] || echo "WARN: нет $APP/telegram_grants.sqlite3"

# --- состояние, которое НЕЛЬЗЯ перезаписывать кодом образа
STATE="players.json world_save.json world_save.json.bak structures.json identities.json
       wipe.json teams.json kit_cooldowns.json anticheat_spawn_reset.json bans.json
       roles.json donors.json skins_users.json tg_moderators.json privileges.json
       tg_shop.json server_rates.json wall_points.json lootbox.json spawns.json
       zones_override.json moderation_audit.jsonl names.json"

[ -d "$IMAGE_DIR" ] || IMAGE_DIR="$DIR"   # локальный запуск без Docker: образ = сам каталог
mkdir -p "$DIR"
if [ ! -f "$DIR/server.py" ]; then
    echo "volume пуст -> разворачиваю сервер из образа"
    cp -a "$IMAGE_DIR/." "$DIR/" 2>/dev/null
elif [ "$IMAGE_DIR" != "$DIR" ]; then
    echo "volume найден -> обновляю код, состояние сохраняю"
    for src in "$IMAGE_DIR"/*; do
        [ -e "$src" ] || continue
        name="$(basename "$src")"
        case " $(echo $STATE) " in
            *" $name "*) [ -e "$DIR/$name" ] && continue ;;
        esac
        cp -a "$src" "$DIR/$name"
    done
fi

if [ ! -s "$DIR/wipe.json" ]; then
    printf '{"id": %s, "seen": {}}\n' "$(date +%s)" > "$DIR/wipe.json"
fi
echo "состояние: world=$(stat -c%s "$DIR/world_save.json" 2>/dev/null || echo none)B players=$(stat -c%s "$DIR/players.json" 2>/dev/null || echo none)B"

# --- необязательная HTTP-страница статуса (для проверки деплоя, не для игры)
python3 "$APP/health.py" "127.0.0.1" "${HEALTH_PORT:-8080}" "$PORT" &

# --- игровой сервер, bind 0.0.0.0
exec python3 network_manager.py serve "$MODE"
