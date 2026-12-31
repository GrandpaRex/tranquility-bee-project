import aiohttp
import discord
import os
import paho.mqtt.client as mqtt
import json
from services.common.mqtt_client import create_mqtt_client
from services.discord import alerts
from services.meshtastic.sender_auth import APPROVED_SENDERS
import asyncio
import time


token = os.getenv("DISCORD_BOT_TOKEN")
channel_id = os.getenv("DISCORD_STATUS_CHANNEL_ID")
if channel_id is None:
    raise ValueError("Discord status channel ID is missing")
channel_id = int(channel_id)
# Optional: an existing message for the bot to keep updated. Without it the
# bot posts a new status message the first time it runs and remembers it.
message_id = os.getenv("DISCORD_STATUS_MESSAGE_ID")
NODE_MESSAGES_FILE = "/srv/tranquility/discord/node_messages.json"
STATUS_MESSAGE_FILE = "/srv/tranquility/discord/status_message_id.txt"
message_id = int(message_id) if message_id and message_id.strip() else None
# Optional: URL of an outside monitor (Healthchecks.io) that alerts when pings stop
HEALTHCHECK_PING_URL = os.getenv("HEALTHCHECK_PING_URL")
# Restore the current status message ID if one was saved
try:
    with open(STATUS_MESSAGE_FILE, "r") as file:
        message_id = int(file.read().strip())
except FileNotFoundError:
    pass
latest_telemetry = {}
last_heard = {}
node_message_ids = {}


def setting(name, default=None):
    # Treat a blank line in .env the same as a missing one
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip()


# Alerts: one message when a node goes quiet or its battery runs low, and
# another when it recovers. Set DISCORD_ALERTS=0 to switch them off.
ALERTS_ENABLED = setting("DISCORD_ALERTS", "1") != "0"
# Alerts go to the status channel unless another channel is named
ALERT_CHANNEL_ID = int(setting("DISCORD_ALERT_CHANNEL_ID", str(channel_id)))
ALERT_SETTINGS = alerts.AlertSettings(
    offline_seconds=float(setting("DISCORD_ALERT_OFFLINE_MINUTES", "60")) * 60,
    low_battery_percent=float(setting("DISCORD_ALERT_LOW_BATTERY_PERCENT", "20")),
    muted=frozenset(
        node.strip()
        for node in setting("DISCORD_ALERT_MUTED_NODES", "").split(",")
        if node.strip()
    ),
)
# What was last reported for each node, kept on disk so a restart does not
# repeat old alerts
ALERT_STATE_FILE = "/srv/tranquility/discord/alert_state.json"
alert_state = {}
# When the bot last started receiving telemetry without a break; None while
# it is not receiving. Silence is only trusted after a full window of this.
listening_since = None

# How far back to look for each node's last reading when the bot starts
SAVED_TELEMETRY_DAYS = 30
# Database metric name -> telemetry field shown in the node embeds
SAVED_FIELDS = {
    "battery_level": "battery",
    "voltage": "voltage",
    "temperature": "temperature",
    "humidity": "humidity",
    "barometric_pressure": "pressure",
    "light": "light",
}
# The database may still be starting when the server boots, so try a few times
DB_LOAD_ATTEMPTS = 6
DB_LOAD_RETRY_SECONDS = 5

# MQTT connection state, set by the MQTT callbacks and shown in the bot embed
mqtt_connected = False
mqtt_ever_connected = False

intents = discord.Intents.default()
discord_client = discord.Client(intents=intents)

def mark_listening():
    # Start the clock again whenever telemetry may have been missed
    global listening_since
    listening_since = discord.utils.utcnow() if mqtt_connected else None


async def update_bot_message(channel, embed):
    global message_id

    try:
        if message_id is None:
            # First run: there is no status message yet
            raise LookupError("no status message yet")

        # Try to update the existing status message
        message = await channel.fetch_message(message_id)
        await message.edit(embed=embed)

    except (discord.NotFound, LookupError):
        # No message yet, or the old one was deleted, so post a new one
        print("[Discord] No status message to update. Posting a new one...")

        message = await channel.send(embed=embed)
        message_id = message.id

        # Save the replacement message ID
        temp_file = STATUS_MESSAGE_FILE + ".tmp"

        with open(temp_file, "w") as file:
            file.write(str(message_id))

        os.replace(temp_file, STATUS_MESSAGE_FILE)

        print(f"[Discord] New status message ID: {message_id}")

    return message

