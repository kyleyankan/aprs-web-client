#!/usr/bin/env bash
# Update the running server after new code has been copied into this folder:
#     sudo bash ~/aprs-web-client/deploy/update.sh
#
# 1. Backs up the database to $DATA_DIR/backups/ (keeps the last 10).
# 2. Rebuilds the app image (retrying if Docker Hub can't be reached) and
#    restarts the web container. Database
#    migrations run automatically when it starts.
# 3. Waits until the app answers and prints its status.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP_DIR"
set -a
# shellcheck disable=SC1091
. ./.env
set +a
: "${DATA_DIR:?DATA_DIR must be set in .env}"
: "${WEB_PORT:?WEB_PORT must be set in .env}"

step() { printf '\n==> %s\n' "$*"; }

step "Backing up the database"
mkdir -p "$DATA_DIR/backups"
backup="$DATA_DIR/backups/app_db-$(date +%Y%m%d-%H%M%S).dump"
docker compose exec -T db pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc > "$backup"
chmod 600 "$backup"
ls -lh "$backup"
# Keep the 10 most recent backups.
ls -1t "$DATA_DIR"/backups/app_db-*.dump | tail -n +11 | xargs -r rm -f

step "Rebuilding the app image"
# The build looks the base image up on Docker Hub. If that lookup fails (a
# flaky connection), try again; the running app is untouched until it succeeds.
built=0
for attempt in $(seq 1 10); do
    if docker compose build web; then
        built=1
        break
    fi
    echo "Build attempt $attempt failed; retrying in 3 seconds..." >&2
    sleep 3
done
if [ "$built" != 1 ]; then
    echo "The image could not be built. The app is still running the previous version." >&2
    exit 1
fi

step "Restarting the app"
docker compose up -d web
# Start any optional service that is not running yet (such as the Simple map
# renderer), leaving the containers that already run as they are.
docker compose up -d --no-recreate

step "Waiting for the app on port $WEB_PORT"
for _ in $(seq 1 60); do
    if curl -fsS "http://127.0.0.1:$WEB_PORT/api/status" >/tmp/aprs-status.json 2>/dev/null; then
        echo "App is up:"
        cat /tmp/aprs-status.json
        echo
        docker compose ps
        docker compose logs --tail 15 web
        exit 0
    fi
    sleep 2
done
echo "The app did not answer on port $WEB_PORT. Recent logs:" >&2
docker compose logs --tail 60 web >&2
echo "To roll back the database: docker compose exec -T db pg_restore --clean --if-exists -U \"$POSTGRES_USER\" -d \"$POSTGRES_DB\" < $backup" >&2
exit 1
