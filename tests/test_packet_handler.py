from services.meshtastic.packet_handler import process_packet
from services.meshtastic.sender_auth import APPROVED_SENDERS, is_approved, parse_nodes

# Any approved node will do; the tests should not care which ones exist
APPROVED = next(iter(APPROVED_SENDERS))


def telemetry_packet(sender=APPROVED, **metrics):
    return {
        "fromId": sender,
        "toId": "^all",
        "rxRssi": -71,
        "rxSnr": 6.5,
        "decoded": {
            "portnum": "TELEMETRY_APP",
            "telemetry": {"deviceMetrics": metrics},
        },
    }


def test_approved_telemetry_becomes_a_record():
    packet = telemetry_packet(
        batteryLevel=95,
        voltage=4.1,
        channelUtilization=3.2,
        airUtilTx=0.4,
        uptimeSeconds=7300,
    )

    assert process_packet(packet) == {
        "sender": APPROVED,
        "receiver": "^all",
        "rssi": -71,
        "snr": 6.5,
        "battery": 95,
        "voltage": 4.1,
        "channel": 3.2,
        "airtime": 0.4,
        "uptime_hours": 2,
    }


def test_missing_metrics_are_none():
    record = process_packet(telemetry_packet(batteryLevel=50))

    assert record["battery"] == 50
    assert record["voltage"] is None
    assert record["uptime_hours"] is None


def test_numeric_sender_is_turned_into_a_node_id():
    packet = telemetry_packet(batteryLevel=95)
    del packet["fromId"]
    packet["from"] = int(APPROVED[1:], 16)

    assert process_packet(packet)["sender"] == APPROVED


def test_unapproved_sender_is_rejected():
    assert process_packet(telemetry_packet(sender="!deadbeef", batteryLevel=95)) is None


def environment_packet(**readings):
    packet = telemetry_packet()
    packet["decoded"]["telemetry"] = {"time": 1798675200, "environmentMetrics": readings}
    return packet


def test_environment_readings_become_a_record():
    packet = environment_packet(
        temperature=21.5, relativeHumidity=48.0, barometricPressure=1013.2, lux=320.0
    )

    assert process_packet(packet) == {
        "sender": APPROVED,
        "receiver": "^all",
        "rssi": -71,
        "snr": 6.5,
        "temperature": 21.5,
        "humidity": 48.0,
        "pressure": 1013.2,
        "light": 320.0,
    }


def test_environment_record_only_has_the_readings_the_node_sent():
    record = process_packet(environment_packet(temperature=-3.0, lux=0.0))

    # Freezing and darkness are real readings, not missing ones
    assert record["temperature"] == -3.0
    assert record["light"] == 0.0
    assert "humidity" not in record
    assert "battery" not in record


def test_environment_from_an_unapproved_sender_is_rejected():
    packet = environment_packet(temperature=21.5)
    packet["fromId"] = "!deadbeef"

    assert process_packet(packet) is None


def test_telemetry_with_nothing_we_store_is_ignored():
    # Power, air quality and unknown environment readings share this packet type
    packet = telemetry_packet()
    packet["decoded"]["telemetry"] = {"powerMetrics": {"ch1Voltage": 5.0}}
    assert process_packet(packet) is None

    assert process_packet(environment_packet(gasResistance=12.0)) is None


def test_other_packets_are_ignored():
    assert process_packet(None) is None
    assert process_packet({}) is None
    assert process_packet({"decoded": {"portnum": "TEXT_MESSAGE_APP"}}) is None
    assert process_packet({"decoded": {"portnum": "POSITION_APP"}}) is None


def test_is_approved():
    assert is_approved(APPROVED)
    assert not is_approved("!deadbeef")
    assert not is_approved(None)


# --- The node list setting --------------------------------------------------

def test_node_list_is_read_from_the_setting():
    assert parse_nodes("!a1b2c3d4=Home Gateway,!e5f6a7b8=Bee Yard") == {
        "!a1b2c3d4": "Home Gateway",
        "!e5f6a7b8": "Bee Yard",
    }


def test_node_list_tolerates_quotes_spaces_and_capitals():
    text = '"  !A1B2C3D4 = Home Gateway ,, !e5f6a7b8=Bee Yard, "'

    assert parse_nodes(text) == {
        "!a1b2c3d4": "Home Gateway",
        "!e5f6a7b8": "Bee Yard",
    }


def test_node_without_a_name_is_shown_by_its_id():
    assert parse_nodes("!a1b2c3d4") == {"!a1b2c3d4": "!a1b2c3d4"}


def test_name_may_contain_an_equals_sign():
    assert parse_nodes("!a1b2c3d4=Yard = North") == {"!a1b2c3d4": "Yard = North"}


def test_entries_that_are_not_node_ids_are_ignored(capsys):
    assert parse_nodes("a1b2c3d4=No Mark,!xyz=Bad,!a1b2c3d4=Good") == {"!a1b2c3d4": "Good"}
    assert "Ignoring" in capsys.readouterr().out


def test_empty_setting_accepts_nothing():
    assert parse_nodes(None) == {}
    assert parse_nodes("") == {}
    assert parse_nodes('""') == {}
