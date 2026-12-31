import os

# pytest loads this file before any test module, so it runs before the
# services are imported and read their settings.
#
# The deploy job runs these tests on the real server, with the real .env
# loaded. Remove anything that could reach a live service, so no test can
# ping a monitor, copy a backup off the machine or log in to Discord.
for name in list(os.environ):
    if name.endswith("_PING_URL"):
        del os.environ[name]

for name in ("BACKUP_COPY_TO", "DISCORD_BOT_TOKEN"):
    os.environ.pop(name, None)

# Test against the default alert settings, not this server's own choices
for name in list(os.environ):
    if name.startswith("DISCORD_ALERT"):
        del os.environ[name]

# A fixed node list, whatever this server's own list is
os.environ["MESHTASTIC_NODES"] = "!a1b2c3d4=Test Gateway,!e5f6a7b8=Test Yard Node"

# The Discord bot refuses to import without a status channel
os.environ["DISCORD_STATUS_CHANNEL_ID"] = "1"
os.environ.pop("DISCORD_STATUS_MESSAGE_ID", None)
