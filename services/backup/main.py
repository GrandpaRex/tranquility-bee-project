import os
import shutil
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Backup files look like tranquility-20261230-030000.dump (time in UTC)
FILE_PREFIX = "tranquility-"
FILE_SUFFIX = ".dump"
FILE_PATTERN = FILE_PREFIX + "*" + FILE_SUFFIX
STAMP_FORMAT = "%Y%m%d-%H%M%S"


def setting(name, default=None):
    # Treat a blank line in .env the same as a missing one
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip()


DB_CONTAINER = setting("BACKUP_DB_CONTAINER", "tranquility-timescaledb")
BACKUP_DIR = Path(setting("BACKUP_DIR", "/srv/tranquility/backups"))
# Backups older than this are deleted. 0 keeps everything.
KEEP_DAYS = int(setting("BACKUP_KEEP_DAYS", "14"))
# Optional second copy. A folder path (USB drive, second disk) is copied to
# directly; anything else is treated as an rclone destination such as r2:bucket
COPY_TO = setting("BACKUP_COPY_TO")
# Optional: URL of an outside monitor (Healthchecks.io) pinged after a good backup
PING_URL = setting("BACKUP_HEALTHCHECK_PING_URL")


class BackupError(Exception):
    pass


def run(command, **options):
    # Run a program and turn any failure into a readable BackupError
    try:
        result = subprocess.run(command, stderr=subprocess.PIPE, **options)
    except FileNotFoundError:
        raise BackupError(f"'{command[0]}' is not installed or not on the PATH")

    if result.returncode != 0:
        details = result.stderr.decode("utf-8", errors="replace").strip()
        raise BackupError(f"'{' '.join(command[:4])} ...' failed: {details[-500:]}")

    return result


def dump_database(now):
    user = setting("POSTGRES_USER")
    database = setting("POSTGRES_DB")
    if user is None or database is None:
        raise BackupError("POSTGRES_USER or POSTGRES_DB is not set")

    try:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise BackupError(f"Cannot create backup folder {BACKUP_DIR}: {error}")

    final_file = BACKUP_DIR / (FILE_PREFIX + now.strftime(STAMP_FORMAT) + FILE_SUFFIX)
    temp_file = final_file.with_name(final_file.name + ".tmp")

    try:
        # pg_dump runs inside the database container, so its version always matches
        with open(temp_file, "wb") as file:
            run(
                ["docker", "exec", DB_CONTAINER, "pg_dump",
                 "-U", user, "-d", database, "--format=custom"],
                stdout=file,
            )

        if temp_file.stat().st_size == 0:
            raise BackupError("pg_dump produced an empty file")

        # Ask pg_restore to read the file back, to catch a damaged backup now
        with open(temp_file, "rb") as file:
            run(
                ["docker", "exec", "-i", DB_CONTAINER, "pg_restore", "--list"],
                stdin=file,
                stdout=subprocess.DEVNULL,
            )

        # Only a complete, checked backup gets the final name
        os.replace(temp_file, final_file)
    except (BackupError, OSError) as error:
        temp_file.unlink(missing_ok=True)
        if isinstance(error, BackupError):
            raise
        raise BackupError(f"Cannot write backup in {BACKUP_DIR}: {error}")

    return final_file


def backup_time(path):
    # Read the time back out of a backup file name; None if it is not ours
    stamp = path.name[len(FILE_PREFIX):-len(FILE_SUFFIX)]
    try:
        return datetime.strptime(stamp, STAMP_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def prune_folder(folder, now):
    if KEEP_DAYS <= 0:
        return 0

    cutoff = now - timedelta(days=KEEP_DAYS)
    removed = 0

    for path in folder.glob(FILE_PATTERN):
        taken_at = backup_time(path)
        if taken_at is not None and taken_at < cutoff:
            path.unlink()
            removed += 1

    return removed


def copy_to_folder(folder, now):
    # The folder must already exist. If it lives on a USB drive that is not
    # plugged in, this fails loudly instead of quietly filling the main disk.
    if not folder.is_dir():
        raise BackupError(
            f"Second copy folder {folder} not found. Is the drive plugged in and mounted?"
        )

    try:
        for source in sorted(BACKUP_DIR.glob(FILE_PATTERN)):
            target = folder / source.name
            if target.exists() and target.stat().st_size == source.stat().st_size:
                continue

            # Copy under a temporary name so a half-written file is never kept
            temp_file = target.with_name(target.name + ".tmp")
            shutil.copyfile(source, temp_file)
            os.replace(temp_file, target)

        prune_folder(folder, now)
    except OSError as error:
        raise BackupError(f"Cannot copy backups to {folder}: {error}")


def copy_with_rclone():
    # copy never deletes at the destination, so a wiped local folder is harmless
    run(["rclone", "copy", str(BACKUP_DIR), COPY_TO, "--include", FILE_PATTERN])

    if KEEP_DAYS > 0:
        run(["rclone", "delete", COPY_TO,
             "--include", FILE_PATTERN, "--min-age", f"{KEEP_DAYS}d"])


def make_second_copy(now):
    if Path(COPY_TO).is_absolute():
        copy_to_folder(Path(COPY_TO), now)
    else:
        copy_with_rclone()


def send_heartbeat():
    if PING_URL is None:
        return

    try:
        with urllib.request.urlopen(PING_URL, timeout=10):
            pass
    except OSError as error:
        print(f"[Heartbeat] Ping failed: {error!r}")


def main():
    now = datetime.now(timezone.utc)

    try:
        backup_file = dump_database(now)
        size_kb = backup_file.stat().st_size / 1024
        print(f"[Backup] Wrote {backup_file} ({size_kb:.0f} KB)")

        # Old backups are only removed after a new one is safely in place
        removed = prune_folder(BACKUP_DIR, now)
        if removed:
            print(f"[Backup] Removed {removed} backup(s) older than {KEEP_DAYS} days")

        if COPY_TO is not None:
            make_second_copy(now)
            print(f"[Backup] Second copy saved to {COPY_TO}")
    except BackupError as error:
        print(f"[Backup] FAILED: {error}")
        return 1

    send_heartbeat()
    return 0


if __name__ == "__main__":
    sys.exit(main())
