# Database backups

Takes a nightly backup of the TimescaleDB database, keeps the last 14 days on
the server, and can optionally copy each backup to a second place.

The local backup needs no account and no internet. The second copy is opt-in.

## Settings (`.env`)

| Setting | Default | Meaning |
|---|---|---|
| `BACKUP_DIR` | `/srv/tranquility/backups` | Folder on the server for backups |
| `BACKUP_KEEP_DAYS` | `14` | Delete backups older than this (`0` keeps all) |
| `BACKUP_COPY_TO` | unset | Optional second copy: a folder path or an rclone destination |
| `BACKUP_HEALTHCHECK_PING_URL` | unset | Optional Healthchecks.io URL, pinged on success |

## Install

```
sudo mkdir -p /srv/tranquility/backups
sudo chown "$USER": /srv/tranquility/backups
sudo cp config/systemd/tranquility-backup.service config/systemd/tranquility-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tranquility-backup.timer
```

The unit file assumes the project lives in `/opt/tranquility` and runs as
`grandparex`; change `User`, `Group` and the paths if yours differ.

Run a backup now and read the result:

```
sudo systemctl start tranquility-backup
journalctl -u tranquility-backup -n 20
```

## Second copy (optional)

Set `BACKUP_COPY_TO` to where the second copy should go. Leave it unset to
keep backups on the server only.

### USB drive, flash drive or second disk

Nothing extra to install. Make a folder on the drive and point at it:

```
mkdir /mnt/usb/tranquility
```

```
BACKUP_COPY_TO=/mnt/usb/tranquility
```

Use a folder on the drive, not the mount point itself. If the drive is
unplugged the folder is missing, so the backup reports a failure instead of
quietly writing to the main disk.

### Cloud storage or another machine

These go through [rclone](https://rclone.org/install/), a free tool that
supports most providers. Install it, set up a destination with
`rclone config`, and use its name:

```
BACKUP_COPY_TO=othermachine:backups
```

For Cloudflare R2, create a bucket and an R2 API token limited to it, add
this to `~/.config/rclone/rclone.conf`, and use `r2:your-bucket-name`:

```
[r2]
type = s3
provider = Cloudflare
access_key_id = YOUR_ACCESS_KEY_ID
secret_access_key = YOUR_SECRET_ACCESS_KEY
endpoint = https://YOUR_ACCOUNT_ID.r2.cloudflarestorage.com
acl = private
no_check_bucket = true
```

Use a folder or bucket that holds nothing else. Copies older than
`BACKUP_KEEP_DAYS` are deleted there too.

To encrypt backups before they leave the server, wrap the destination in an
rclone `crypt` remote and point `BACKUP_COPY_TO` at that instead. Keep
the crypt password somewhere safe: without it the copies cannot be read.

## Restore

A restore always goes into a new database, so it cannot overwrite the live one:

```
set -a; . ./.env; set +a
.venv/bin/python -m services.backup.restore /srv/tranquility/backups/tranquility-YYYYMMDD-HHMMSS.dump
```

This creates `tranquility_restore`. Check the data in it, then swap it in:

```
sudo systemctl stop tranquility-storage
docker stop tranquility-grafana
docker exec tranquility-timescaledb psql -U "$POSTGRES_USER" -d postgres \
  -c "ALTER DATABASE $POSTGRES_DB RENAME TO tranquility_old" \
  -c "ALTER DATABASE tranquility_restore RENAME TO $POSTGRES_DB"
docker start tranquility-grafana
sudo systemctl start tranquility-storage
```

Drop `tranquility_old` once you are happy. When restoring onto a new server,
create the database users (such as the Grafana read-only user) first, and use
the same TimescaleDB version the backup was taken with.
