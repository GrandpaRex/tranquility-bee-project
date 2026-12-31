import subprocess

import pytest

from services.deploy import main as deploy


def git(folder, *arguments):
    # Git for the test's own throwaway repositories
    result = subprocess.run(
        [
            "git",
            "-c", "user.name=Test",
            "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false",
            "-c", "core.autocrlf=false",
            *arguments,
        ],
        cwd=folder,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def commit(folder, files, message="change"):
    for name, content in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    git(folder, "add", "--all")
    git(folder, "commit", "--quiet", "-m", message)
    return git(folder, "rev-parse", "HEAD")


class FakeServer:
    """Two real Git repositories in a temporary folder, with systemd faked.

    upstream stands in for the Git remote and server for /opt/tranquility.
    """

    def __init__(self, tmp_path, monkeypatch):
        self.upstream = tmp_path / "upstream"
        self.upstream.mkdir()
        git(self.upstream, "init", "--quiet", "--initial-branch=main")
        commit(self.upstream, {"README.md": "first\n"}, "first")

        self.server = tmp_path / "server"
        git(tmp_path, "clone", "--quiet", str(self.upstream), str(self.server))

        # What "systemctl is-active" reports; services not listed are active
        self.states = {}
        self.state_after_restart = "active"
        self.restarted = []

        real_run = deploy.run

        def fake_run(command, check=True, **options):
            if command[0] == "systemctl":
                state = self.states.get(command[-1], "active")
                return (0 if state == "active" else 3), state
            if command[0] == "sudo":
                self.restarted.append(command[-1])
                self.states[command[-1]] = self.state_after_restart
                return 0, ""
            return real_run(command, check=check, **options)

        monkeypatch.setattr(deploy, "run", fake_run)
        monkeypatch.setattr(deploy, "REPO", self.server)
        monkeypatch.setattr(deploy, "SETTLE_SECONDS", 0)
        monkeypatch.setattr(deploy, "RUN_TESTS", False)

    def push(self, files, message="change"):
        return commit(self.upstream, files, message)

    def head(self):
        return git(self.server, "rev-parse", "HEAD")


@pytest.fixture
def fake(tmp_path, monkeypatch):
    return FakeServer(tmp_path, monkeypatch)


# --- Which services restart for which files ---------------------------------

def test_matches_folders_and_single_files():
    assert deploy.matches("services/discord/main.py", "services/discord/")
    assert deploy.matches("compose.yaml", "compose.yaml")
    assert not deploy.matches("docs/compose.yaml", "compose.yaml")
    assert not deploy.matches("services/discord_extra/main.py", "services/discord/")


@pytest.mark.parametrize(
    "changed, expected",
    [
        (["services/discord/main.py"], ["tranquility-discord"]),
        (["services/storage/main.py"], ["tranquility-storage"]),
        (
            ["services/meshtastic/sender_auth.py"],
            ["tranquility-meshtastic", "tranquility-storage"],
        ),
        (["services/common/mqtt_client.py"], deploy.ALL_SERVICES),
        (["requirements.txt"], deploy.ALL_SERVICES),
        (["README.md", "tests/test_deploy.py", "services/deploy/main.py"], []),
    ],
)
def test_services_to_restart(changed, expected):
    assert deploy.services_to_restart(changed) == expected


def test_services_restart_in_a_fixed_order_without_repeats():
    changed = ["services/discord/main.py", "services/storage/main.py", "services/meshtastic/main.py"]

    assert deploy.services_to_restart(changed) == deploy.ALL_SERVICES


def test_manual_steps_are_reported_for_files_the_deploy_will_not_apply():
    steps = deploy.manual_steps(["compose.yaml", "database/migrations/0002_more.sql", "README.md"])

    assert len(steps) == 2
    assert "docker compose up -d" in steps[0]
    assert "migration" in steps[1]


# --- A whole deploy against real Git repositories ---------------------------

def test_nothing_happens_when_the_server_is_up_to_date(fake):
    assert deploy.deploy() is False
    assert fake.restarted == []


def test_new_commit_is_pulled_and_only_its_service_restarts(fake):
    new_commit = fake.push({"services/discord/main.py": "print('bot')\n"})

    assert deploy.deploy() is True
    assert fake.head() == new_commit
    assert fake.restarted == ["tranquility-discord"]


def test_a_stopped_service_is_not_started_by_a_deploy(fake):
    fake.states["tranquility-discord"] = "inactive"
    new_commit = fake.push({"services/discord/main.py": "print('bot')\n"})

    assert deploy.deploy() is True
    assert fake.head() == new_commit
    assert fake.restarted == []


def test_a_service_that_dies_after_restart_fails_the_deploy(fake):
    fake.state_after_restart = "failed"
    fake.push({"services/storage/main.py": "print('storage')\n"})

    with pytest.raises(deploy.DeployError, match="Not running after restart"):
        deploy.deploy()


def test_local_edits_on_the_server_are_never_overwritten(fake):
    before = fake.head()
    (fake.server / "README.md").write_text("edited on the server\n", encoding="utf-8")
    fake.push({"services/discord/main.py": "print('bot')\n"})

    with pytest.raises(deploy.DeployError, match="local edits"):
        deploy.deploy()

    assert fake.head() == before
    assert (fake.server / "README.md").read_text(encoding="utf-8") == "edited on the server\n"
    assert fake.restarted == []


def test_rewritten_history_is_refused(fake):
    fake.push({"services/discord/main.py": "print('bot')\n"})
    deploy.deploy()
    before = fake.head()
    fake.restarted.clear()

    git(fake.upstream, "commit", "--quiet", "--amend", "-m", "rewritten")

    with pytest.raises(deploy.DeployError, match="not a straight continuation"):
        deploy.deploy()

    assert fake.head() == before
    assert fake.restarted == []


# --- The test run that guards a deploy --------------------------------------

def test_failing_tests_block_the_deploy(fake, monkeypatch, capsys):
    monkeypatch.setattr(deploy, "RUN_TESTS", True)
    before = fake.head()
    fake.push({
        "services/discord/main.py": "print('bot')\n",
        "tests/test_broken.py": "def test_broken():\n    assert 1 == 2\n",
    })

    with pytest.raises(deploy.DeployError, match="Tests failed"):
        deploy.deploy()

    assert fake.head() == before
    assert fake.restarted == []
    # The failure itself is in the log, so it can be read with journalctl
    assert "test_broken" in capsys.readouterr().out


def test_passing_tests_let_the_deploy_through(fake, monkeypatch):
    monkeypatch.setattr(deploy, "RUN_TESTS", True)
    new_commit = fake.push({
        "services/discord/main.py": "print('bot')\n",
        "tests/test_fine.py": "def test_fine():\n    assert 1 == 1\n",
    })

    assert deploy.deploy() is True
    assert fake.head() == new_commit
    assert fake.restarted == ["tranquility-discord"]


def test_a_version_without_tests_still_deploys(fake, monkeypatch):
    monkeypatch.setattr(deploy, "RUN_TESTS", True)
    new_commit = fake.push({"services/discord/main.py": "print('bot')\n"})

    assert deploy.deploy() is True
    assert fake.head() == new_commit
