# -*- coding: utf-8 -*-
"""
Decision-journal collector for SEUSS observation runs.

Polls the SEUSS web API (/api/battery, /api/prices) and appends one
JSON object per *decision cycle* to a JSONL journal. Deduplication
key is the payload timestamp the API republishes every evaluation
cycle, so polling faster than the cycle does not duplicate records.
Each record carries the full decision context the API exposes:
SOC/capacity, current price, the economic block (marginal price,
basis, supply vs phase, PV credit, consumption profile), the
simulation-shadow verdict, the per-quarter projection and the
charge/discharge condition strings (the "why").

The human-readable SEUSS log alone is NOT enough for later
analysis: it rotates at 5 MB x 3 backups and buries reasons in
free text. This journal is the machine-readable counterpart.

Optional heat-pump feed: set HEAT_PUMP_API_URL to an HTTP endpoint
returning JSON (power/state/temperatures -- whatever it offers);
the raw object is embedded in every record as "heat_pump".
"""
import asyncio
import hashlib
import json
import os
import threading
import time
import urllib.request
from datetime import datetime, timezone

MAX_JOURNAL_BYTES = 50 * 1024 * 1024

# Latest live-status message from the SEUSS websocket (house load,
# PV, grid and battery power). A heat pump without its own data
# point still shows up here as step changes in total house load.
_latest_ws = {}
_latest_ws_lock = threading.Lock()


def _store_ws_message(message):
    try:
        parsed = json.loads(message)
    except (TypeError, ValueError):
        return
    if isinstance(parsed, dict):
        with _latest_ws_lock:
            _latest_ws.clear()
            _latest_ws.update(parsed)


def latest_ws_snapshot():
    with _latest_ws_lock:
        return dict(_latest_ws)


async def _ws_listener(url):
    import websockets
    while True:
        try:
            async with websockets.connect(url) as ws:
                async for message in ws:
                    _store_ws_message(message)
        except Exception as exc:
            print(f"decision collector: websocket reconnect ({exc})",
                  flush=True)
            await asyncio.sleep(5)


def start_ws_listener(url):
    thread = threading.Thread(
        target=lambda: asyncio.run(_ws_listener(url)), daemon=True)
    thread.start()
    return thread


# --- ebusd heat-pump feed -------------------------------------------------
# A Vaillant heat pump has no open API, but ebusd publishes its bus
# values to MQTT (bridged to the local broker in the test setup).
# The collector subscribes read-only and embeds the latest values of
# the interesting topics into every journal record as heat_pump.
EBUSD_TOPICS = {
    "ebusd/hmu/CurrentConsumedPower",
    "ebusd/hmu/LiveMonitorCurrentYieldPower",
    "ebusd/hmu/State",
    "ebusd/hmu/FlowTemp",
    "ebusd/hmu/TargetFlowTemp",
    "ebusd/hmu/SourceTempOutput",
    "ebusd/hmu/SourcePressure",
    "ebusd/hmu/CompressorStarts",
    "ebusd/hmu/HoursHc",
    "ebusd/hmu/EnergyIntegral",
    "ebusd/hmu/SetMode",
    "ebusd/hmu/Currenterror",
    "ebusd/700/SystemFlowTemp",
    "ebusd/700/Hc1FlowTemp",
    "ebusd/700/Hc1PumpStatus",
    "ebusd/700/Hc2FlowTemp",
    "ebusd/700/Hc2PumpStatus",
    "ebusd/700/HwcStorageTemp",
    "ebusd/700/WaterPressure",
    "ebusd/700/Z1RoomTemp",
    "ebusd/700/Z2RoomTemp",
    "ebusd/700/Z1OpMode",
    "ebusd/700/Z2OpMode",
    "ebusd/Broadcast/Outsidetemp",
    "ebusd/omu/Defroster",
    "ebusd/omu/DeicingActive",
    "ebusd/omu/ODUSourceInput",
}

_latest_ebusd = {}
_latest_ebusd_lock = threading.Lock()


def _coerce_payload(raw):
    try:
        text = raw.decode("utf-8").strip()
    except Exception:
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return text


def _store_ebusd(topic, raw):
    if topic not in EBUSD_TOPICS:
        return
    value = _coerce_payload(raw)
    if value is None:
        return
    with _latest_ebusd_lock:
        _latest_ebusd[topic] = value


def latest_ebusd_snapshot():
    with _latest_ebusd_lock:
        return dict(_latest_ebusd)


