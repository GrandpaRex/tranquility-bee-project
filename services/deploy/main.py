import importlib
import importlib.util
import os
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

# The project folder this file lives in (two levels up from services/deploy)
REPO = Path(__file__).resolve().parents[2]
REMOTE = "origin"


def setting(name, default=None):
    # Treat a blank line in .env the same as a missing one
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip()


BRANCH = setting("DEPLOY_BRANCH", "main")
# Optional: URL of an outside monitor (Healthchecks.io). Pinged after every
# good run; a failed deploy pings its /fail address so the alert is immediate.
PING_URL = setting("DEPLOY_HEALTHCHECK_PING_URL")
# How long to wait after restarting before checking the services stayed up
SETTLE_SECONDS = float(setting("DEPLOY_SETTLE_SECONDS", "5"))
# The new commit's tests must pass before the server switches to it.
# Set DEPLOY_RUN_TESTS=0 to deploy without testing.
RUN_TESTS = setting("DEPLOY_RUN_TESTS", "1") != "0"
TEST_TIMEOUT_SECONDS = float(setting("DEPLOY_TEST_TIMEOUT_SECONDS", "300"))

ALL_SERVICES = ["tranquility-meshtastic", "tranquility-storage", "tranquility-discord"]

# Changed path -> services that must restart to pick up the change
RESTART_RULES = [
    ("requirements.txt", ALL_SERVICES),
    ("services/common/", ALL_SERVICES),
    # storage reads the approved sender list from the meshtastic folder
    ("services/meshtastic/", ["tranquility-meshtastic", "tranquility-storage"]),
    ("services/storage/", ["tranquility-storage"]),
    ("services/discord/", ["tranquility-discord"]),
]

# Changes that touch the database, broker or root-owned files are never
# applied automatically. The deploy only says what still needs doing by hand.
MANUAL_RULES = [
    ("compose.yaml", "run: docker compose up -d"),
    ("config/mosquitto/", "run: docker compose restart mosquitto"),
    ("config/grafana/provisioning/", "run: docker compose restart grafana"),
    ("config/systemd/", "copy the changed files to /etc/systemd/system, then run: sudo systemctl daemon-reload"),
    ("config/sudoers/", "reinstall the sudoers file (see services/deploy/README.md)"),
    ("database/migrations/", "apply the new migration to the database"),
]


class DeployError(Exception):
    pass


def run(command, check=True, **options):
    try:
        result = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options
        )
    except FileNotFoundError:
        raise DeployError(f"'{command[0]}' is not installed or not on the PATH")
    except subprocess.TimeoutExpired:
        raise DeployError(f"'{' '.join(map(str, command[:4]))} ...' took too long and was stopped")

    output = result.stdout.decode("utf-8", errors="replace").strip()

    if check and result.returncode != 0:
        details = result.stderr.decode("utf-8", errors="replace").strip()
        raise DeployError(f"'{' '.join(map(str, command))}' failed: {details[-500:]}")

    return result.returncode, output


def git(*arguments, check=True):
    return run(["git", "-C", str(REPO), *arguments], check=check)


def matches(path, rule):
    # A rule ending in / covers a whole folder; otherwise it names one file
    return path.startswith(rule) if rule.endswith("/") else path == rule


def services_to_restart(changed_files):
    services = []
    for rule, names in RESTART_RULES:
        if any(matches(path, rule) for path in changed_files):
            for name in names:
                if name not in services:
                    services.append(name)
    # Keep a stable order: collector first, bot last
    return [name for name in ALL_SERVICES if name in services]


def manual_steps(changed_files):
    return [
        f"{rule} changed, {action}"
        for rule, action in MANUAL_RULES
        if any(matches(path, rule) for path in changed_files)
    ]


def is_running(service):
    code, state = run(["systemctl", "is-active", service], check=False)
    return state in ("active", "activating")


def install_requirements(target):
    # Install from the new commit's list before switching to it, so a failed
    # install leaves the running code and its packages untouched.
    _, content = git("show", f"{target}:requirements.txt")

    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as file:
        file.write(content + "\n")
        temp_name = file.name

    try:
        run([sys.executable, "-m", "pip", "install", "--quiet", "-r", temp_name])
    finally:
        os.unlink(temp_name)


