from .sender_auth import is_approved
def process_packet(packet):
    if packet is None:
        return
        
    packet_type = packet.get("decoded", {}).get("portnum")
    sender = packet.get("fromId") or packet.get("from")
    if isinstance(sender, int):
        sender = f"!{sender:08x}"
    if packet_type == "TELEMETRY_APP":
        if not is_approved(sender):
            print(f"[Auth] Rejected packet from {sender}")
            return None
        receiver = packet.get("toId", "Missing")
        rssi = packet.get("rxRssi")
        snr = packet.get("rxSnr")
        telemetry = packet.get("decoded", {}).get("telemetry", {})
        metrics = telemetry.get("deviceMetrics", {})
        if not metrics:
            # Environment, power and other telemetry share this packet type
            kinds = ", ".join(key for key in telemetry if key != "time") or "nothing"
            print(f"[Packet] Telemetry from {sender} has no device metrics (it has: {kinds})")
            return None
        battery = metrics.get("batteryLevel")
        voltage = metrics.get("voltage")
        channel = metrics.get("channelUtilization")
        airtime = metrics.get("airUtilTx")
        uptime_hours = None
        if metrics.get("uptimeSeconds") is not None:
            uptime_hours = metrics.get("uptimeSeconds") // 3600
        record = {
             "sender": sender,
             "receiver": receiver,
             "rssi": rssi,
             "snr": snr,
             "battery": battery,
             "voltage": voltage,
             "channel": channel,
             "airtime": airtime,
             "uptime_hours": uptime_hours
        }
        return record
    else:
        # Say who sent it, so the log shows which nodes the radio can hear
        print(f"[Packet] {packet_type} from {sender}")