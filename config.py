import json
import os
import sys
from typing import List, Optional

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")

# Keys in a sectioned config whose flat name differs from the key inside its section
FLAT_NAMES = {"mentions": "bot_mentions"}


def resolve_config_path(name: str) -> str:
    """Accept 'config_meshtastic_430' or 'config_meshtastic_430.json', relative to the cwd or this folder."""
    if not os.path.splitext(name)[1]:
        name += ".json"
    if os.path.isabs(name) or os.path.exists(name):
        return name
    return os.path.join(BASE_DIR, name)


def config_path_from_argv(argv: List[str]) -> Optional[str]:
    """The file named by '--config <name>' or '--config=<name>' on the command line, if any."""
    for idx, arg in enumerate(argv):
        if arg == "--config" and idx + 1 < len(argv):
            return resolve_config_path(argv[idx + 1])
        if arg.startswith("--config="):
            return resolve_config_path(arg.split("=", 1)[1])
    return None


def flatten(raw: dict) -> dict:
    """A sectioned config ({"bot": {...}, "ai": {...}}) also exposes every section's keys at the top level,
    so modules shared with the flat config.json can keep reading CONFIG["model_name"] and the like."""
    flat = dict(raw)
    for key, value in raw.items():
        if isinstance(value, dict):
            for inner_key, inner_value in value.items():
                flat.setdefault(inner_key, inner_value)
        if key in FLAT_NAMES:
            flat.setdefault(FLAT_NAMES[key], value)
    return flat


def load_config(path: str = CONFIG_PATH) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return flatten(json.load(f))
    except FileNotFoundError:
        raise SystemExit(f"Config file not found: {path}")


# --config on the command line, else MESH_AI_BOT_CONFIG (the tests use it), else config.json
CONFIG_FILE = (
    config_path_from_argv(sys.argv)
    or (resolve_config_path(os.environ["MESH_AI_BOT_CONFIG"]) if os.environ.get("MESH_AI_BOT_CONFIG") else None)
    or CONFIG_PATH
)
CONFIG = load_config(CONFIG_FILE)
