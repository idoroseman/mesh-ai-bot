import argparse
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List


def ble_scan() -> None:
    """Print the name and address of every Meshtastic radio advertising over Bluetooth, to put in device.ble."""
    from meshtastic.ble_interface import BLEInterface

    print("🔎 Scanning for Meshtastic Bluetooth radios (10s)...")
    devices = BLEInterface.scan()
    if not devices:
        print("No Meshtastic radios found. Is Bluetooth on in the radio, and is it free (not connected to a phone)?")
    for device in devices:
        print(f"  {device.name}  {device.address}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Meshtastic AI bot")
    parser.add_argument("--config", help="config file for this radio, e.g. config_meshtastic_430 (.json is optional)")
    parser.add_argument("--ble-scan", action="store_true", help="list nearby Meshtastic Bluetooth radios and exit")
    args = parser.parse_args()
    if args.ble_scan:
        ble_scan()
        sys.exit(0)
    if not args.config:
        print("Missing --config: give this radio's config file, e.g. bot_meshtastic.py --config config_meshtastic_430")
        sys.exit(1)
    return args


# config.py loads the --config file as soon as it is imported (by bot and tools too), so check for it first.
# Tests import this module without arguments, so only check when run as a script.
if __name__ == "__main__":
    parse_args()

import meshtastic.ble_interface
import meshtastic.serial_interface
from google.protobuf.json_format import ParseDict
from meshtastic.mesh_interface import MeshInterface
from meshtastic.protobuf import mesh_pb2, portnums_pb2
from pubsub import pub

from bot import MODEL_NAME, bot_names, count_sent, generate_bot_reply, mentioned_names
from config import CONFIG, CONFIG_FILE
import node_telemetry
from status_server import STATUS_PORT, StatusServer
from tools_meshtastic import MeshtasticTools, node_id_of

# Settings come from the file given with --config (e.g. config_meshtastic_430), one per radio. The radio is in
# its "device" section: "connection" is "serial" or "ble", "serial" the port and "ble" the Bluetooth address
DEVICE = CONFIG.get("device", {}) or {}
# e.g. /dev/serial/by-id/usb-Heltec_..., /dev/cu.usbmodem1101 or COM16
MESHTASTIC_PORT = DEVICE.get("serial", "")
# The radio's Bluetooth name or address, e.g. "Meshtastic_6b4e"
MESHTASTIC_BLE = DEVICE.get("ble", "")
# The connection named in the config is the one used; without one, Bluetooth wins when it is set
CONNECTION = DEVICE.get("connection", "").lower()
if CONNECTION == "serial":
    MESHTASTIC_BLE = ""
elif CONNECTION == "ble":
    MESHTASTIC_PORT = ""

# The bot answers every message on these channels unless another user is mentioned; elsewhere only a bot mention.
# A channel is given by its name, e.g. "#bot", or by its index on the radio, e.g. 1
WATCHED_CHANNELS = CONFIG.get("channels", [])

MAX_MESSAGE_BYTES = CONFIG["max_message_bytes"]
MAX_REPLY_PARTS = CONFIG["max_reply_parts"]
PART_DELAY_SECONDS = CONFIG["part_delay_seconds"]

# Seconds to wait for the radio to disconnect on shutdown; a Bluetooth disconnect can hang in BlueZ
CLOSE_TIMEOUT_SECONDS = 10

# Set by main() once the radio is connected; the receive callback needs it
tools: MeshtasticTools | None = None

# The receive callback runs on the radio library's reader thread, so replies are generated on this worker instead,
# one at a time, while the radio keeps receiving
REPLY_WORKER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="reply")


def normalize_channel(name: str | int) -> str:
    return str(name).strip().lstrip("#").lower()


def is_watched(channel_name: str, channel_index: int | None = None) -> bool:
    """Whether the channel is in the config's channels, given there by name or by index."""
    watched = {normalize_channel(c) for c in WATCHED_CHANNELS}
    return normalize_channel(channel_name) in watched or (channel_index is not None and str(channel_index) in watched)