@discord_client.event
async def on_ready():
    print(f"Logged in as {discord_client.user}")

    # Telemetry that arrived before Discord was ready was not kept
    mark_listening()

    # on_ready can fire again after a reconnect, so only start the loop once
    if not hasattr(discord_client, "status_task"):
        discord_client.status_task = asyncio.create_task(
            update_status_embed()
        )

def on_mqtt_connect(client, userdata, flags, reason_code, properties):
    global mqtt_connected, mqtt_ever_connected

    if reason_code == 0:
        mqtt_connected = True
        mqtt_ever_connected = True
        print("[MQTT] Discord bot connected")
        client.subscribe("tranquility/telemetry/device", qos=1)
    else:
        mqtt_connected = False
        print(f"[MQTT] Connection failed: {reason_code}")
    mark_listening()

def on_mqtt_disconnect(client, userdata, disconnect_flags, reason_code, properties):
    global mqtt_connected

    # paho reconnects by itself, and on_mqtt_connect sets this back to True
    mqtt_connected = False
    mark_listening()
    print(f"[MQTT] Discord bot disconnected: {reason_code}")

def on_mqtt_message(client, userdata, message):
    # An uncaught error here would kill the MQTT thread
    try:
        payload = message.payload.decode("utf-8")
        record = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError):
        print("[MQTT] Invalid JSON received")
        return

    if not isinstance(record, dict):
        print("[MQTT] Ignoring payload that is not a JSON object")
        return

    print(f"[MQTT] Received: {payload}")

    if discord_client.is_ready():
        discord_client.loop.call_soon_threadsafe(store_telemetry, record)
    
def store_telemetry(record):
    sender = record.get("sender")
    if sender is None:
        return
    # Battery and environment readings arrive in separate messages, so add
    # the new values to what is already known instead of replacing it
    known = latest_telemetry.setdefault(sender, {"sender": sender})
    for field, value in record.items():
        if value is not None:
            known[field] = value
    
    # Record when the homehost received this telemetry
    last_heard[sender] = discord.utils.utcnow()
    
    print(f"[Telemetry] Tracking {len(latest_telemetry)} node(s): {list(latest_telemetry.keys())}")

def load_saved_telemetry():
    # Fill in each node's last reading from the database, so a restart does
    # not leave the node embeds frozen until every node reports again.
    database = os.getenv("POSTGRES_DB")
    user = os.getenv("POSTGRES_USER")
    password = os.getenv("POSTGRES_PASSWORD")
    if not database or not user or not password:
        print("[DB] Not configured, starting with no saved node readings")
        return

    # The bot still works without the storage service or its driver
    try:
        import psycopg
    except ImportError:
        print("[DB] psycopg is not installed, starting with no saved node readings")
        return

    rows = None
    for attempt in range(1, DB_LOAD_ATTEMPTS + 1):
        try:
            with psycopg.connect(
                host=os.getenv("POSTGRES_HOST", "127.0.0.1"),
                port=os.getenv("POSTGRES_PORT", "5432"),
                dbname=database,
                user=user,
                password=password,
                connect_timeout=5,
            ) as conn:
                rows = conn.execute(
                    """
                    SELECT d.device_uid,
                           m.metric,
                           max(m.time),
                           last(m.value, m.time)
                    FROM measurements m
                    JOIN devices d ON d.id = m.device_id
                    WHERE m.time > now() - make_interval(days => %s)
                      AND d.device_type = 'meshtastic_node'
                    GROUP BY d.device_uid, m.metric
                    """,
                    (SAVED_TELEMETRY_DAYS,),
                ).fetchall()
            break
        except psycopg.OperationalError as error:
            print(f"[DB] Not reachable (attempt {attempt} of {DB_LOAD_ATTEMPTS}): {error!r}")
            if attempt < DB_LOAD_ATTEMPTS:
                time.sleep(DB_LOAD_RETRY_SECONDS)
        except psycopg.Error as error:
            print(f"[DB] Could not read saved readings: {error!r}")
            return

    if rows is None:
        print("[DB] Giving up, starting with no saved node readings")
        return

    count = restore_saved_rows(rows)
    print(f"[DB] Loaded saved readings for {count} node(s)")

def restore_saved_rows(rows):
    # Each row is one node's latest value of one metric
    for sender, metric, heard_at, value in rows:
        record = latest_telemetry.setdefault(sender, {"sender": sender})

        # Any metric counts towards when the node was last heard
        if sender not in last_heard or heard_at > last_heard[sender]:
            last_heard[sender] = heard_at

        field = SAVED_FIELDS.get(metric)
        if field is None:
            continue

        # The database stores every number with decimals; show 95 as 95, not 95.0
        value = float(value)
        if field == "battery" and value.is_integer():
            value = int(value)
        record[field] = value

    return len(latest_telemetry)

