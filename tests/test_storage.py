import json
import queue
from types import SimpleNamespace

import pytest

from services.storage import main as storage


def message(payload):
    # Stands in for the message object paho hands to on_mqtt_message
    if not isinstance(payload, bytes):
        payload = json.dumps(payload).encode("utf-8")
    return SimpleNamespace(payload=payload)


@pytest.fixture
def pending(monkeypatch):
    # A small private queue, so tests never share readings
    fresh = queue.Queue(maxsize=2)
    monkeypatch.setattr(storage, "pending", fresh)
    return fresh


def test_build_rows_maps_fields_to_metrics_and_units():
    rows = storage.build_rows({"sender": "!abc", "battery": 95, "voltage": 4.1, "rssi": -71})

    assert rows == [
        ("battery_level", 95.0, "%"),
        ("voltage", 4.1, "V"),
        ("rssi", -71.0, "dBm"),
    ]


def test_build_rows_stores_environment_readings():
    record = {"sender": "!abc", "temperature": -3.5, "humidity": 48, "pressure": 1013.2, "light": 0}

    assert storage.build_rows(record) == [
        ("temperature", -3.5, "°C"),
        ("humidity", 48.0, "%"),
        ("barometric_pressure", 1013.2, "hPa"),
        ("light", 0.0, "lx"),
    ]


def test_build_rows_skips_values_that_are_not_real_numbers():
    record = {
        "battery": None,
        "voltage": "4.1",
        "channel": True,
        "airtime": float("nan"),
        "snr": float("inf"),
        "unknown_field": 7,
    }

    assert storage.build_rows(record) == []


def test_valid_message_is_queued_with_a_timestamp(pending):
    storage.on_mqtt_message(None, None, message({"sender": "!abc", "battery": 95}))

    received_at, record = pending.get_nowait()
    assert record == {"sender": "!abc", "battery": 95}
    assert received_at.tzinfo is not None


@pytest.mark.parametrize(
    "payload",
    [
        b"not json",
        b"\xff\xfe",
        [1, 2, 3],
        {"battery": 95},
        {"sender": 12345},
    ],
)
def test_bad_messages_are_ignored(pending, payload):
    storage.on_mqtt_message(None, None, message(payload))

    assert pending.empty()


def test_full_backlog_drops_the_oldest_reading(pending):
    for number in (1, 2, 3):
        storage.on_mqtt_message(None, None, message({"sender": "!abc", "battery": number}))

    kept = [pending.get_nowait()[1]["battery"] for _ in range(pending.qsize())]
    assert kept == [2, 3]