def _ebusd_listener(host, port):
    import paho.mqtt.client as mqtt

    def on_connect(client, userdata, flags, reason_code, properties=None):
        client.subscribe("ebusd/#")

    def on_message(client, userdata, message):
        _store_ebusd(message.topic, message.payload)

    client = mqtt.Client(
        client_id="seuss-decision-collector-ebusd",
        protocol=mqtt.MQTTv5,
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
    client.on_connect = on_connect
    client.on_message = on_message
    while True:
        try:
            client.connect(host, port, keepalive=60)
            client.loop_forever()
        except Exception as exc:
            print(f"decision collector: ebusd reconnect ({exc})",
                  flush=True)
            time.sleep(5)


def start_ebusd_listener(host, port):
    thread = threading.Thread(
        target=lambda: _ebusd_listener(host, port), daemon=True)
    thread.start()
    return thread


def build_heat_pump(http_value):
    """Merge the optional HTTP feed and the ebusd snapshot."""
    ebusd = latest_ebusd_snapshot()
    if http_value is None and not ebusd:
        return None
    merged = {}
    if http_value is not None:
        merged["http"] = http_value
    if ebusd:
        merged["ebusd"] = ebusd
    return merged


def fetch_json(url, timeout=10):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def last_journal_timestamp(path):
    """Timestamp of the last decision_cycle already journaled."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            last_ts = None
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("type") == "decision_cycle" and rec.get("timestamp"):
                    last_ts = rec["timestamp"]
            return last_ts
    except (OSError, IOError):
        return None


def append_record(path, record, max_bytes=MAX_JOURNAL_BYTES):
    """Append one JSON line, rotating to `<path>.1` past max_bytes."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    try:
        if os.path.getsize(path) > max_bytes:
            os.replace(path, path + ".1")
    except OSError:
        pass
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, separators=(",", ":")) + "\n")
        fh.flush()


def payload_fingerprint(payload):
    raw = json.dumps(payload, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def main():
    api_url = os.environ.get(
        "SEUSS_API_URL", "http://127.0.0.1:5000/api/battery")
    prices_url = os.environ.get(
        "SEUSS_PRICES_URL", "http://127.0.0.1:5000/api/prices")
    heat_pump_url = os.environ.get("HEAT_PUMP_API_URL") or None
    ws_url = os.environ.get("SEUSS_WS_URL") or None
    if ws_url:
        start_ws_listener(ws_url)
    ebusd_host = os.environ.get("EBUSD_MQTT_HOST") or None
    if ebusd_host:
        start_ebusd_listener(
            ebusd_host, int(os.environ.get("EBUSD_MQTT_PORT", "11883")))
    journal_path = os.environ.get(
        "JOURNAL_PATH", "/app/logs/decisions.jsonl")
    poll_seconds = float(os.environ.get("POLL_SECONDS", "15"))

    last_ts = last_journal_timestamp(journal_path)
    last_prices_bucket = None
    print(f"decision collector: api={api_url} journal={journal_path} "
          f"heat_pump={'on' if heat_pump_url else 'off'} "
          f"resuming after {last_ts}", flush=True)

    while True:
        try:
            payload = fetch_json(api_url)
        except Exception as exc:
            print(f"decision collector: api fetch failed: {exc}",
                  flush=True)
            time.sleep(poll_seconds)
            continue

        heat_pump = None
        if heat_pump_url:
            try:
                heat_pump = fetch_json(heat_pump_url)
            except Exception as exc:
                heat_pump = {"error": str(exc)}

        ts = payload.get("timestamp")
        if ts and ts != last_ts:
            record = {
                "type": "decision_cycle",
                "collected_at": datetime.now(timezone.utc).isoformat(),
                "heat_pump": build_heat_pump(heat_pump),
                "live_ws": latest_ws_snapshot(),
            }
            record.update(payload)
            append_record(journal_path, record)
            last_ts = ts
            print(f"decision collector: journaled cycle {ts} "
                  f"(state={payload.get('state')}, "
                  f"soc={payload.get('soc_percent')}%)", flush=True)

        try:
            # One snapshot per quarter-hour bucket: the prices payload
            # contains volatile live fields, so fingerprinting the raw
            # payload would journal on nearly every poll.
            bucket = int(time.time() // 900)
            if bucket != last_prices_bucket:
                prices = fetch_json(prices_url)
                append_record(journal_path, {
                    "type": "prices_snapshot",
                    "collected_at": datetime.now(timezone.utc).isoformat(),
                    "heat_pump": heat_pump,
                    "prices": prices,
                })
                last_prices_bucket = bucket
        except Exception as exc:
            print(f"decision collector: prices fetch failed: {exc}",
                  flush=True)

        time.sleep(poll_seconds)


if __name__ == "__main__":
    main()
