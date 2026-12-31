import asyncio
from datetime import timedelta
from types import SimpleNamespace

import discord
import pytest

from services.discord import main as bot

NODE = "!abc12345"


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    # Each test starts with no nodes known
    monkeypatch.setattr(bot, "latest_telemetry", {})
    monkeypatch.setattr(bot, "last_heard", {})


def heard(seconds_ago):
    bot.last_heard[NODE] = discord.utils.utcnow() - timedelta(seconds=seconds_ago)


def field(embed, name):
    return next(item.value for item in embed.fields if item.name == name)


@pytest.mark.parametrize(
    "seconds_ago, status, color",
    [
        (10, "🟢 Online", discord.Color.green()),
        # A node on a 30 minute timer is still online just before its next reading
        (35 * 60, "🟢 Online", discord.Color.green()),
        (50 * 60, "🟡 Stale", discord.Color.yellow()),
        (70 * 60, "🔴 Offline", discord.Color.red()),
    ],
)
def test_node_status_follows_how_long_ago_it_was_heard(monkeypatch, seconds_ago, status, color):
    # Red after an hour of silence, the same as the alert
    monkeypatch.setattr(bot, "ALERT_SETTINGS", bot.alerts.AlertSettings(offline_seconds=3600))
    heard(seconds_ago)

    embed = bot.build_node_embed(NODE, {"battery": 95, "voltage": 4.1})

    assert field(embed, "Status") == status
    assert embed.color == color


def test_node_never_heard_is_unknown():
    embed = bot.build_node_embed(NODE, {})

    assert field(embed, "Status") == "⚪ Unknown"
    assert "Last Heard: Unknown" in field(embed, "Telemetry")


@pytest.mark.parametrize(
    "battery, shown",
    [
        (95, "Battery: 95%"),
        (101, "Battery: External Power"),
        (None, "Battery: Unknown"),
    ],
)
def test_battery_display(battery, shown):
    heard(10)

    embed = bot.build_node_embed(NODE, {"battery": battery, "voltage": None})

    assert shown in field(embed, "Telemetry")
    assert "Voltage: Unknown" in field(embed, "Telemetry")


def test_store_telemetry_tracks_the_node():
    bot.store_telemetry({"sender": NODE, "battery": 95})

    assert bot.latest_telemetry[NODE]["battery"] == 95
    assert NODE in bot.last_heard


def test_environment_message_does_not_wipe_the_battery_reading():
    # Battery and environment readings arrive in separate messages
    bot.store_telemetry({"sender": NODE, "battery": 95, "voltage": 4.1})
    bot.store_telemetry({"sender": NODE, "temperature": 21.5})
    bot.store_telemetry({"sender": NODE, "battery": 94, "voltage": None})

    assert bot.latest_telemetry[NODE] == {
        "sender": NODE,
        "battery": 94,
        "voltage": 4.1,
        "temperature": 21.5,
    }


def test_environment_readings_are_shown_when_a_node_has_them():
    heard(10)

    embed = bot.build_node_embed(
        NODE, {"battery": 95, "temperature": 20.0, "humidity": 48.4, "light": 0}
    )

    assert field(embed, "Environment") == (
        "Temperature: 20.0 °C (68.0 °F)\nHumidity: 48%\nLight: 0 lx"
    )


def test_environment_field_is_left_out_for_a_node_without_sensors():
    heard(10)

    embed = bot.build_node_embed(NODE, {"battery": 95, "voltage": 4.1})

    assert "Environment" not in [item.name for item in embed.fields]


def test_saved_rows_are_restored_from_the_database():
    older = discord.utils.utcnow() - timedelta(minutes=40)
    newer = discord.utils.utcnow() - timedelta(minutes=5)

    count = bot.restore_saved_rows([
        (NODE, "battery_level", older, 95.0),
        (NODE, "voltage", older, 4.125),
        (NODE, "temperature", newer, 21.5),
        (NODE, "rssi", older, -71.0),
        ("!other000", "battery_level", older, 101.0),
    ])

    assert count == 2
    assert bot.latest_telemetry[NODE] == {
        "sender": NODE,
        "battery": 95,
        "voltage": 4.125,
        "temperature": 21.5,
    }
    # The newest reading of any kind decides when the node was last heard
    assert bot.last_heard[NODE] == newer
    assert bot.latest_telemetry["!other000"]["battery"] == 101


def test_store_telemetry_ignores_records_without_a_sender():
    bot.store_telemetry({"battery": 95})

    assert bot.latest_telemetry == {}
    assert bot.last_heard == {}


@pytest.mark.parametrize("payload", [b"not json", b"\xff\xfe", b"[1, 2]"])
def test_bad_mqtt_messages_do_not_raise(payload):
    # An error here would kill the MQTT thread and freeze the embeds
    bot.on_mqtt_message(None, None, SimpleNamespace(payload=payload))

    assert bot.latest_telemetry == {}


@pytest.mark.parametrize(
    "connected, ever_connected, status",
    [
        (True, True, "🟢 Operational"),
        (False, False, "🟡 Starting Up"),
        (False, True, "🟠 Degraded"),
    ],
)
def test_bot_embed_reflects_the_mqtt_connection(monkeypatch, connected, ever_connected, status):
    monkeypatch.setattr(bot, "mqtt_connected", connected)
    monkeypatch.setattr(bot, "mqtt_ever_connected", ever_connected)

    assert field(bot.build_bot_embed(), "Status") == status


class FakeMessage:
    def __init__(self, message_id):
        self.id = message_id
        self.edits = 0

    async def edit(self, embed):
        self.edits += 1


class FakeStatusChannel:
    def __init__(self, existing=None):
        self.existing = existing
        self.sent = []

    async def fetch_message(self, message_id):
        if self.existing is None or self.existing.id != message_id:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "gone")
        return self.existing

    async def send(self, embed):
        message = FakeMessage(4242)
        self.sent.append(message)
        return message


@pytest.fixture
def status_file(tmp_path, monkeypatch):
    path = tmp_path / "status_message_id.txt"
    monkeypatch.setattr(bot, "STATUS_MESSAGE_FILE", str(path))
    return path


def test_first_run_posts_a_status_message_and_remembers_it(status_file, monkeypatch):
    monkeypatch.setattr(bot, "message_id", None)
    channel = FakeStatusChannel()

    asyncio.run(bot.update_bot_message(channel, bot.build_bot_embed()))

    assert len(channel.sent) == 1
    assert bot.message_id == 4242
    assert status_file.read_text() == "4242"


def test_existing_status_message_is_edited_in_place(status_file, monkeypatch):
    existing = FakeMessage(77)
    monkeypatch.setattr(bot, "message_id", 77)
    channel = FakeStatusChannel(existing)

    asyncio.run(bot.update_bot_message(channel, bot.build_bot_embed()))

    assert existing.edits == 1
    assert channel.sent == []
    assert not status_file.exists()


def test_deleted_status_message_is_posted_again(status_file, monkeypatch):
    monkeypatch.setattr(bot, "message_id", 77)
    channel = FakeStatusChannel()

    asyncio.run(bot.update_bot_message(channel, bot.build_bot_embed()))

    assert len(channel.sent) == 1
    assert bot.message_id == 4242
