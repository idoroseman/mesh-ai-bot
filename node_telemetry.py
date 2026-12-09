"""Log the telemetry Meshtastic nodes broadcast (battery, voltage, air use, sensors) to a CSV, for the graphs tab."""
import csv
import os
import threading
import time
from typing import Any, Dict, List

from config import CONFIG

SETTINGS = CONFIG.get("telemetry", {}) or {}
# Nothing is logged without a telemetry section in the config
ENABLED = bool(SETTINGS)
# Node names, short names or ids (or parts of them) whose telemetry is logged; empty means every node
LOG_NODES: List[str] = SETTINGS.get("log_nodes", [])
LOG_FILE = SETTINGS.get("log_file", "node_telemetry.csv")

# CSV column -> where it is in a telemetry packet: (metrics group, field)
FIELDS = {
    "battery_level": ("deviceMetrics", "batteryLevel"),
    "voltage": ("deviceMetrics", "voltage"),
    "channel_utilization": ("deviceMetrics", "channelUtilization"),
    "air_util_tx": ("deviceMetrics", "airUtilTx"),
    "uptime_seconds": ("deviceMetrics", "uptimeSeconds"),
    "temperature": ("environmentMetrics", "temperature"),
    "relative_humidity": ("environmentMetrics", "relativeHumidity"),
    "barometric_pressure": ("environmentMetrics", "barometricPressure"),
    "ch1_voltage": ("powerMetrics", "ch1Voltage"),
    "ch1_current": ("powerMetrics", "ch1Current"),
}
HEADER = ["time", "node", "id", *FIELDS]

# The charts on the graphs tab: the key is a CSV column
METRICS = [
    {"key": "battery_level", "label": "Battery", "unit": "%", "digits": 0},
    {"key": "voltage", "label": "Voltage", "unit": "V", "digits": 2},
    {"key": "channel_utilization", "label": "Channel utilization", "unit": "%", "digits": 1},
    {"key": "air_util_tx", "label": "Air use (TX)", "unit": "%", "digits": 2},
    {"key": "temperature", "label": "Temperature", "unit": "°C", "digits": 1},
    {"key": "ch1_voltage", "label": "Power voltage (channel 1)", "unit": "V", "digits": 2},
    {"key": "ch1_current", "label": "Power current (channel 1)", "unit": "mA", "digits": 0},
]

# Packets arrive on the radio's reader thread while the status page reads the file on its own
_lock = threading.Lock()


def wanted(name: str, short: str, node_id: str, nodes: List[str]) -> bool:
    if not nodes:
        return True
    keys = [k.lower() for k in (name, short, node_id) if k]
    return any(n.lower() in key for n in nodes for key in keys)


def reading(telemetry: Dict[str, Any]) -> Dict[str, Any]:
    """The logged values in a decoded telemetry packet; a packet carries one metrics group."""
    return {
        column: telemetry[group][field]
        for column, (group, field) in FIELDS.items()
        if field in (telemetry.get(group) or {})
    }


def log_packet(packet: Dict[str, Any], name: str, short: str, node_id: str,
               path: str = "", nodes: List[str] | None = None) -> bool:
    """Append a row for a telemetry packet from a wanted node; True when a row was written."""
    if not path and not ENABLED:
        return False
    path = path or LOG_FILE
    nodes = LOG_NODES if nodes is None else nodes
    values = reading(packet.get("decoded", {}).get("telemetry", {}) or {})
    if not values or not wanted(name, short, node_id, nodes):
        return False
    row = {"time": time.strftime("%Y-%m-%dT%H:%M:%S"), "node": name, "id": node_id, **values}
    with _lock:
        new = not os.path.exists(path) or not os.path.getsize(path)
        with open(path, "a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=HEADER)
            if new:
                writer.writeheader()
            writer.writerow(row)
    return True


def number(value: str | None) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def history(path: str = "") -> List[Dict[str, Any]]:
    """Every logged reading, grouped by node, oldest first, as the graphs tab draws them."""
    path = path or LOG_FILE
    series: Dict[str, List[Dict[str, Any]]] = {}
    try:
        with _lock, open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                try:
                    when = time.mktime(time.strptime(row.get("time", ""), "%Y-%m-%dT%H:%M:%S"))
                except ValueError:
                    continue
                values = {m["key"]: number(row.get(m["key"])) for m in METRICS}
                if any(v is not None for v in values.values()):
                    series.setdefault(row.get("node") or row.get("id", ""), []).append({"t": int(when * 1000), **values})
    except FileNotFoundError:
        return []
    return [{"name": name, "points": sorted(points, key=lambda p: p["t"])} for name, points in sorted(series.items())]