def load_node_message_ids():
    try:
        with open(NODE_MESSAGES_FILE, "r") as file:
            node_message_ids = json.load(file)
    except FileNotFoundError:
        return {}

    return node_message_ids

def save_node_message_ids():
    temp_file = NODE_MESSAGES_FILE + ".tmp"

    # Write our dictionary to the temporary file
    with open(temp_file, "w") as file:
        json.dump(node_message_ids, file)

    # Replace the original after closing the temporary file
    os.replace(temp_file, NODE_MESSAGES_FILE)
    
def load_alert_state():
    try:
        with open(ALERT_STATE_FILE, "r") as file:
            saved = json.load(file)
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as error:
        print(f"[Alerts] Could not read saved alert state, starting fresh: {error!r}")
        return {}

    return saved if isinstance(saved, dict) else {}

def save_alert_state():
    temp_file = ALERT_STATE_FILE + ".tmp"

    with open(temp_file, "w") as file:
        json.dump(alert_state, file)

    os.replace(temp_file, ALERT_STATE_FILE)

async def send_node_alerts():
    if not ALERTS_ENABLED:
        return

    nodes = {
        sender: (last_heard.get(sender), record.get("battery"))
        for sender, record in list(latest_telemetry.items())
    }
    changes = alerts.check_nodes(
        alert_state,
        nodes,
        discord.utils.utcnow(),
        listening_since,
        ALERT_SETTINGS,
        APPROVED_SENDERS,
    )
    if not changes:
        return

    channel = discord_client.get_channel(ALERT_CHANNEL_ID)
    if channel is None and any(message for _, _, _, message in changes):
        # Leave the state alone, so the alert is sent once the channel is back
        print(f"[Alerts] Alert channel {ALERT_CHANNEL_ID} not found")
        return

    try:
        for sender, field, value, message in changes:
            if message is not None:
                await channel.send(message)
                print(f"[Alerts] Sent: {message}")

            # Only recorded once the message is out, so a failed send is retried
            alert_state.setdefault(sender, {})[field] = value
    finally:
        save_alert_state()

async def update_node_embeds():
    channel = discord_client.get_channel(channel_id)

    if channel is None:
        print("[Discord] Node status channel not found")
        return
    
    # Copy the items: new telemetry can arrive while we await Discord
    for sender, record in list(latest_telemetry.items()):
        # Build an embed for this node
        embed = build_node_embed(sender, record)

        # Check if the node already has a Discord message
        if sender in node_message_ids:
            try:   
                print(f"[Discord] Updating existing node: {sender}")
                message = await channel.fetch_message(node_message_ids[sender])
                await message.edit(embed=embed)
            
            except discord.NotFound:
                print(f"[Discord] Existing node not found, creating a new node: {sender}")
                message = await channel.send(embed=embed)
                node_message_ids[sender] = message.id
                save_node_message_ids()
        else:
            print(f"[Discord] Creating new node: {sender}")
            message = await channel.send(embed=embed)
            node_message_ids[sender] = message.id
            save_node_message_ids()

def build_bot_embed():
    if mqtt_connected:
        color_status = discord.Color.green()
        status_text = "🟢 Operational"
        description = "Connected to MQTT and listening for telemetry."
    elif not mqtt_ever_connected:
        color_status = discord.Color.yellow()
        status_text = "🟡 Starting Up"
        description = "Waiting for the first MQTT connection."
    else:
        color_status = discord.Color.orange()
        status_text = "🟠 Degraded"
        description = "MQTT connection lost. Trying to reconnect."
    
    embed = discord.Embed(
        title="🐝 Tranquility Bee Monitor",
        description=description,
        color=color_status
    )
    
    embed.add_field(
        name="Status",
        value=status_text,
        inline=False
    )
    
    return embed

def environment_lines(record):
    def number(field):
        value = record.get(field)
        # bool is a kind of int in Python, so rule it out first
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return value

    lines = []

    temperature = number("temperature")
    if temperature is not None:
        fahrenheit = temperature * 9 / 5 + 32
        lines.append(f"Temperature: {temperature:.1f} °C ({fahrenheit:.1f} °F)")

    humidity = number("humidity")
    if humidity is not None:
        lines.append(f"Humidity: {humidity:.0f}%")

    pressure = number("pressure")
    if pressure is not None:
        lines.append(f"Pressure: {pressure:.0f} hPa")

    light = number("light")
    if light is not None:
        lines.append(f"Light: {light:.0f} lx")

    return lines

