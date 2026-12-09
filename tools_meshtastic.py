import copy
import time
from collections import Counter
from typing import Any, Dict, List

from google.protobuf.json_format import MessageToDict
from meshtastic.mesh_interface import MeshInterface
from meshtastic.protobuf import channel_pb2, config_pb2

from config import CONFIG
from tools import MAX_LISTED_CONTACTS, TOOL_SPECS, MeshTools, format_age

# A node with the default role announces no role at all
DEFAULT_ROLE = "CLIENT"
# The contact types the shared tools speak of, by the Meshtastic roles they cover; repeater comes first so
# that the old ROUTER_CLIENT role counts as a repeater
KIND_ROLES = {
    "repeater": ("router", "repeater"),
    "companion": ("client", "tracker", "tak"),
    "sensor": ("sensor",),
}
KIND_DESCRIPTION = "Only this type: companion, repeater or sensor, or a Meshtastic role such as router or client_mute"

# The shared descriptions speak of MeshCore fields and contact types that Meshtastic does not have
DESCRIPTIONS = {
    "link_test": (
        "Call this when the user sends a test or בדיקה to check that the bot hears them. Returns how "
        "the user's message was received: sender, channel, hops, route, SNR and RSSI, when available."
    ),
    "list_contacts": (
        "Who is on the mesh network: the nodes (stations, repeaters / ממסרים, sensors) the bot's radio "
        "knows, most recently heard first, with type, role, hardware, hop count, time since last heard and "
        "location, plus totals per type. Use this for any question about which nodes or repeaters exist, "
        "how many there are, or about one specific node."
    ),
    "recent_network_events": (
        "Activity log of what recently happened on the mesh, newest first: new nodes, node info, position "
        "and telemetry reports, received messages and radio connects/disconnects. Only for questions about "
        "recent activity; to list the nodes or repeaters on the network use list_contacts."
    ),
    "bot_health": (
        "Health status of the bot and its radio: uptime, connection, firmware, battery, channel and air "
        "utilization, radio settings, packet counters, noise floor and reply/error counts."
    ),
}

# Packets other than text that go in the activity log, by what they report
LOGGED_PORTS = {
    "POSITION_APP": "position",
    "TELEMETRY_APP": "telemetry",
    "TRACEROUTE_APP": "traceroute",
    "NEIGHBORINFO_APP": "neighbor info",
}


def meshtastic_specs() -> List[Dict[str, Any]]:
    specs = copy.deepcopy(TOOL_SPECS)
    for spec in specs:
        function = spec["function"]
        function["description"] = DESCRIPTIONS.get(function["name"], function["description"])
        if "kind" in function["parameters"]["properties"]:
            function["parameters"]["properties"]["kind"]["description"] = KIND_DESCRIPTION
    return specs


def node_id_of(packet: Dict[str, Any]) -> str:
    """The sender's node id, e.g. '!0a0b0c0d'."""
    # fromId is missing on the first packet from a node the radio does not know yet
    return f"!{packet.get('from', 0):08x}"


def node_role(info: Dict[str, Any]) -> str:
    return info.get("role", DEFAULT_ROLE).lower()


def node_kind(info: Dict[str, Any]) -> str:
    role = node_role(info)
    return next((kind for kind, roles in KIND_ROLES.items() if any(r in role for r in roles)), "other")


