import os
import re

# A Meshtastic node ID: an exclamation mark and eight hex digits
NODE_ID = re.compile(r"![0-9a-f]{8}")


def parse_nodes(text):
    """Read the MESHTASTIC_NODES setting into {node ID: name}.

    The setting is a comma-separated list of ID=Name pairs:
        !a1b2c3d4=Home Gateway,!e5f6a7b8=Bee Yard
    The name is optional; a node without one is shown by its ID.
    """
    nodes = {}

    # .env files are read by several tools, and some leave the quotes on
    text = (text or "").strip().strip('"').strip("'")

    for entry in text.split(","):
        entry = entry.strip()
        if not entry:
            continue

        node_id, _, name = entry.partition("=")
        node_id = node_id.strip().lower()
        name = name.strip()

        if not NODE_ID.fullmatch(node_id):
            print(f"[Auth] Ignoring '{entry}' in MESHTASTIC_NODES: not a node ID like !a1b2c3d4")
            continue

        nodes[node_id] = name or node_id

    return nodes


# Only these nodes are accepted, so a stranger's node on the same mesh cannot
# add readings. With nothing listed, nothing is accepted.
APPROVED_SENDERS = parse_nodes(os.getenv("MESHTASTIC_NODES"))


def is_approved(sender):
    return sender in APPROVED_SENDERS
