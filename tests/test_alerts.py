import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from services.discord import alerts
from services.discord import main as bot

NOW = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
NODE = "!abc12345"
SETTINGS = alerts.AlertSettings(offline_seconds=3600, low_battery_percent=20)

# The bot has been receiving telemetry for a long time
LONG_AGO = NOW - timedelta(days=1)


def minutes_ago(minutes):
    return NOW - timedelta(minutes=minutes)


def check(state, heard_minutes_ago=5, battery=80, listening_since=LONG_AGO, settings=SETTINGS):
    nodes = {NODE: (minutes_ago(heard_minutes_ago), battery)}
    return alerts.check_nodes(state, nodes, NOW, listening_since, settings)


def apply(state, changes):
    for sender, field, value, _ in changes:
        state.setdefault(sender, {})[field] = value


def messages(changes):
    return [message for _, _, _, message in changes if message is not None]


def healthy():
    return {NODE: {"offline": False, "low_battery": False}}


# --- First sight ------------------------------------------------------------

def test_a_new_node_is_recorded_without_an_alert():
    state = {}

    changes = check(state, heard_minutes_ago=5000, battery=5)
    apply(state, changes)

    assert messages(changes) == []
    assert state == {NODE: {"offline": True, "low_battery": True}}


# --- Going quiet ------------------------------------------------------------

def test_node_that_goes_quiet_raises_one_alert():
    state = healthy()

    changes = check(state, heard_minutes_ago=61)
    apply(state, changes)

    assert len(messages(changes)) == 1
    assert "has gone quiet" in messages(changes)[0]
    assert state[NODE]["offline"] is True
    # Checking again says nothing more
    assert check(state, heard_minutes_ago=62) == []


def test_node_inside_the_window_is_left_alone():
    assert check(healthy(), heard_minutes_ago=59) == []


def test_node_reporting_again_raises_a_recovery():
    state = {NODE: {"offline": True, "low_battery": False}}

    changes = check(state, heard_minutes_ago=1)

    assert messages(changes) == [f"🟢 **{NODE}** is reporting again."]


def test_silence_is_not_trusted_right_after_the_bot_starts_listening():
    # A restart or broker outage: the node looks quiet only because the bot
    # was not listening
    changes = check(healthy(), heard_minutes_ago=90, listening_since=minutes_ago(10))

    assert changes == []


def test_silence_is_not_trusted_while_the_bot_is_not_listening():
    assert check(healthy(), heard_minutes_ago=90, listening_since=None) == []


def test_recovery_is_reported_even_right_after_a_restart():
    state = {NODE: {"offline": True, "low_battery": False}}

    changes = check(state, heard_minutes_ago=1, listening_since=minutes_ago(2))

    assert len(messages(changes)) == 1


# --- Battery ----------------------------------------------------------------

def test_low_battery_raises_one_alert():
    state = healthy()

    changes = check(state, battery=20)
    apply(state, changes)

    assert messages(changes) == [f"🪫 **{NODE}** battery is low: 20%."]
    assert check(state, battery=18) == []


def test_battery_hovering_at_the_limit_does_not_alert_again():
    state = {NODE: {"offline": False, "low_battery": True}}

    assert check(state, battery=23) == []


def test_battery_recovery_is_reported():
    state = {NODE: {"offline": False, "low_battery": True}}

    assert messages(check(state, battery=60)) == [
        f"🔋 **{NODE}** battery has recovered: now 60%."
    ]


def test_external_power_counts_as_recovered():
    state = {NODE: {"offline": False, "low_battery": True}}

    assert "external power" in messages(check(state, battery=101))[0]


@pytest.mark.parametrize("battery", [None, "low", True])
def test_missing_battery_reading_changes_nothing(battery):
    assert check(healthy(), battery=battery) == []
    assert check({NODE: {"offline": False, "low_battery": True}}, battery=battery) == []


# --- Muting and names -------------------------------------------------------

def test_muted_node_never_alerts():
    settings = alerts.AlertSettings(muted=frozenset({NODE}))

    assert check(healthy(), heard_minutes_ago=5000, battery=1, settings=settings) == []
    assert check({}, settings=settings) == []


def test_alert_uses_the_node_name_when_there_is_one():
    nodes = {NODE: (minutes_ago(61), 80)}

    changes = alerts.check_nodes(healthy(), nodes, NOW, LONG_AGO, SETTINGS, {NODE: "Yard Gateway"})

    assert messages(changes)[0].startswith(f"🔴 **Yard Gateway** (`{NODE}`) has gone quiet")


# --- Sending from the bot ---------------------------------------------------

class FakeChannel:
    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    async def send(self, message):
        if self.fail:
            raise RuntimeError("Discord is unreachable")
        self.sent.append(message)


@pytest.fixture
def running_bot(tmp_path, monkeypatch):
    # The bot with one node that has been quiet for two hours
    state_file = tmp_path / "alert_state.json"
    monkeypatch.setattr(bot, "ALERT_STATE_FILE", str(state_file))
    monkeypatch.setattr(bot, "ALERTS_ENABLED", True)
    monkeypatch.setattr(bot, "ALERT_SETTINGS", SETTINGS)
    monkeypatch.setattr(bot, "alert_state", healthy())
    monkeypatch.setattr(bot, "latest_telemetry", {NODE: {"sender": NODE, "battery": 80}})
    monkeypatch.setattr(
        bot, "last_heard", {NODE: bot.discord.utils.utcnow() - timedelta(hours=2)}
    )
    monkeypatch.setattr(
        bot, "listening_since", bot.discord.utils.utcnow() - timedelta(days=1)
    )
    return state_file


def use_channel(monkeypatch, channel):
    monkeypatch.setattr(bot.discord_client, "get_channel", lambda channel_id: channel)


def test_bot_sends_the_alert_and_remembers_it(running_bot, monkeypatch):
    channel = FakeChannel()
    use_channel(monkeypatch, channel)

    asyncio.run(bot.send_node_alerts())
    asyncio.run(bot.send_node_alerts())

    assert len(channel.sent) == 1
    assert json.loads(running_bot.read_text())[NODE]["offline"] is True


def test_failed_send_is_tried_again_next_time(running_bot, monkeypatch):
    use_channel(monkeypatch, FakeChannel(fail=True))
    with pytest.raises(RuntimeError):
        asyncio.run(bot.send_node_alerts())
    assert bot.alert_state[NODE]["offline"] is False

    working = FakeChannel()
    use_channel(monkeypatch, working)
    asyncio.run(bot.send_node_alerts())

    assert len(working.sent) == 1


def test_missing_alert_channel_keeps_the_alert_for_later(running_bot, monkeypatch):
    use_channel(monkeypatch, None)

    asyncio.run(bot.send_node_alerts())

    assert bot.alert_state[NODE]["offline"] is False


def test_alerts_can_be_switched_off(running_bot, monkeypatch):
    channel = FakeChannel()
    use_channel(monkeypatch, channel)
    monkeypatch.setattr(bot, "ALERTS_ENABLED", False)

    asyncio.run(bot.send_node_alerts())

    assert channel.sent == []
