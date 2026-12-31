import json
import math
import os
import queue
import time
import urllib.request
from datetime import datetime, timezone

import psycopg

from services.common.mqtt_client import create_mqtt_client
from services.meshtastic.sender_auth import APPROVED_SENDERS

TELEMETRY_TOPIC = "tranquility/telemetry/device"

# Telemetry field -> (metric name, unit) stored in the measurements table
METRICS = {
    "battery": ("battery_level", "%"),
    "voltage": ("voltage", "V"),
    "channel": ("channel_utilization", "%"),
    "airtime": ("air_util_tx", "%"),
    "uptime_hours": ("uptime", "h"),
    "rssi": ("rssi", "dBm"),
    "snr": ("snr", "dB"),
    # Environment readings, from nodes that have the sensors
    "temperature": ("temperature", "°C"),
    "humidity": ("humidity", "%"),
    "pressure": ("barometric_pressure", "hPa"),
    "light": ("light", "lx"),
}

# How long to wait before retrying when the database is unreachable
DB_RETRY_SECONDS = 5

# Readings wait here until they are written, so a database restart loses nothing
MAX_PENDING = 10000
pending = queue.Queue(maxsize=MAX_PENDING)

# Optional: URL of an outside monitor (Healthchecks.io) that alerts when pings stop
STORAGE_HEALTHCHECK_PING_URL = os.getenv("STORAGE_HEALTHCHECK_PING_URL")

# Ping at most this often, so clearing a backlog does not send a flood of pings
HEARTBEAT_MIN_SECONDS = 60
last_heartbeat = None


def on_mqtt_connect(client, userdata, flags, reason_code, properties):
    if reason_code == 0:
        print("[MQTT] Storage service connected")
        client.subscribe(TELEMETRY_TOPIC, qos=1)
    else:
        print(f"[MQTT] Connection failed: {reason_code}")


def on_mqtt_disconnect(client, userdata, disconnect_flags, reason_code, properties):
    print(f"[MQTT] Storage service disconnected: {reason_code}")


def on_mqtt_message(client, userdata, message):
    # An uncaught error here would kill the MQTT thread
    try:
        record = json.loads(message.payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        print("[MQTT] Invalid JSON received")
        return

    if not isinstance(record, dict) or not isinstance(record.get("sender"), str):
        print("[MQTT] Ignoring payload without a sender")
        return

    # Stamp the reading now, so a slow database does not shift its time
    item = (datetime.now(timezone.utc), record)

    try:
        pending.put_nowait(item)
    except queue.Full:
        # Database has been down a long time: drop the oldest reading
        try:
            pending.get_nowait()
        except queue.Empty:
            pass
        pending.put_nowait(item)
        print("[Storage] Backlog full, dropped the oldest reading")


def build_rows(record):
    # Turn one telemetry record into (metric, value, unit) rows
    rows = []

    for field, (metric, unit) in METRICS.items():
        value = record.get(field)

        # bool is a kind of int in Python, so rule it out first
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if not math.isfinite(value):
            continue

        rows.append((metric, float(value), unit))

    return rows


def connect_db():
    return psycopg.connect(
        host=os.getenv("POSTGRES_HOST", "127.0.0.1"),
        port=os.getenv("POSTGRES_PORT", "5432"),
        dbname=os.environ["POSTGRES_DB"],
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        connect_timeout=10,
    )


def get_device_id(conn, device_ids, sender):
    if sender in device_ids:
        return device_ids[sender]

    # Register the node the first time we see it; keep any existing row as is
    conn.execute(
        """
        INSERT INTO devices (device_uid, name, device_type, manufacturer)
        VALUES (%s, %s, 'meshtastic_node', 'Meshtastic')
        ON CONFLICT (device_uid) DO NOTHING
        """,
        (sender, APPROVED_SENDERS.get(sender, sender)),
    )
    row = conn.execute(
        "SELECT id FROM devices WHERE device_uid = %s", (sender,)
    ).fetchone()

    device_ids[sender] = row[0]
    return row[0]


def store_reading(conn, device_ids, received_at, record):
    rows = build_rows(record)
    if not rows:
        return 0

    # One transaction: a reading is stored completely or not at all
    with conn.transaction():
        device_id = get_device_id(conn, device_ids, record["sender"])

        with conn.cursor() as cursor:
            cursor.executemany(
                """
                INSERT INTO measurements (time, device_id, metric, value, unit)
                VALUES (%s, %s, %s, %s, %s)
                """,
                [
                    (received_at, device_id, metric, value, unit)
                    for metric, value, unit in rows
                ],
            )

    return len(rows)


def send_heartbeat():
    # Tell the outside monitor that readings are reaching the database.
    # If writes stop for any reason, the pings stop and the monitor alerts.
    global last_heartbeat

    if not STORAGE_HEALTHCHECK_PING_URL:
        return

    now = time.monotonic()
    if last_heartbeat is not None and now - last_heartbeat < HEARTBEAT_MIN_SECONDS:
        return
    last_heartbeat = now

    try:
        with urllib.request.urlopen(STORAGE_HEALTHCHECK_PING_URL, timeout=10):
            pass
    except OSError as error:
        # Covers refused connections, timeouts and HTTP error replies
        print(f"[Heartbeat] Ping failed: {error!r}")


def close_quietly(conn):
    if conn is not None:
        try:
            conn.close()
        except psycopg.Error:
            pass


def run_storage_loop():
    conn = None
    device_ids = {}
    item = None

    while True:
        # Keep the current reading until it is safely written
        if item is None:
            try:
                item = pending.get(timeout=1)
            except queue.Empty:
                continue

        received_at, record = item

        try:
            if conn is None or conn.closed:
                conn = connect_db()
                print("[DB] Connected")

            count = store_reading(conn, device_ids, received_at, record)
            print(f"[DB] Stored {count} measurement(s) from {record['sender']}")
            item = None

            # Only ping when something was really written
            if count > 0:
                send_heartbeat()

        except (psycopg.OperationalError, psycopg.InterfaceError) as error:
            # Database unreachable: keep the reading and try again shortly
            print(
                f"[DB] Unavailable, retrying in {DB_RETRY_SECONDS}s "
                f"({pending.qsize()} waiting): {error!r}"
            )
            close_quietly(conn)
            conn = None
            time.sleep(DB_RETRY_SECONDS)

        except psycopg.Error as error:
            # The database refused this reading; retrying would block the rest
            print(f"[DB] Dropping reading from {record['sender']}: {error!r}")
            device_ids.pop(record["sender"], None)
            item = None


if __name__ == "__main__":
    mqtt_client = None

    try:
        mqtt_client = create_mqtt_client("tranquility-storage")
        mqtt_client.on_connect = on_mqtt_connect
        mqtt_client.on_disconnect = on_mqtt_disconnect
        mqtt_client.on_message = on_mqtt_message
        # connect_async lets loop_start keep retrying if the broker is down
        mqtt_client.connect_async("127.0.0.1", 1883, 60)
        mqtt_client.loop_start()

        run_storage_loop()
    except KeyboardInterrupt:
        print("Shutdown requested")
    finally:
        if mqtt_client is not None:
            mqtt_client.disconnect()
            mqtt_client.loop_stop()
