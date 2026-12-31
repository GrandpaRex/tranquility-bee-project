# Automatic deploys

Keeps the server on the latest `main`. Every five minutes a timer checks the
Git remote; when `main` has moved it runs the new version's tests, and if
they pass it pulls the change, installs new Python packages if
`requirements.txt` changed, and restarts only the services whose code changed.

It needs no account and no inbound access to the server. An optional GitHub
workflow can trigger the same job straight after a push.

## What it will and will not do

- It only ever moves forward. If the server has local edits, its own commits,
  or the remote history was rewritten, it stops and reports a failure. It
  never resets or overwrites the server's copy.
- It tests before it switches. The new version is unpacked into a temporary
  folder and its `tests/` are run there. If any test fails the server stays on
  the version it has, the failing test is printed in the log, and the deploy
  is reported as failed. Set `DEPLOY_RUN_TESTS=0` in `.env` to turn this off.
- It restarts `tranquility-meshtastic`, `tranquility-storage` and
  `tranquility-discord` when their code changes, and only if they are running.
- It does not touch Docker, the database, or files outside the project.
  When `compose.yaml`, `config/mosquitto`, `config/grafana/provisioning`,
  `config/systemd`, `config/sudoers` or `database/migrations` change, the log
  prints `MANUAL STEP NEEDED` with what to run.

Anything pushed to `main` runs on the server, so protect the Git account with
two-factor login.

## Install

```
sudo install -m 440 -o root -g root config/sudoers/tranquility-deploy /etc/sudoers.d/tranquility-deploy
sudo visudo -c
sudo cp config/systemd/tranquility-deploy.service config/systemd/tranquility-deploy.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tranquility-deploy.timer
```

The sudoers file lets the project's user restart the three services without a
password, and nothing else. The unit and sudoers files assume the project lives
in `/opt/tranquility` and runs as `grandparex`; change them if yours differ.

Run a check now and read the result:

```
sudo systemctl start tranquility-deploy
journalctl -u tranquility-deploy -n 20
```

No `[Deploy]` lines means the server was already up to date.

The job runs in the background without your SSH keys. If the log says
`Could not read from remote repository`, the project was cloned with an SSH
address. For a public repository, switch the server to the HTTPS address:

```
git remote set-url origin https://github.com/OWNER/REPOSITORY.git
```

For a private repository, give the server a read-only deploy key instead.

Set `DEPLOY_HEALTHCHECK_PING_URL` in `.env` to get an alert when a deploy fails
or the checks stop (Healthchecks.io period 5 minutes, grace 10 minutes).

## Running the tests yourself

```
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest
```

On Windows the two programs are `.venv\Scripts\pip` and
`.venv\Scripts\python`. The tests need Git but no database, broker, radio or
Discord login.

## Deploy straight after a push (optional)

`.github/workflows/deploy.yml` runs the tests on GitHub for every push to
`main`. If they pass, it logs into the server over SSH through a Cloudflare
Tunnel and starts the same job. The deploy part stays switched off until the
repository variable `DEPLOY_HOST` is set; the tests always run.

On the server, create a login that can do nothing except start a deploy:

```
sudo adduser --disabled-password --gecos "" tranquility-deploy
ssh-keygen -t ed25519 -N "" -C github-deploy -f ./github-deploy-key
sudo mkdir -p /home/tranquility-deploy/.ssh
echo "command=\"sudo -n /usr/bin/systemctl start tranquility-deploy.service\",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty $(cat ./github-deploy-key.pub)" | sudo tee /home/tranquility-deploy/.ssh/authorized_keys
sudo chown -R tranquility-deploy: /home/tranquility-deploy/.ssh
sudo chmod 700 /home/tranquility-deploy/.ssh
sudo chmod 600 /home/tranquility-deploy/.ssh/authorized_keys
```

In Cloudflare Zero Trust, create a service token and allow it on the SSH
application with a **Service Auth** policy.

In the GitHub repository, under **Settings → Secrets and variables → Actions**:

| Kind | Name | Value |
|---|---|---|
| Secret | `DEPLOY_SSH_KEY` | Contents of `github-deploy-key` (the private key) |
| Secret | `CF_ACCESS_CLIENT_ID` | The service token's Client ID |
| Secret | `CF_ACCESS_CLIENT_SECRET` | The service token's Client Secret |
| Variable | `DEPLOY_HOST` | The tunnel's SSH hostname |
| Variable | `DEPLOY_USER` | `tranquility-deploy` |
| Variable | `DEPLOY_KNOWN_HOSTS` | `<DEPLOY_HOST> ` followed by the contents of `/etc/ssh/ssh_host_ed25519_key.pub` |

Delete `github-deploy-key` from the server once it is saved in GitHub.
