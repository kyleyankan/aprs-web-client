# Running it on a server

The quick start in the README is already a complete install: the database lives in a Docker volume
and map tiles in the project's `tiles` folder. This page covers the things you'll want on a machine
that runs it all the time.

## Keeping it private

**The app has no login.** Anyone who can load the page can read your messages, change your settings
and transmit under your callsign.

- Run it on your home network only. Do not forward the port from your router.
- To reach it from outside, use a VPN (WireGuard, Tailscale or similar), or put it behind a reverse
  proxy that requires a password.
- If the machine has a public address, bind the port to a private interface or block it with a
  firewall.

## Keeping data in a folder you choose

By default the database is in a Docker volume. To keep the database and tiles in a plain folder
(easier to back up, or on a different disk), add these to `.env`:

```
COMPOSE_FILE=docker-compose.yml:docker-compose.server.yml
COMPOSE_PROJECT_NAME=aprs-web-client
DATA_DIR=/srv/aprs-web-client
```

`DATA_DIR` can be any folder. The database goes in `$DATA_DIR/pgdata` and tiles in `$DATA_DIR/tiles`.

Then run the install script once. It creates the folders, checks the port is free, builds the image
and starts everything:

```bash
sudo bash deploy/install.sh
```

Choose this before you have data you care about. Switching later means moving the database with a
backup and restore (below).

## Updating

Get the new version, then run the update script:

```bash
git pull
```

```bash
sudo bash deploy/update.sh
```

The script backs up the database to `$DATA_DIR/backups/` (keeping the last ten), rebuilds the image,
restarts the app and waits until it answers. If the build fails, the running version is left alone.
Database changes are applied automatically when the app starts.

`deploy/update.sh` needs `DATA_DIR` set. Without it, update by hand:

```bash
docker compose up -d --build
```

After an update, reload the page in your browser.

## Backups

Everything that matters is in the database (stations, messages, bulletins, objects, settings) and
the tiles folder.

Back up the database:

```bash
docker compose exec -T db pg_dump -U postgres -d app_db -Fc > aprs-backup.dump
```

Restore it (this replaces what is there):

```bash
docker compose exec -T db pg_restore --clean --if-exists --no-owner -U postgres -d app_db < aprs-backup.dump
```

Use your own `POSTGRES_USER` and `POSTGRES_DB` if you changed them. The tiles folder can simply be
copied.

## Moving to another machine

1. Back up the database on the old machine and copy the dump and the `tiles` folder across.
2. Stop the old copy, so two copies never transmit on the same TNC.
3. On the new machine, clone the repository and create `.env`.
4. With `DATA_DIR` set: put the dump at `deploy/migration/app_db.dump` and the tiles in
   `deploy/migration/tiles/`, then run `deploy/install.sh`. It restores both.
   Without `DATA_DIR`: start the app, then restore the dump with the command above.

## Starting on boot

Both containers are set to `restart: unless-stopped`, so they come back after a reboot as long as
Docker itself starts on boot (`sudo systemctl enable docker` on most Linux systems).

## Raspberry Pi notes

- Use a 64-bit OS. A Pi 4 or 5 with 2 GB or more is comfortable.
- The first build takes several minutes.
- Put the data on an SSD if you can; a database on an SD card wears it out.
- Direwolf can run on the same Pi; the default `TNC_HOST` reaches it.
