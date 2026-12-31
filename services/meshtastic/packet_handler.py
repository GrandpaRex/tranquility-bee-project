from .sender_auth import is_approved

# Meshtastic's name for an environment reading -> the name used in our records.
# A node only sends the readings its sensors can take.
ENVIRONMENT_FIELDS = {
    "temperature": "temperature",
    "relativeHumidity": "humidity",
    "barometricPressure": "pressure",
    "lux": "light",
}


def process_packet(packet):
    if packet is None:
        return

    decoded = packet.get("decoded", {})
    packet_type = decoded.get("portnum")
    sender = packet.get("fromId") or packet.get("from")
    if isinstance(sender, int):
        sender = f"!{sender:08x}"

    if packet_type != "TELEMETRY_APP":
        # Say who sent it, so the log shows which nodes the radio can hear
        print(f"[Packet] {packet_type} from {sender}")
        return None

    if not is_approved(sender):
        print(f"[Auth] Rejected packet from {sender}")
        return None

    # Every record says who sent it and how well it was received
    record = {
        "sender": sender,
        "receiver": packet.get("toId", "Missing"),
        "rssi": packet.get("rxRssi"),
        "snr": packet.get("rxSnr"),
    }

    # A telemetry packet carries one kind of reading at a time
    telemetry = decoded.get("telemetry", {})

    metrics = telemetry.get("deviceMetrics", {})
    if metrics:
        uptime_hours = None
        if metrics.get("uptimeSeconds") is not None:
            uptime_hours = metrics.get("uptimeSeconds") // 3600
        record.update({
            "battery": metrics.get("batteryLevel"),
            "voltage": metrics.get("voltage"),
            "channel": metrics.get("channelUtilization"),
            "airtime": metrics.get("airUtilTx"),
            "uptime_hours": uptime_hours,
        })
        return record

    environment = telemetry.get("environmentMetrics", {})
    readings = {
        ours: environment[theirs]
        for theirs, ours in ENVIRONMENT_FIELDS.items()
        if environment.get(theirs) is not None
    }
    if readings:
        record.update(readings)
        return record

    # "raw" is the library's own copy of the packet, not a reading
    kinds = ", ".join(key for key in telemetry if key not in ("time", "raw")) or "nothing"
    print(f"[Packet] Telemetry from {sender} has nothing we store (it has: {kinds})")
    return None
