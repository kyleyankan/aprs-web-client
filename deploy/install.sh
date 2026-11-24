#!/usr/bin/env bash
# One-time server install. Run it from anywhere:
#     sudo bash ~/aprs-web-client/deploy/install.sh
#
# Creates the data folders under $DATA_DIR, checks the port is free, builds
# the image, starts the database and then the app.
#
# Moving from another machine? Put a `pg_dump -Fc` file at
# deploy/migration/app_db.dump and/or saved map tiles in deploy/migration/tiles/
# before running this, and they are restored on the way.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP_DIR"
set -a
# shellcheck disable=SC1091
. ./.env
set +a
: "${DATA_DIR:?DATA_DIR must be set in .env}"
: "${WEB_PORT:?WEB_PORT must be set in .env}"
MIG="$APP_DIR/deploy/migration"
APP_UID=1000 # the web container runs as this user (see Dockerfile)

step() { printf '\n==> %s\n' "$*"; }

step "Data folders in $DATA_DIR"
mkdir -p "$DATA_DIR/pgdata" "$DATA_DIR/tiles"
chown "$APP_UID:$APP_UID" "$DATA_DIR/tiles"
ls -ld "$DATA_DIR" "$DATA_DIR"/*

step "Checking port $WEB_PORT is free"
if ss -ltnH "sport = :$WEB_PORT" | grep -q .; then
    echo "Port $WEB_PORT is already in use on this host. Pick another WEB_PORT in .env." >&2
    exit 1
fi
if docker ps -a --format '{{.Names}} {{.Ports}}' | grep -E ":$WEB_PORT->" ; then
    echo "A container is already configured for port $WEB_PORT. Pick another WEB_PORT in .env." >&2
    exit 1
fi
echo "Port $WEB_PORT is free."

step "Building the app image (a few minutes the first time)"
docker compose build

step "Starting the database"
docker compose up -d db
until docker compose exec -T db pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB" >/dev/null 2>&1; do
    sleep 2
done
echo "Database is ready."

if [ -f "$MIG/app_db.dump" ]; then
    step "Restoring the database"
    docker compose exec -T db pg_restore --clean --if-exists --no-owner \
        -U "$POSTGRES_USER" -d "$POSTGRES_DB" < "$MIG/app_db.dump"
    echo "Database restored."
fi
if [ -d "$MIG/tiles" ]; then
    step "Copying saved map tiles"
    cp -a "$MIG/tiles/." "$DATA_DIR/tiles/"
    chown -R "$APP_UID:$APP_UID" "$DATA_DIR/tiles"
    du -sh "$DATA_DIR/tiles"
fi

step "Starting the app on port $WEB_PORT"
docker compose up -d web
for _ in $(seq 1 60); do
    if curl -fsS "http://127.0.0.1:$WEB_PORT/api/status" >/tmp/aprs-status.json 2>/dev/null; then
        echo "App is up:"
        cat /tmp/aprs-status.json
        echo
        docker compose ps
        exit 0
    fi
    sleep 2
done
echo "The app did not answer on port $WEB_PORT. Recent logs:" >&2
docker compose logs --tail 50 web >&2
exit 1
