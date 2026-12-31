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
        (600, "🟡 Stale", discord.Color.yellow()),
        (3600, "🔴 Offline", discord.Color.red()),
    ],
)
def test_node_status_follows_how_long_ago_it_was_heard(seconds_ago, status, color):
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
