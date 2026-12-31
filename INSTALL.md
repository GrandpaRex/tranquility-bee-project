# Installing Tranquility

This takes a blank Ubuntu server to a running system: a Meshtastic radio
feeding readings into a local database, a Grafana dashboard, and a Discord
channel that shows each node's status and alerts when one goes quiet.

Everything runs on your own server. The only account you need is Discord.
Backups, automatic updates, uptime monitoring and remote access are optional
and come at the end.

## What you need

- A computer running Ubuntu Server 24.04 (or similar) that stays on. A mini PC
  or Raspberry Pi is enough.
- A Meshtastic radio plugged into it by USB. This is your gateway.
- One or more other Meshtastic nodes out in the yard.
- A Discord server where you can add a bot.

The commands assume the project lives in `/opt/tranquility` and its data in
`/srv/tranquility`. Keep those two paths; the service files rely on them.

## 1. Prepare the server

Install Docker by following [Docker's guide for Ubuntu](https://docs.docker.com/engine/install/ubuntu/),
then the other tools:

```
sudo apt update
sudo apt install -y git python3-venv
```

Let your user run Docker and talk to the radio, then log out and back in so
the change takes effect:

```
sudo usermod -aG docker,dialout "$USER"
```

## 2. Get the code

```
sudo mkdir /opt/tranquility
sudo chown "$USER": /opt/tranquility
git clone https://github.com/GrandpaRex/tranquility-bee-project.git /opt/tranquility
cd /opt/tranquility
```

Install the Python packages and run the tests. They need no database, radio
or Discord login, so they should pass on a fresh machine:

```
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest
```

All later commands are run from `/opt/tranquility`.

## 3. Create your settings file

```
cp .env.example .env
chmod 600 .env
nano .env
```

Replace every `CHANGE_ME` with a password of your own. They are all new
passwords that you are choosing now; nothing has to exist yet. Leave
`POSTGRES_DB` as `tranquility`, because the Grafana dashboards expect that
name. The Discord values are filled in at step 8, and everything marked
optional can stay empty.

## 4. Create the data folders

```
sudo mkdir -p /srv/tranquility/{database,grafana,discord,backups}
sudo mkdir -p /srv/tranquility/mqtt/{secrets,data,log}
sudo chown "$USER": /srv/tranquility/discord /srv/tranquility/backups
sudo chown 472:472 /srv/tranquility/grafana
```

`472` is the user Grafana runs as inside its container.

## 5. Set the MQTT password

The services pass readings to each other through a local MQTT broker. Create
its login. Type the same password you put in `.env` as `MQTT_PASSWORD` when
asked:

```
sudo docker run --rm -it -v /srv/tranquility/mqtt/secrets:/work eclipse-mosquitto:2 \
  sh -c "mosquitto_passwd -c /work/passwords tranquility && chown 1883:1883 /work/passwords && chmod 600 /work/passwords"
```

If you changed `MQTT_USERNAME` in `.env`, use that name in place of
`tranquility` at the end of the first quoted command.

## 6. Start the database, broker and Grafana

```
docker network create tranquility-net
docker compose up -d
docker compose ps
```

All three should show as running, and the database as `healthy` after about
half a minute.

## 7. Set up the database

Create the tables:

```
set -a; . ./.env; set +a
docker exec -i tranquility-timescaledb psql -v ON_ERROR_STOP=1 \
  -U "$POSTGRES_USER" -d "$POSTGRES_DB" < database/migrations/0001_initial_schema.sql
```

Create the read-only login that Grafana uses for its dashboards:

```
docker exec -i tranquility-timescaledb psql -v ON_ERROR_STOP=1 \
  -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  -v db="$POSTGRES_DB" -v reader="$GRAFANA_DB_USER" -v pw="$GRAFANA_DB_PASSWORD" <<'SQL'
CREATE ROLE :"reader" LOGIN PASSWORD :'pw';
GRANT CONNECT ON DATABASE :"db" TO :"reader";
GRANT USAGE ON SCHEMA public TO :"reader";
GRANT SELECT ON ALL TABLES IN SCHEMA public TO :"reader";
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO :"reader";
SQL
```

Then restart Grafana so it connects with that login:

```
docker compose restart grafana
```

## 8. Set up the Discord bot

1. Open the [Discord Developer Portal](https://discord.com/developers/applications)
   and create a **New Application**.
2. On its **Bot** page, press **Reset Token** and copy the token into `.env`
   as `DISCORD_BOT_TOKEN`. The bot needs none of the privileged intents.
3. On the **OAuth2** page, use the URL generator: tick the `bot` scope, then
   the permissions **View Channels**, **Send Messages**, **Embed Links** and
   **Read Message History**. Open the generated link and add the bot to your
   server.
4. Create a channel for it. In Discord's settings turn on **Developer Mode**
   (under Advanced), then right-click the channel, choose **Copy Channel ID**
   and put it in `.env` as `DISCORD_STATUS_CHANNEL_ID`.

The bot posts its own status message the first time it runs, so
`DISCORD_STATUS_MESSAGE_ID` can stay empty.

## 9. Set up the radio and your nodes

**The gateway.** Plug the radio into the server and check that it appears:

```
ls /dev/ttyACM* /dev/ttyUSB*
```

If it shows as something other than `/dev/ttyACM0`, set
`MESHTASTIC_SERIAL_PORT` in `.env` to that name.

**Your node list.** Only nodes you list are accepted, so a stranger's node on
the same mesh cannot add readings to your database. Each node's ID starts with
`!` and is shown in the Meshtastic app on the node's User page. List your
nodes in `.env`, including the gateway, with a name for each. Keep the quotes:

```
MESHTASTIC_NODES="!a1b2c3d4=Home Gateway,!e5f6a7b8=Bee Yard"
```

If you do not know a node's ID yet, leave it out for now. Once the services
are running, the collector's log names every node it turns away, and you can
add the ID from there (see step 11).

**Each node in the yard.** In the Meshtastic app, check three things:

- It uses the same region, modem preset and primary channel as the gateway.
- **Telemetry → Broadcast Device Metrics** is switched on. It is off by
  default on some devices, and without it the node never reports its battery.
- **Telemetry → Environment Metrics Enabled** is on, if the node has a
  temperature or other sensor you want recorded.

Nodes send readings on a timer, usually every 30 minutes, so a new node can
take that long to appear.

## 10. Install and start the services

The service files are written for a user called `grandparex`. This installs
them with your own user name in its place:

```
for unit in config/systemd/tranquility-*; do
  sed "s/grandparex/$USER/g" "$unit" | sudo tee "/etc/systemd/system/$(basename "$unit")" > /dev/null
done
sudo systemctl daemon-reload
sudo systemctl enable --now tranquility-meshtastic tranquility-storage tranquility-discord
```

| Service | What it does |
|---|---|
| `tranquility-meshtastic` | Reads packets from the radio and publishes the readings |
| `tranquility-storage` | Saves the readings in the database |
| `tranquility-discord` | Keeps the Discord channel up to date and sends alerts |

## 11. Check that it works

```
systemctl is-active tranquility-meshtastic tranquility-storage tranquility-discord
journalctl -u tranquility-meshtastic -n 20 --no-pager
```

All three should say `active`. In the collector's log, a
`[MQTT] Publish queued: 0` line is a reading that was accepted, and a
`[Packet] ... from !xxxxxxxx` line is some other packet the radio heard.
The log starts by listing the nodes it accepts. An
`[Auth] Rejected packet from !xxxxxxxx` line is a node that is not on your
list: if it is yours, add it to `MESHTASTIC_NODES` and restart the services.

Then look for:

- **Discord:** a status message, and one message per node once its first
  reading arrives.
- **Grafana:** open `http://YOUR-SERVER-ADDRESS:3000`, log in with
  `GRAFANA_ADMIN_USER` and `GRAFANA_ADMIN_PASSWORD` from `.env`, and open the
  **Node Telemetry** dashboard.

Grafana is reachable by anyone on your network. If the server is on a network
you do not control, block port 3000 with a firewall.

## If something is not working

| What you see | Likely cause |
|---|---|
| Collector log: `No such file or directory: '/dev/ttyACM0'` | The radio is unplugged or has another name. Run the `ls` command from step 9 and set `MESHTASTIC_SERIAL_PORT`. |
| Collector log: `Permission denied` on the radio | Your user is not in the `dialout` group yet. Repeat step 1 and log in again. |
| Collector log: `[Auth] Rejected packet from !xxxxxxxx` | That node is not in `MESHTASTIC_NODES` (step 9). Add it, then restart the three services. |
| Collector log: `MESHTASTIC_NODES is not set` | The node list in `.env` is empty, so no readings are accepted (step 9). |
| A node shows `[Packet]` lines but never `Publish queued` | **Broadcast Device Metrics** is off on that node. |
| Any log: `Connection failed: Not authorized` | `MQTT_PASSWORD` in `.env` does not match the password from step 5. Repeat step 5, then `docker compose restart mosquitto`. |
| Bot log: `Status channel ... not found` | The channel ID is wrong, or the bot was not added to your server. |
| Grafana panels show an error instead of data | The read-only login from step 7 is missing or its password does not match `.env`. |

To read any service's log: `journalctl -u SERVICE-NAME -n 50 --no-pager`.

## Optional extras

Each of these is switched off until you set it up, and the system works
without them.

- **Alerts.** On by default: the bot posts when a node goes quiet for an hour
  or its battery drops to 20%, and again when it recovers. The `DISCORD_ALERT`
  settings in `.env` change the limits, send alerts to a separate channel, or
  mute a node.
- **Nightly backups** of the database, with an optional second copy on a USB
  drive or in cloud storage: [services/backup/README.md](services/backup/README.md).
- **Automatic updates** from the repository, which run the tests before switching
  to a new version: [services/deploy/README.md](services/deploy/README.md).
- **Uptime monitoring.** Create a free check at [Healthchecks.io](https://healthchecks.io)
  for each `..._HEALTHCHECK_PING_URL` setting in `.env`. You are then told when
  the bot, the storage service, the backup or the updates stop working, even
  if the whole server is off.
- **Access from outside your network.** Not covered here. Use a VPN or a
  tunnel service in front of Grafana, and never open port 3000 or the
  database to the internet directly.

## Updating by hand

If you do not use automatic updates:

```
cd /opt/tranquility
git pull
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest
sudo systemctl restart tranquility-meshtastic tranquility-storage tranquility-discord
```