def mentions(text: str, long_name: str = "") -> list[str]:
    """The names a message mentions. A long name can hold spaces, so '@Club Bot' is found by the name itself."""
    found = []
    if long_name and f"@{long_name.lower()}" in text.lower():
        found.append(long_name.lower())
        start = text.lower().index(f"@{long_name.lower()}")
        text = text[:start] + text[start + len(long_name) + 1:]
    return found + mentioned_names(text)


def should_answer(text: str, channel_name: str, is_direct: bool, user: Dict[str, Any] | None = None,
                  channel_index: int | None = None) -> bool:
    """Answer direct messages and watched channels, except channel messages mentioning someone else;
    on any other channel only messages mentioning the bot, e.g. '@bot', '@!e9d66b4e' or its short or long name.
    user is the radio's own user record, with its id, shortName and longName."""
    if not text or not text.strip():
        return False
    if is_direct:
        return True
    user = user or {}
    names = bot_names(user.get("id", ""), user.get("shortName", ""), user.get("longName", ""))
    found = mentions(text, user.get("longName", ""))
    if is_watched(channel_name, channel_index):
        return all(name in names for name in found)
    return any(name in names for name in found)


def send_reply(send: Callable[[str], Any], parts: List[str]) -> None:
    """Send the parts in order, and stop at the first one the radio fails to send."""
    for idx, part in enumerate(parts):
        if idx:
            time.sleep(PART_DELAY_SECONDS)
        print(f"📤 Replying: {part}")
        try:
            send(part)
        except Exception as exc:
            print(f"❌ Error sending reply: {exc!r}")
            tools.counters["send_errors"] += 1
            return
        count_sent(parts, tools)


def answer(text: str, metadata: Dict[str, Any], max_bytes: int, send: Callable[[str], Any]) -> None:
    """Generate the reply and send it; runs on the reply worker."""
    try:
        reply = generate_bot_reply(text, metadata, max_bytes, MAX_REPLY_PARTS, tools)
        send_reply(send, reply)
        tools.counters["replies_sent"] += 1
    except Exception as exc:
        print(f"❌ Error answering message: {exc!r}")


def on_receive_packet(packet: Dict[str, Any], interface: MeshInterface) -> None:
    """Answer direct messages, watched channels and mentions of the bot; the reply is made on the reply worker."""
    try:
        channel = packet.get("channel", 0)
        my_num = interface.myInfo.my_node_num
        # Never the bot's own messages
        if packet.get("from") == my_num:
            return
        decoded = packet.get("decoded", {})
        portnum = decoded.get("portnum")

        if portnum == "TELEMETRY_APP":
            log_telemetry(packet)
        elif portnum == "NODEINFO_APP":
            tools.record_nodeinfo_packet(packet)
        elif portnum == "TEXT_MESSAGE_APP":
            text = packet["decoded"].get("text", "")
            sender = tools.node_name(node_id_of(packet))
            # A message addressed to the bot's node is direct; anything else was sent to the channel
            is_direct = packet.get("to") == my_num
            channel_name = "direct" if is_direct else tools.channel_name(channel)
            print(f"📥 Received on {channel_name} from {sender}: {text}")
            # Who messages the bot privately is not shared with other users
            if is_direct:
                tools.record("direct message")
            else:
                tools.record("channel message", f"from {sender} on {channel_name}")
            tools.counters["messages_received"] += 1

            me = (interface.getMyNodeInfo() or {}).get("user", {}) or {"id": f"!{my_num:08x}"}
            if not should_answer(text, channel_name, is_direct, me, channel):
                return

            metadata = {**packet, "user": sender, "channel": channel_name}
            # On the channel the reply starts with a mention of the sender, written like the apps do: '@!<node id>'
            mention = "" if is_direct else f"@{node_id_of(packet)} "
            if is_direct:
                send = lambda part: interface.sendText(text=part, destinationId=packet["from"])
            else:
                send = lambda part: interface.sendText(text=mention + part, channelIndex=channel)
            REPLY_WORKER.submit(answer, text, metadata, MAX_MESSAGE_BYTES - len(mention), send)
        else:
            tools.record_packet(packet)
    except Exception as exc:
        print(f"❌ Error processing packet: {exc!r}")