class MeshtasticTools(MeshTools):
    """Live mesh data the model can look up to answer questions about the network and the bot."""

    specs = meshtastic_specs()
    background_path = CONFIG.get("background_path", "")

    def __init__(self, meshtastic: MeshInterface, model_name: str):
        super().__init__(meshtastic, model_name)
        # The library adds a node to its database before the bot sees the packet, so a node is new when
        # it was not in the database at startup and has not announced itself since
        self.known_nodes = set(getattr(meshtastic, "nodes", None) or {})
        # Names from node info packets, for nodes the database has not named
        self.names: Dict[str, str] = {}

    def node_name(self, node_id: str) -> str:
        user = (self.radio.nodes or {}).get(node_id, {}).get("user", {})
        return user.get("longName") or self.names.get(node_id) or node_id


    def record_nodeinfo_packet(self, packet: Dict[str, Any]) -> None:
        """Record a node info packet in the activity log."""
        decoded = packet.get("decoded", {})
        node_id = node_id_of(packet)
        short_name = decoded.get("user", {}).get("shortName", "")
        user = decoded.get("user", {})
        if user.get("longName"):
            self.names[node_id] = user["longName"]
        kind = "node info" if node_id in self.known_nodes else "new node"
        self.known_nodes.add(node_id)
        self.record(kind, f"from {self.node_name(node_id)}({short_name})")

    def record_packet(self, packet: Dict[str, Any]) -> None:
        """Put a packet that is not a text message in the activity log."""
        decoded = packet.get("decoded", {})
        portnum = decoded.get("portnum")
        node_id = node_id_of(packet)
        short_name = decoded.get("user", {}).get("shortName", "")
        self.record(LOGGED_PORTS[portnum] if portnum in LOGGED_PORTS else portnum, f"from {self.node_name(node_id)} ({short_name})")

    def heard_nodes(self) -> List[Dict[str, Any]]:
        """Every node the radio has heard, most recent first, for the status page's nodes tab."""
        # Copied in one step: the status page reads this from its own thread while the radio adds nodes
        nodes = [node for node in list((self.radio.nodes or {}).values()) if node.get("lastHeard")]
        nodes.sort(key=lambda node: node["lastHeard"], reverse=True)
        now = time.time()
        rows = []
        for node in nodes:
            info = node.get("user", {})
            node_id = info.get("id") or f"!{node.get('num', 0):08x}"
            metrics = node.get("deviceMetrics", {})
            position = node.get("position") or {}
            has_position = position.get("latitude") or position.get("longitude")
            rows.append({
                "name": info.get("longName") or self.names.get(node_id) or node_id,
                "short": info.get("shortName", ""),
                "id": node_id,
                "type": node_kind(info),
                "role": node_role(info),
                "hardware": info.get("hwModel", ""),
                "hops": node.get("hopsAway", "unknown"),
                "snr": node.get("snr", ""),
                "battery %": metrics.get("batteryLevel", ""),
                # A reported 0 is shown; only a missing reading is left blank
                "voltage": round(metrics["voltage"], 2) if "voltage" in metrics else "",
                "channel util %": round(metrics["channelUtilization"], 1) if "channelUtilization" in metrics else "",
                "location": f"{position.get('latitude', 0):.4f}, {position.get('longitude', 0):.4f}" if has_position else "",
                "heard": format_age(now - node["lastHeard"]) + " ago",
            })
        return rows

    def channel_name(self, index: int) -> str:
        channels = self.radio.localNode.channels or []
        name = channels[index].settings.name if index < len(channels) else ""
        if not name and index == 0:
            name = self.preset_name()
        return name or f"channel {index}"

    def preset_name(self) -> str:
        """The modem preset, written the way the apps name an unnamed primary channel: LONG_FAST -> LongFast."""
        try:
            preset = config_pb2.Config.LoRaConfig.ModemPreset.Name(self.radio.localNode.localConfig.lora.modem_preset)
        except (AttributeError, ValueError):
            return ""
        return "".join(word.capitalize() for word in preset.split("_"))

    def link_test(self, metadata: Dict[str, Any]) -> Dict[str, Any]:
        """How the user's message reached the bot; metadata is the received packet."""
        details: Dict[str, Any] = {
            "sender": self.node_name(node_id_of(metadata)),
            "channel": metadata.get("channel", 0),
            "received_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        # A hop limit of 0 is left out of the packet; without hopStart the sender's firmware does not say
        if "hopStart" in metadata:
            hops = metadata["hopStart"] - metadata.get("hopLimit", 0)
            details["hops"] = hops
            details["route"] = "heard directly, no relays" if hops == 0 else f"relayed through {hops} node(s)"
        else:
            details["hops"] = "unknown"
        for key, name in (("rxSnr", "snr_db"), ("rxRssi", "rssi_dbm"), ("viaMqtt", "via_mqtt")):
            if key in metadata:
                details[name] = metadata[key]
        return details

    def list_contacts(self, query: str = "", kind: str = "") -> Dict[str, Any]:
        """The nodes the radio knows, most recently heard first."""
        # A node the radio has heard but that has not announced itself yet has no user details
        nodes = [(node_id, node, node.get("user") or {}) for node_id, node in dict(self.radio.nodes or {}).items()]
        query = str(query or "").strip().lower()
        kind = str(kind or "").strip().lower()
        # A kind that is not one of the contact types is taken as a Meshtastic role
        roles = KIND_ROLES.get(kind, (kind,))

        def names(node_id: str, info: Dict[str, Any]) -> str:
            return f"{info.get('longName', '')} {info.get('shortName', '')} {node_id}".lower()

        matches = [
            (node_id, node, info)
            for node_id, node, info in nodes
            if (not kind or any(r in node_role(info) for r in roles)) and query in names(node_id, info)
        ]
        matches.sort(key=lambda match: match[1].get("lastHeard") or 0, reverse=True)

        now = time.time()
        shown = []
        for node_id, node, info in matches[:MAX_LISTED_CONTACTS]:
            entry = {
                "name": info.get("longName") or info.get("shortName") or node_id,
                "short": info.get("shortName", ""),
                "id": node_id,
                "type": node_kind(info),
                "role": node_role(info),
                "hops": node.get("hopsAway", "unknown"),
                "heard": format_age(now - node["lastHeard"]) + " ago" if node.get("lastHeard") else "never",
            }
            if info.get("hwModel"):
                entry["hardware"] = info["hwModel"]
            if info.get("isLicensed"):
                entry["licensed_ham"] = True
            position = node.get("position") or {}
            if position.get("latitude") or position.get("longitude"):
                entry["location"] = [round(position.get("latitude", 0), 4), round(position.get("longitude", 0), 4)]
            shown.append(entry)
        return {
            "total": len(nodes),
            "by_type": dict(Counter(node_kind(info) for _, _, info in nodes)),
            "matching": len(matches),
            "contacts": shown,
        }

    def list_channels(self) -> List[Dict[str, Any]]:
        channels = []
        for channel in self.radio.localNode.channels or []:
            if channel.role == channel_pb2.Channel.Role.DISABLED:
                continue
            # Only the name and the role; the settings also hold the channel key
            role = channel_pb2.Channel.Role.Name(channel.role).lower()
            channels.append({"index": channel.index, "name": channel.settings.name, "role": role})
        return channels

    def bot_health(self) -> Dict[str, Any]:
        node = self.radio.getMyNodeInfo() or {}
        user = node.get("user", {})
        health: Dict[str, Any] = {
            "bot_uptime": format_age(time.time() - self.started),
            "model": self.model_name,
            "contacts": len(self.radio.nodes or {}),
            "counters": dict(self.counters),
            "radio": {
                "name": user.get("longName"),
                "short": user.get("shortName"),
                "id": user.get("id"),
                "hardware": user.get("hwModel"),
                "role": node_role(user),
            },
        }
        connected = getattr(self.radio, "isConnected", None)
        if connected is not None:
            health["radio_connected"] = connected.is_set()
        metadata = getattr(self.radio, "metadata", None)
        if metadata:
            health["firmware"] = {
                k: v for k, v in MessageToDict(metadata).items() if k in ("firmwareVersion", "hwModel", "role")
            }
        # Battery, voltage, channel and air utilization and uptime, as the radio last reported them
        if node.get("deviceMetrics"):
            health["device"] = node["deviceMetrics"]
        # Packets sent, received and relayed, bad packets and the noise floor, from the radio's own reports
        if node.get("localStats"):
            health["packets"] = node["localStats"]
        if node.get("powerMetrics"):
            health["power"] = node["powerMetrics"]
        lora = MessageToDict(self.radio.localNode.localConfig.lora)
        if lora:
            health["lora"] = lora
        return health