def build_node_embed(sender, record):
    heard_at = last_heard.get(sender)
    
    if heard_at is None:
        health_status = "⚪ Unknown"
        heard_display = "Unknown"
        color_status = discord.Color.light_grey()
    else:
        heard_display = discord.utils.format_dt(heard_at, "R")
        age_seconds = (discord.utils.utcnow() - heard_at).total_seconds()
        # Nodes report on their own timers, some only every half hour. A node
        # turns red after the same silence that raises an alert, and yellow
        # for the last third of that time as a warning.
        offline_seconds = ALERT_SETTINGS.offline_seconds
        stale_seconds = offline_seconds * 2 / 3
        if age_seconds <= stale_seconds:
            health_status = "🟢 Online"
            color_status = discord.Color.green()
        elif age_seconds <= offline_seconds:
            health_status = "🟡 Stale"
            color_status = discord.Color.yellow()
        else:
            health_status = "🔴 Offline"
            color_status = discord.Color.red()
        
    embed = discord.Embed(
        title=f"📡 Node: {sender}",
        color=color_status
    )

    battery = record.get("battery")
    voltage = record.get("voltage")

    # Meshtastic uses values above 100 for external power
    if isinstance(battery, (int, float)) and battery > 100:
        battery_display = "External Power"
    elif battery is None:
        battery_display = "Unknown"
    else:
        battery_display = f"{battery}%"

    voltage_display = (
        f"{voltage} V" if voltage is not None else "Unknown"
    )
    
    embed.add_field(
        name="Status",
        value=health_status,
        inline=False
    )

    embed.add_field(
        name="Telemetry",
        value=(
            f"Battery: {battery_display}\n"
            f"Voltage: {voltage_display}\n"
            f"📶 Last Heard: {heard_display}"
        ),
        inline=False
    )

    # Only nodes with sensors have these, so the field is left out otherwise
    environment = environment_lines(record)
    if environment:
        embed.add_field(
            name="Environment",
            value="\n".join(environment),
            inline=False
        )

    # The Discord embed refreshes every 30 seconds
    embed.add_field(
        name="🕒 Last Updated",
        value=discord.utils.format_dt(
            discord.utils.utcnow(), style="T"
        ),
        inline=False
    )
    
    return embed

async def send_heartbeat():
    # Tell the outside monitor we are alive. If the server or the bot dies,
    # the pings stop and the monitor raises the alert for us.
    if not HEALTHCHECK_PING_URL:
        return

    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(HEALTHCHECK_PING_URL) as response:
                if response.status >= 400:
                    print(f"[Heartbeat] Ping rejected: HTTP {response.status}")
    except (aiohttp.ClientError, asyncio.TimeoutError) as error:
        print(f"[Heartbeat] Ping failed: {error!r}")

async def update_status_embed():
    while not discord_client.is_closed():
        # One failed update must not end the loop, or the embeds would freeze
        try:
            channel = discord_client.get_channel(channel_id)

            if channel is None:
                print(f"[Discord] Status channel {channel_id} not found")
            else:
                await update_bot_message(channel, build_bot_embed())
                print("[Discord] Status embed updated")

                await update_node_embeds()
                await send_node_alerts()

                # Only ping after a full successful update
                await send_heartbeat()
        except Exception as error:
            print(f"[Discord] Update failed, retrying in 30s: {error!r}")

        await asyncio.sleep(30)
    
if __name__ == "__main__":
    mqtt_client = None
    # Restore saved Discord node message IDs
    node_message_ids.update(load_node_message_ids())
    alert_state.update(load_alert_state())
    # Restore each node's last reading before live telemetry starts arriving
    load_saved_telemetry()
        
    try:
        mqtt_client = create_mqtt_client("tranquility-discord")
        mqtt_client.on_connect = on_mqtt_connect
        mqtt_client.on_disconnect = on_mqtt_disconnect
        mqtt_client.on_message = on_mqtt_message
        # connect_async lets loop_start keep retrying if the broker is down
        mqtt_client.connect_async("127.0.0.1", 1883, 60)
        mqtt_client.loop_start()

        if token is not None:
            discord_client.run(token)
        else:
            print("Discord bot token is missing")
    finally:
        if mqtt_client is not None:
            mqtt_client.disconnect()
            mqtt_client.loop_stop()
