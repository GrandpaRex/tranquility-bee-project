import meshtastic
import meshtastic.serial_interface
from pubsub import pub
from services.meshtastic.packet_handler import process_packet
from services.meshtastic.mqtt_publisher import serialize_telemetry
from services.common.mqtt_client import create_mqtt_client
from services.meshtastic.sender_auth import APPROVED_SENDERS
import os
import sys
import threading

# Where the radio is plugged in. Boards with a different USB chip show up
# under another name, such as /dev/ttyUSB0.
SERIAL_PORT = (os.getenv("MESHTASTIC_SERIAL_PORT") or "").strip() or "/dev/ttyACM0"

# Set when the library reports that the link to the radio is gone
connection_lost = threading.Event()

def on_connection_lost(interface):
    print("[Meshtastic] Connection to the radio was lost")
    connection_lost.set()

def on_receive(packet, interface, mqtt_client):
    record = process_packet(packet)
    if record is not None:
        message = serialize_telemetry(record)
        result = mqtt_client.publish(
            "tranquility/telemetry/device",
            message,
            qos=1
        )
        print(f"[MQTT] Publish queued: {result.rc}")
    
def serial_interface():
    serialInterface = meshtastic.serial_interface.SerialInterface(devPath=SERIAL_PORT)
    return serialInterface

def shutdown(connection):
    if connection is not None:
        # Closing a radio that has already gone away can fail; that is fine
        try:
            connection.close()
            print("THG1 connection closed")
        except Exception as error:
            print(f"THG1 close failed: {error}")
    
def print_approved_nodes():
    if APPROVED_SENDERS:
        names = ", ".join(f"{name} ({node})" for node, name in APPROVED_SENDERS.items())
        print(f"[Auth] Accepting readings from {len(APPROVED_SENDERS)} node(s): {names}")
    else:
        print(
            "[Auth] MESHTASTIC_NODES is not set, so every reading will be rejected. "
            "Add your node IDs to .env and restart the services."
        )

if __name__ == '__main__':
    print_approved_nodes()
    connection = None
    mqtt_client = None
    # A non-zero exit code tells systemd the collector failed, so it restarts it
    exit_code = 0
    
    try:
        mqtt_client = create_mqtt_client("tranquility-thg1")
        mqtt_client.connect("127.0.0.1", 1883, 60)
        mqtt_client.loop_start()
        def receive_callback(packet, interface):
            on_receive(packet, interface, mqtt_client)
            
        pub.subscribe(receive_callback, "meshtastic.receive")
        pub.subscribe(on_connection_lost, "meshtastic.connection.lost")
        connection = serial_interface()
        # wait() returns True as soon as the radio connection is lost
        while not connection_lost.wait(1):
            pass
        exit_code = 1
    except KeyboardInterrupt:
        print("Shutdown requested")
    except Exception as error:
        print(f"THG1 error: {error}")
        exit_code = 1
    finally:
        if mqtt_client is not None:
            mqtt_client.disconnect()
            mqtt_client.loop_stop()
        shutdown(connection)

    sys.exit(exit_code)
