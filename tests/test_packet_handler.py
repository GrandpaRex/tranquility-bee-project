from services.meshtastic.packet_handler import process_packet
from services.meshtastic.sender_auth import APPROVED_SENDERS, is_approved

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


def test_telemetry_without_device_metrics_is_ignored():
    # Environment and power telemetry arrive on the same port
    packet = telemetry_packet()
    packet["decoded"]["telemetry"] = {"environmentMetrics": {"temperature": 21.5}}

    assert process_packet(packet) is None


def test_other_packets_are_ignored():
    assert process_packet(None) is None
    assert process_packet({}) is None
    assert process_packet({"decoded": {"portnum": "TEXT_MESSAGE_APP"}}) is None
    assert process_packet({"decoded": {"portnum": "POSITION_APP"}}) is None


def test_is_approved():
    assert is_approved(APPROVED)
    assert not is_approved("!deadbeef")
    assert not is_approved(None)