def run_tests(target):
    # Unpack the new commit into a scratch folder and test it there, so the
    # running code is untouched unless the tests pass.
    importlib.invalidate_caches()
    if importlib.util.find_spec("pytest") is None:
        raise DeployError(
            "pytest is not installed, so the new version cannot be tested. "
            "Run: .venv/bin/pip install -r requirements.txt"
        )

    with tempfile.TemporaryDirectory(prefix="tranquility-test-") as scratch:
        archive = Path(scratch) / "commit.tar"
        folder = Path(scratch) / "code"
        folder.mkdir()

        git("archive", "--format=tar", "-o", str(archive), target)
        with tarfile.open(archive) as tar:
            # Older Python versions do not have the safety filter
            if hasattr(tarfile, "data_filter"):
                tar.extractall(folder, filter="data")
            else:
                tar.extractall(folder)

        if not (folder / "tests").is_dir():
            print("[Deploy] This version has no tests folder, skipping the test run")
            return

        code, output = run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
            check=False,
            cwd=folder,
            timeout=TEST_TIMEOUT_SECONDS,
        )

    if code != 0:
        for line in output.splitlines()[-25:]:
            print(f"[Deploy]   {line}")
        raise DeployError(
            f"Tests failed for {target[:7]}; the server stays on its current version"
        )

    print(f"[Deploy] Tests passed for {target[:7]}")


def deploy():
    git("fetch", "--quiet", REMOTE, BRANCH)
    _, current = git("rev-parse", "HEAD")
    _, target = git("rev-parse", f"{REMOTE}/{BRANCH}")

    if current == target:
        return False

    # Refuse anything that is not a clean step forward. The server's copy is
    # never reset or overwritten automatically.
    _, branch = git("rev-parse", "--abbrev-ref", "HEAD")
    if branch != BRANCH:
        raise DeployError(f"Server is on branch '{branch}', expected '{BRANCH}'")

    _, local_changes = git("status", "--porcelain", "--untracked-files=no")
    if local_changes:
        raise DeployError("Server has local edits to tracked files; not deploying over them")

    code, _ = git("merge-base", "--is-ancestor", current, target, check=False)
    if code != 0:
        raise DeployError(
            f"{REMOTE}/{BRANCH} is not a straight continuation of the server's copy "
            "(history was rewritten or the server has its own commits)"
        )

    _, diff = git("diff", "--name-only", current, target)
    changed_files = diff.splitlines()

    if "requirements.txt" in changed_files:
        install_requirements(target)
        print("[Deploy] Installed updated Python packages")

    if RUN_TESTS:
        run_tests(target)

    git("merge", "--ff-only", "--quiet", target)
    print(f"[Deploy] Updated {current[:7]} -> {target[:7]} ({len(changed_files)} file(s))")

    restarted = []
    for service in services_to_restart(changed_files):
        if not is_running(service):
            print(f"[Deploy] Left {service} alone (it is not running)")
            continue

        run(["sudo", "-n", "systemctl", "restart", service])
        restarted.append(service)
        print(f"[Deploy] Restarted {service}")

    for step in manual_steps(changed_files):
        print(f"[Deploy] MANUAL STEP NEEDED: {step}")

    if restarted:
        # A service that crashes on start shows up here within a few seconds
        time.sleep(SETTLE_SECONDS)
        broken = [
            service for service in restarted
            if run(["systemctl", "is-active", service], check=False)[1] != "active"
        ]
        if broken:
            raise DeployError(f"Not running after restart: {', '.join(broken)}")

    return True


def send_heartbeat(failed):
    if PING_URL is None:
        return

    url = PING_URL.rstrip("/") + "/fail" if failed else PING_URL
    try:
        with urllib.request.urlopen(url, timeout=10):
            pass
    except OSError as error:
        print(f"[Heartbeat] Ping failed: {error!r}")


def main():
    try:
        deploy()
    except DeployError as error:
        print(f"[Deploy] FAILED: {error}")
        send_heartbeat(failed=True)
        return 1

    send_heartbeat(failed=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
