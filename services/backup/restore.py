import re
import subprocess
import sys

from services.backup.main import DB_CONTAINER, BackupError, run, setting

# Restores always go into a new database, so a restore can never
# overwrite the live one by accident.
DEFAULT_TARGET = "tranquility_restore"


def psql(user, database, sql):
    result = run(
        ["docker", "exec", DB_CONTAINER, "psql", "-U", user, "-d", database,
         "-v", "ON_ERROR_STOP=1", "-tA", "-c", sql],
        stdout=subprocess.PIPE,
    )
    return result.stdout.decode("utf-8").strip()


def restore(backup_file, target):
    user = setting("POSTGRES_USER")
    if user is None:
        raise BackupError("POSTGRES_USER is not set")

    if not re.fullmatch(r"[a-z_][a-z0-9_]*", target):
        raise BackupError("Database name may only use a-z, 0-9 and _")

    exists = psql(user, "postgres", f"SELECT 1 FROM pg_database WHERE datname = '{target}'")
    if exists:
        raise BackupError(f"Database '{target}' already exists; pick another name")

    psql(user, "postgres", f"CREATE DATABASE {target}")

    # TimescaleDB needs to be told a restore is happening
    psql(user, target, "CREATE EXTENSION IF NOT EXISTS timescaledb")
    psql(user, target, "SELECT timescaledb_pre_restore()")

    try:
        with open(backup_file, "rb") as file:
            run(
                ["docker", "exec", "-i", DB_CONTAINER, "pg_restore",
                 "-U", user, "-d", target, "--exit-on-error"],
                stdin=file,
                stdout=subprocess.DEVNULL,
            )
        psql(user, target, "SELECT timescaledb_post_restore()")
    except (BackupError, OSError):
        # Remove the half-filled database this run created, then report
        try:
            psql(user, "postgres", f"DROP DATABASE IF EXISTS {target} WITH (FORCE)")
        except BackupError:
            pass
        raise

    return psql(user, target, "SELECT count(*) FROM measurements")


def main():
    if len(sys.argv) not in (2, 3):
        print("Usage: python -m services.backup.restore <backup file> [new database name]")
        return 2

    backup_file = sys.argv[1]
    target = sys.argv[2] if len(sys.argv) == 3 else DEFAULT_TARGET

    try:
        rows = restore(backup_file, target)
    except (BackupError, OSError) as error:
        print(f"[Restore] FAILED: {error}")
        return 1

    print(f"[Restore] Restored into database '{target}' ({rows} measurements)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
