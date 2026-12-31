from dataclasses import dataclass

# A low battery must climb this far above the limit before it counts as
# recovered, so a reading that hovers around the limit does not alert twice
BATTERY_RECOVERY_MARGIN = 5


@dataclass(frozen=True)
class AlertSettings:
    # A node is reported as gone quiet after this long without a reading
    offline_seconds: float = 3600
    # Battery percentage at or below which a node is reported as low
    low_battery_percent: float = 20
    # Node IDs that never raise alerts
    muted: frozenset = frozenset()


def node_label(sender, names):
    name = names.get(sender)
    if name:
        return f"**{name}** (`{sender}`)"
    return f"**{sender}**"


def battery_is_low(battery, was_low, settings):
    # bool is a kind of int in Python, so rule it out first
    if isinstance(battery, bool) or not isinstance(battery, (int, float)):
        # No usable reading: keep whatever we knew before
        return was_low

    # Meshtastic uses values above 100 for external power
    if battery > 100:
        return False
    if battery <= settings.low_battery_percent:
        return True
    if was_low and battery < settings.low_battery_percent + BATTERY_RECOVERY_MARGIN:
        return True
    return False


def check_nodes(state, nodes, now, listening_since, settings, names=None):
    """Compare each node with what was last reported and list what changed.

    state: {sender: {"offline": bool, "low_battery": bool}}, as last saved
    nodes: {sender: (last heard time or None, battery reading or None)}
    listening_since: when the bot last started receiving telemetry without a
        break, or None if it is not receiving right now

    Returns a list of (sender, field, new value, message). The message is None
    when the change should be recorded without telling anyone. Nothing in
    state is changed here; the caller applies each change once its message
    has been sent, so a failed send is tried again on the next check.
    """
    names = names or {}
    changes = []

    # Silence only means something if the bot was listening the whole time.
    # After a restart or a broker outage, wait a full window before judging.
    listened_long_enough = (
        listening_since is not None
        and (now - listening_since).total_seconds() > settings.offline_seconds
    )

    for sender in sorted(nodes):
        if sender in settings.muted:
            continue

        heard_at, battery = nodes[sender]
        known = state.get(sender)
        label = node_label(sender, names)

        quiet = (
            heard_at is not None
            and (now - heard_at).total_seconds() > settings.offline_seconds
        )

        if known is None:
            # First time this node is seen: note how it is now, without an
            # alert, so a node that was already quiet does not raise one
            changes.append((sender, "offline", quiet, None))
            changes.append(
                (sender, "low_battery", battery_is_low(battery, False, settings), None)
            )
            continue

        was_offline = known.get("offline", False)
        if not was_offline and quiet and listened_long_enough:
            changes.append((
                sender, "offline", True,
                f"🔴 {label} has gone quiet. Last heard <t:{int(heard_at.timestamp())}:R>.",
            ))
        elif was_offline and heard_at is not None and not quiet:
            changes.append((sender, "offline", False, f"🟢 {label} is reporting again."))

        was_low = known.get("low_battery", False)
        low = battery_is_low(battery, was_low, settings)
        if low and not was_low:
            changes.append((
                sender, "low_battery", True,
                f"🪫 {label} battery is low: {battery:g}%.",
            ))
        elif was_low and not low:
            if battery > 100:
                detail = "it is on external power"
            else:
                detail = f"now {battery:g}%"
            changes.append((
                sender, "low_battery", False,
                f"🔋 {label} battery has recovered: {detail}.",
            ))

    return changes
