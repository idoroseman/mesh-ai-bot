# mesh-ai-bot

An AI assistant for LoRa mesh networks. It listens on a MeshCore (or Meshtastic) radio, answers channel and direct messages with a local [Ollama](https://ollama.com) model, and can look up live mesh data through tools.

## Features

- Replies to messages on channels whose name contains "bot", to direct messages, and to `@bot` mentions elsewhere.
- Splits replies into mesh-sized parts (`max_message_bytes`, `max_reply_parts`).
- Model tools: ping, link test, contact list, channels, recent network events and bot health.
- Community info for the system prompt comes from `background_meshcore.md` and each Meshtastic config's `bot.background_path`, re-read on every message.
- MeshCore only:
  - Sends an advert at startup.
  - Uploads the repeaters, rooms and sensors it hears to [map.meshcore.io](https://map.meshcore.io), signed with the radio's key (`meshcore_map_upload`).
  - Acts as a [MeshMapper](https://wiki.meshmapper.net/mqtt-main/) MQTT observer, publishing every packet it hears to `meshcore/<IATA>/<pubkey>/packets` (`mqtt.observer`).
  - Probes repeaters every hour and appends status and telemetry to a JSONL file.

## Files

| File | Purpose |
| --- | --- |
| `bot_meshcore.py` | MeshCore entry point |
| `node_telemetry.py` | Meshtastic node telemetry log and the Graphs tab's readings |
| `repeater_telemetry.py` | Periodic repeater status/telemetry probe, CSV logging |
| `map_upload.py` | Signed advert uploads to map.meshcore.io |
| `status_server.py`, `templates/`, `static/` | Flask status page (one tab per section, repeater graphs) and JSON API |
| `mqtt_observer.py` | MeshMapper MQTT observer (packets and status) |
| `bot_meshtastic.py` | Meshtastic entry point |
| `bot.py` | System prompt, model calls, reply splitting |
| `tools.py`, `tools_meshcore.py`, `tools_meshtastic.py` | Model tools |
| `config.example.json` | Template for a MeshCore config such as `config_meshcore_915.json` |
| `mesh-ai-bot-meshcore-915.service` | systemd unit for the 915 MHz MeshCore bot on a Raspberry Pi |
| `mesh-ai-bot-meshtastic-430.service`, `mesh-ai-bot-meshtastic-915.service` | systemd units for the 430 and 915 MHz Meshtastic bots |
| `test_bot.py` | Unit tests with a fake radio and model |

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install meshcore meshtastic ollama pyserial paho-mqtt flask
cp config.example.json config_meshcore_915.json
```

Edit `config_meshcore_915.json`, then pull the model on your Ollama host (`ollama pull <model_name>`).

## Configuration

MeshCore settings live in their own file, e.g. `config_meshcore_915.json`, named with `--config` (`.venv/bin/python bot_meshcore.py --config config_meshcore_915`). `config_meshcore_*.json` is git-ignored because it can hold repeater passwords.

| Section / key | Meaning |
| --- | --- |
| `ai` | `ollama_host`, `model_name`; the model should support tool calling |
| `device` | `connection` (`serial` or `ble`), `serial` (port, best a `/dev/serial/by-id/...` path, which survives reboots and replugging) `ble` (Bluetooth address or name) and `pin` (the radio's Bluetooth PIN, used to pair when the Pi has no pairing with it). Without `connection`, Bluetooth wins when set |
| `bot` | `max_message_bytes`, `max_reply_parts`, `part_delay_seconds`, `bot_language`, `error_reply`, `background_path`, `max_background_chars` |
| `mentions`, `channels` | Mention words, and the channels the bot answers without a mention |
| `meshcore_debug`, `meshcore_map_upload` | Library debug output; upload heard repeaters to the MeshCore map (needs a radio that exports its private key) |
| `mqtt` | `observer` (publish heard packets to MeshMapper's broker; needs the key export), `iata` (region code), optionally `server` / `port` (default `mqtt.meshmapper.net:443`) |
| `probe_repeaters` | Repeaters to probe, each `{"name": ..., "password": ...}` or just a name (or part of one); empty means every known repeater. `repeater_password` is the login for those listed without one; empty means a guest login |
| `probe_interval_seconds`, `probe_file` | Probe period (default 3600) and output CSV |
| `status` | `port` and `host` of the status page, with repeater battery/voltage/current/temperature graphs at `/graphs` (JSON at `/api/status`, `/api/telemetry`); port 0 turns it off. It has no login, so keep it on your LAN |
| `tools` | `max_tool_rounds`, `max_tool_result_chars`; `max_listed_contacts`, `max_network_events` sit at the top level |

Probing every repeater on the mesh uses a lot of airtime, so list your own in `probe_repeaters`.

### Meshtastic

Each Meshtastic radio has its own config file, e.g. `config_meshtastic_430.json`, grouped into sections:

| Section | Keys |
| --- | --- |
| `device` | `connection` (`serial` or `ble`), `serial` (port, best a `/dev/serial/by-id/...` path) and `ble` (Bluetooth name or address). Without `connection`, Bluetooth wins when set |
| `ai` | `ollama_host`, `model_name` |
| `bot` | `max_message_bytes`, `max_reply_parts`, `part_delay_seconds`, `bot_language`, `error_reply`, `background_path`, `max_background_chars` |
| `mentions` | Mention words the bot answers to on any channel, besides its node id, short name and long name (`@!e9d66b4e`, `@CB`, `@Club Bot`) |
| `channels` | Channels where the bot answers every message unless it mentions someone else, e.g. `#bot` (the `#` is optional). An unnamed primary channel goes by its preset, e.g. `LongFast` |
| `tools` | `max_tool_rounds`, `max_tool_result_chars`, optionally `max_listed_contacts` (25), `max_network_events` (100) |
| `status` | `port` and optionally `host` of the status page (Bot, Radio, Nodes and Events tabs, JSON at `/api/status`); 0 turns it off. Give each bot its own port, since the MeshCore bot defaults to 8080 |
| `telemetry` | Meshtastic only: `log_nodes` (names, short names or ids, or parts of them; empty logs every node) and `log_file` (CSV). The nodes' battery, voltage, air use and sensor readings are logged and drawn on the status page's Graphs tab. Without this section nothing is logged |

## Run

```bash
.venv/bin/python bot_meshcore.py     # MeshCore
.venv/bin/python bot_meshtastic.py --config config_meshtastic_430   # Meshtastic, one per radio
```

## Run as a service (Raspberry Pi)

Adjust `User`, `WorkingDirectory` and `ExecStart` in `mesh-ai-bot-meshcore-915.service` if the project is not in `/home/admin/mesh-ai-bot`, then:

```bash
sudo cp mesh-ai-bot-meshcore-915.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now mesh-ai-bot-meshcore-915
journalctl -u mesh-ai-bot-meshcore-915 -f
```

The Meshtastic bots have their own units, `mesh-ai-bot-meshtastic-430.service` and `mesh-ai-bot-meshtastic-915.service`; install them the same way and follow them with `journalctl -u <unit name> -f`.

## MeshCore notes

- Direct messages need both radios to know each other. Flood adverts (`send_advert(flood=True)`) make the bot reachable beyond direct range, and the bot's radio must be allowed to add contacts automatically.
- The bot is sent only a zero-hop advert at startup by default.

## Tests

```bash
.venv/bin/python -m unittest -v
```
