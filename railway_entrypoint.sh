#!/usr/bin/env bash
# Code comes from the image, state lives on the volume mounted at $DIR.
set -euo pipefail
APP="${APP_DIR:-/app}"
IMAGE="${IMAGE_DIR:-/image/05_PVP_7717}"
DIR="$APP/05_PVP_7717"
mkdir -p "$DIR/_data"

# Game state is seeded once and never overwritten by a redeploy.
STATE=" players.json world_save.json world_save.json.bak structures.json identities.json wipe.json
 teams.json kit_cooldowns.json anticheat_spawn_reset.json bans.json mutes.json names.json roles.json
 donors.json skins_users.json tg_moderators.json privileges.json tg_shop.json server_rates.json
 wall_points.json lootbox.json spawns.json zones_override.json moderation_audit.jsonl learned_hashes.json "
STATE=" $(echo $STATE) "
for src in "$IMAGE"/*; do
    name="$(basename "$src")"
    [[ "$STATE" == *" $name "* && -e "$DIR/$name" ]] && continue
    cp -a "$src" "$DIR/$name"
done

# Access DB: created empty on first start, kept on the volume.
DB="$DIR/_data/telegram_grants.sqlite3"
[ -s "$DB" ] || (cd "$DIR" && python3 -c 'import sys; from tg_store import TelegramStore; TelegramStore(sys.argv[1])' "$DB")
ln -sfn "$DB" "$APP/telegram_grants.sqlite3"

export REVOKED_BOT_BRIDGE_DB="$DIR/_data/telegram_bridge.sqlite3"
cd "$APP"
exec python3 network_manager.py serve pvp
