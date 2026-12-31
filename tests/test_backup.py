from datetime import datetime, timedelta, timezone

import pytest

from services.backup import main as backup

NOW = datetime(2026, 12, 30, 9, 0, 0, tzinfo=timezone.utc)


def make_backup(folder, days_old):
    taken_at = NOW - timedelta(days=days_old)
    path = folder / f"tranquility-{taken_at.strftime(backup.STAMP_FORMAT)}.dump"
    path.write_bytes(b"backup data")
    return path


@pytest.fixture
def backup_dir(tmp_path, monkeypatch):
    folder = tmp_path / "backups"
    folder.mkdir()
    monkeypatch.setattr(backup, "BACKUP_DIR", folder)
    monkeypatch.setattr(backup, "KEEP_DAYS", 14)
    monkeypatch.setattr(backup, "COPY_TO", None)
    return folder


def test_backup_time_reads_the_time_from_the_file_name(tmp_path):
    path = tmp_path / "tranquility-20261230-030000.dump"

    assert backup.backup_time(path) == datetime(2026, 12, 30, 3, 0, 0, tzinfo=timezone.utc)


def test_backup_time_is_none_for_other_files(tmp_path):
    assert backup.backup_time(tmp_path / "tranquility-notes.dump") is None


def test_prune_removes_only_old_backups(backup_dir):
    old = make_backup(backup_dir, days_old=15)
    recent = make_backup(backup_dir, days_old=13)
    not_ours = backup_dir / "tranquility-keep-me.dump"
    not_ours.write_bytes(b"something else")

    assert backup.prune_folder(backup_dir, NOW) == 1
    assert not old.exists()
    assert recent.exists()
    assert not_ours.exists()


def test_prune_keeps_everything_when_keep_days_is_zero(backup_dir, monkeypatch):
    monkeypatch.setattr(backup, "KEEP_DAYS", 0)
    old = make_backup(backup_dir, days_old=400)

    assert backup.prune_folder(backup_dir, NOW) == 0
    assert old.exists()


def test_second_copy_copies_new_backups_and_prunes_old_ones(backup_dir, tmp_path):
    source = make_backup(backup_dir, days_old=1)
    second = tmp_path / "usb"
    second.mkdir()
    stale_copy = make_backup(second, days_old=30)

    backup.copy_to_folder(second, NOW)

    assert (second / source.name).read_bytes() == b"backup data"
    assert not stale_copy.exists()
    assert not list(second.glob("*.tmp"))


def test_second_copy_fails_loudly_when_the_folder_is_missing(backup_dir, tmp_path):
    with pytest.raises(backup.BackupError, match="not found"):
        backup.copy_to_folder(tmp_path / "unplugged-drive", NOW)


def test_failed_backup_returns_an_error_and_sends_no_heartbeat(backup_dir, monkeypatch):
    pings = []

    def broken_dump(now):
        raise backup.BackupError("database is down")

    monkeypatch.setattr(backup, "dump_database", broken_dump)
    monkeypatch.setattr(backup, "send_heartbeat", lambda: pings.append(True))

    assert backup.main() == 1
    assert pings == []


def test_good_backup_sends_one_heartbeat(backup_dir, monkeypatch):
    pings = []
    monkeypatch.setattr(backup, "dump_database", lambda now: make_backup(backup_dir, 0))
    monkeypatch.setattr(backup, "send_heartbeat", lambda: pings.append(True))

    assert backup.main() == 0
    assert pings == [True]