def log_telemetry(packet: Dict[str, Any]) -> None:
    """Write the node's readings to the telemetry log, for the graphs tab."""
    node_id = node_id_of(packet)
    user = (tools.radio.nodes or {}).get(node_id, {}).get("user", {})
    try:
        if node_telemetry.log_packet(packet, tools.node_name(node_id), user.get("shortName", ""), node_id):
            print(f"📈 Telemetry logged from {tools.node_name(node_id)}")
    except OSError as exc:
        print(f"❌ Could not write the telemetry log: {exc!r}")


def on_connection_lost(interface: MeshInterface) -> None:
    print("⚠️ Lost the connection to the radio")
    tools.record("radio disconnected")


def on_connection_established(interface: MeshInterface) -> None:
    tools.record("radio connected")


def close_radio(interface: MeshInterface, timeout: float = CLOSE_TIMEOUT_SECONDS) -> bool:
    """Disconnect from the radio, giving up after timeout seconds or a second Ctrl+C; True when it closed."""
    closer = threading.Thread(target=interface.close, name="close-radio", daemon=True)
    closer.start()
    try:
        closer.join(timeout)
    except KeyboardInterrupt:
        pass
    if closer.is_alive():
        print("⚠️ The radio did not disconnect in time; exiting anyway")
        return False
    return True


def connect() -> MeshInterface:
    """Connect to the radio over Bluetooth if a device is set, otherwise over the serial port."""
    if MESHTASTIC_BLE:
        print(f"🔌 Connecting to Meshtastic device {MESHTASTIC_BLE} over Bluetooth...")
        return meshtastic.ble_interface.BLEInterface(MESHTASTIC_BLE)
    print(f"🔌 Connecting to Meshtastic device on {MESHTASTIC_PORT}...")
    return meshtastic.serial_interface.SerialInterface(devPath=MESHTASTIC_PORT)


def announce(interface: MeshInterface, user: Dict[str, Any]) -> None:
    """Broadcast the radio's node info right away, instead of waiting for its next periodic one."""
    node_info = ParseDict({k: v for k, v in user.items() if k != "raw"}, mesh_pb2.User(), ignore_unknown_fields=True)
    interface.sendData(node_info, portNum=portnums_pb2.PortNum.NODEINFO_APP)
    print("📣 Node info broadcast sent.")


def main() -> int:
    global tools

    print(f"⚙️ Using config {CONFIG_FILE}")
    if not MESHTASTIC_BLE and not MESHTASTIC_PORT:
        print(f"Set device.serial or device.ble in {CONFIG_FILE} to reach your Meshtastic radio.")
        return 1

    interface = connect()
    status_server = None
    try:
        local_user = (interface.getMyNodeInfo() or {}).get("user", {})
        local_id = local_user.get("id") or f"!{interface.myInfo.my_node_num:08x}"
        print(f"📻 Local node: {local_user.get('longName', 'unknown')} ({local_id})")
        if local_user:
            announce(interface, local_user)

        tools = MeshtasticTools(interface, MODEL_NAME)
        pub.subscribe(on_receive_packet, "meshtastic.receive")
        pub.subscribe(on_connection_lost, "meshtastic.connection.lost")
        pub.subscribe(on_connection_established, "meshtastic.connection.established")

        if STATUS_PORT:
            name = local_user.get("longName", "")
            status_server = StatusServer(
                tools, None, lambda: {"nodes": tools.heard_nodes()},
                node_telemetry.history if node_telemetry.ENABLED else None, name,
                metrics=node_telemetry.METRICS,
            )
            status_server.start()
        print("🟢 Listening for mesh messages... Press Ctrl+C to exit.")
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n🛑 Shutting down...")
    finally:
        if status_server:
            status_server.stop()
        # Drop replies still waiting; the one being generated finishes, but its send fails once the radio is closed
        REPLY_WORKER.shutdown(wait=False, cancel_futures=True)
        if not close_radio(interface):
            # The hung disconnect, or a reply still being generated, would keep the process alive at exit
            sys.stdout.flush()
            os._exit(0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
