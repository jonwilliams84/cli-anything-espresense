"""MQTT pub/sub helpers for the ESPresense topic family.

Use this when you want to bypass both the companion's REST API and the
per-node HTTP UI and talk to nodes (or the companion) directly via the
broker — e.g. for bulk setting pushes or live device-distance watching.

Topic prefix is `espresense` by default; passed in as a constructor arg so
deployments using a non-standard prefix still work.

Setting topics (publish → retained, read back by `mqtt settings` /
`mqtt devices` / `mqtt get`):
  espresense/rooms/<id>/<key>/set            ← per-node setting
  espresense/settings/<key>/set              ← global setting
  espresense/settings/<device-id>/config     ← per-device fingerprint

Telemetry topics (subscribe):
  espresense/rooms/<id>/telemetry
  espresense/rooms/<id>/status
  espresense/devices/<device-id>/<node-id>
  espresense/companion/<device-id>
"""

from __future__ import annotations

import json
import logging
import time
from typing import Callable, Optional

try:
    import paho.mqtt.client as mqtt
except ImportError:  # pragma: no cover - optional at install time
    mqtt = None  # type: ignore


class MqttError(RuntimeError):
    pass


def _client(
    host: str,
    port: int = 1883,
    *,
    username: Optional[str] = None,
    password: Optional[str] = None,
    client_id: str = "cli-anything-espresense",
) -> "mqtt.Client":
    if mqtt is None:
        raise MqttError(
            "paho-mqtt is not installed — pip install paho-mqtt or reinstall "
            "the harness (it's a declared dependency)."
        )
    c = mqtt.Client(client_id=client_id)
    if username:
        c.username_pw_set(username, password or None)
    c.connect(host, port, keepalive=30)
    return c


def _stringify(value) -> str:
    """MQTT payloads are strings — bools become "true"/"false", containers JSON."""
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return str(value)


def publish_setting(
    host: str,
    node_id: str,
    key: str,
    value,
    *,
    port: int = 1883,
    username: Optional[str] = None,
    password: Optional[str] = None,
    prefix: str = "espresense",
    retain: bool = True,
) -> dict:
    """Publish a per-node setting and disconnect.

    `value` is stringified — bools become "true"/"false", others use str().
    """
    payload = _stringify(value)
    topic = f"{prefix}/rooms/{node_id}/{key}/set"
    c = _client(host, port, username=username, password=password)
    try:
        c.loop_start()
        info = c.publish(topic, payload, qos=0, retain=retain)
        info.wait_for_publish(timeout=5)
        return {"topic": topic, "payload": payload, "rc": info.rc}
    finally:
        c.loop_stop()
        c.disconnect()


def publish_global_setting(
    host: str,
    key: str,
    value,
    *,
    port: int = 1883,
    username: Optional[str] = None,
    password: Optional[str] = None,
    prefix: str = "espresense",
    retain: bool = True,
) -> dict:
    """Publish a global setting: espresense/settings/<key>/set.

    The deployment-wide counterpart to `publish_setting` (per-node) and
    `publish_device_config` (per-device). Retained by default so nodes and
    the companion re-apply the value at startup.

    `value` is stringified the same way as everywhere else in this module;
    a JSON object such as the `gps` origin passes through as its JSON text.
    """
    if not str(key).strip() or "/" in str(key):
        raise MqttError(f"setting key must be non-empty and contain no '/': {key!r}")
    payload = _stringify(value)
    topic = f"{prefix}/settings/{key}/set"
    c = _client(host, port, username=username, password=password)
    try:
        c.loop_start()
        info = c.publish(topic, payload, qos=0, retain=retain)
        info.wait_for_publish(timeout=5)
        return {"topic": topic, "payload": payload, "rc": info.rc}
    finally:
        c.loop_stop()
        c.disconnect()


def publish_raw(
    host: str,
    topic: str,
    payload,
    *,
    port: int = 1883,
    username: Optional[str] = None,
    password: Optional[str] = None,
    retain: bool = False,
) -> dict:
    """Publish an arbitrary topic — useful for /settings/+/config writes."""
    payload_str = _stringify(payload)
    c = _client(host, port, username=username, password=password)
    try:
        c.loop_start()
        info = c.publish(topic, payload_str, qos=0, retain=retain)
        info.wait_for_publish(timeout=5)
        return {"topic": topic, "payload": payload_str, "rc": info.rc}
    finally:
        c.loop_stop()
        c.disconnect()


def watch(
    host: str,
    topic_filter: str,
    *,
    port: int = 1883,
    username: Optional[str] = None,
    password: Optional[str] = None,
    duration: Optional[float] = None,
    callback: Optional[Callable[[str, str], None]] = None,
) -> list[dict]:
    """Subscribe to a topic filter and collect/print messages.

    If `duration` is None, runs until KeyboardInterrupt. Returns a list of
    {topic, payload, ts, retain} dicts collected during the watch; `retain`
    is True for the messages a broker delivers immediately at subscribe time
    to serve its last retained value for a topic.
    """
    collected: list[dict] = []

    def _on_msg(_client, _ud, msg):
        rec = {
            "topic": msg.topic,
            "payload": msg.payload.decode("utf-8", errors="replace"),
            "ts": time.time(),
            # True for a broker-reserved message delivered at subscribe time.
            # `mqtt get` / `mqtt settings` read exactly these, so a value can
            # be *read back*, not just watched flowing past.
            "retain": bool(getattr(msg, "retain", False)),
        }
        collected.append(rec)
        if callback:
            try:
                callback(rec["topic"], rec["payload"])
            except Exception:
                # A caller-supplied callback must never abort message collection,
                # but silently discarding its exception (the previous
                # `except Exception: pass`) made a broken callback impossible to
                # diagnose - subscribe() just returned fewer results than
                # expected with no indication why. Log and carry on instead.
                logging.getLogger(__name__).warning(
                    "mqtt subscribe callback failed for topic %s", rec["topic"], exc_info=True
                )

    c = _client(
        host,
        port,
        username=username,
        password=password,
        client_id=f"cli-anything-espresense-watch-{int(time.time())}",
    )
    c.on_message = _on_msg
    c.subscribe(topic_filter, qos=0)
    c.loop_start()
    try:
        if duration is None:
            try:
                while True:
                    time.sleep(0.25)
            except KeyboardInterrupt:
                pass
        else:
            end = time.time() + duration
            while time.time() < end:
                time.sleep(0.1)
    finally:
        c.loop_stop()
        c.disconnect()
    return collected


def publish_device_config(
    host: str,
    device_id: str,
    config: dict,
    *,
    port: int = 1883,
    username: Optional[str] = None,
    password: Optional[str] = None,
    prefix: str = "espresense",
    retain: bool = True,
) -> dict:
    """Publish a per-device fingerprint config to `<prefix>/settings/<id>/config`.

    This is the second half of the settings topic family documented at the top
    of this module — `publish_setting` covers `rooms/<id>/<key>/set` (what a
    NODE should do) and this covers `settings/<id>/config` (what the fleet
    should believe about a tracked DEVICE: its name, its rssi@1m, its alias).

    Retained by default, so nodes that are offline right now still pick the
    config up when they reconnect.
    """
    if not device_id or "/" in device_id:
        raise MqttError(f"device_id must be non-empty and contain no '/': {device_id!r}")
    if not isinstance(config, dict):
        raise MqttError(f"config must be a mapping, got {type(config).__name__}")
    topic = f"{prefix}/settings/{device_id}/config"
    return publish_raw(
        host,
        topic,
        config,
        port=port,
        username=username,
        password=password,
        retain=retain,
    )


# ──────────────────────────────────────────────────────── read side
#
# The writing half of this module (publish_setting / publish_global_setting /
# publish_device_config) puts state on the broker as *retained* messages —
# that is how nodes and the companion re-apply settings at startup. The
# helpers below read that state back, so a `set-global` can be verified
# without the companion REST API being up (the exact scenario the MQTT
# route exists for). Like `telemetry.aggregate_*`, the aggregation is pure:
# it folds `watch()` records and does no I/O.


def parse_payload(raw: str):
    """Decode an MQTT payload: JSON where it parses, the raw string otherwise.

    Global settings payloads are frequently JSON (`gps` is an object) but
    scalars arrive as bare text (`telemetry` is `true`, `expiration` is
    `300`), and this must never raise on the text a firmware decided to
    send — worst case the payload stays a string, which is still honest.
    """
    raw_str = str(raw)
    if raw_str.strip() in ("", "null"):
        return None
    try:
        return json.loads(raw_str)
    except (json.JSONDecodeError, ValueError):
        return raw_str


def retained(records: list[dict]) -> list[dict]:
    """Filter `watch()` records down to the broker-retained ones.

    Live messages and retained read-backs arrive on the same topics during
    the collection window; only retained messages are the broker's current
    state, so anything else is in-flight traffic someone just published and
    must not be mistaken for a setting that survived a restart.
    """
    return [r for r in (records or []) if isinstance(r, dict) and r.get("retain")]


def latest_by_topic(records: list[dict]) -> dict:
    """Keep only the most recent record per topic (tie broken by retain).

    Reading back one topic can see several messages if a publisher is
    active; the retained value wins, then recency, so what comes out is the
    value the broker will serve to the next subscriber.
    """
    best: dict = {}
    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        topic = rec.get("topic")
        if topic is None:
            continue
        if topic not in best or _beats(rec, best[topic]):
            best[topic] = rec
    return best


def _beats(candidate: dict, incumbent: dict) -> bool:
    """Does `candidate` outrank the `incumbent` record for the same topic?"""
    retain_a = bool(candidate.get("retain"))
    retain_b = bool(incumbent.get("retain"))
    if retain_a != retain_b:
        return retain_a
    return (candidate.get("ts") or 0) >= (incumbent.get("ts") or 0)


def settings_view(records: list[dict]) -> dict:
    """Fold global-setting records into {key: parsed value}.

    Input is `watch()` records from a `<prefix>/settings/+/set` subscription
    (pass them through `retained()` first for read-back semantics). The key
    is the `*` segment of the topic, so a record only counts when the topic
    literally reads `<...>/settings/<key>/set` — per-device config records
    (`<prefix>/settings/<id>/config`) and per-node writes
    (`<prefix>/rooms/<id>/<key>/set`) never misattribute a key, whatever
    collection they are folded with. Values go through `parse_payload` —
    JSON where it parses.
    """
    view: dict = {}
    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        topic = str(rec.get("topic") or "")
        parts = topic.split("/")
        if len(parts) < 3 or parts[-1] != "set" or parts[-3] != "settings":
            continue
        view[parts[-2]] = parse_payload(rec.get("payload", ""))
    return view


def classify_topic(topic: str) -> str:
    """Classify an ESPresense topic into its family, by suffix shape.

    The family is matched *relatively* (against the trailing segments), so
    the answer is the same under any topic prefix — the harness only ever
    assumes `espresense` for constructing, never for reading. Rule order
    matters and is deliberate: the writing shapes (`/set`, `/config`) are
    checked before the bare status/telemetry suffixes, so a node setting
    whose key were literally `status` can never be mistaken for the
    status LWT. Unrecognised topics come back `other`, not an error — an
    inventory must report what it finds, including what it does not know.

    Families:
      global_setting       `<...>/settings/<key>/set`        (mqtt set-global)
      device_config        `<...>/settings/<id>/config`      (mqtt set-device)
      node_setting         `<...>/rooms/<node>/<key>/set`    (mqtt set-node)
      node_status          `<...>/rooms/<node>/status`       (online LWT)
      node_telemetry       `<...>/rooms/<node>/telemetry`
      device_sighting      `<...>/rooms/<room>/devices/<id>` (rssi/distance JSON)
      raw_device_distance  `<...>/devices/<device>/<node>`
      device_presence      `<...>/devices/<device>`         (room / "away" mirror)
      companion_location   `<...>/companion/<device>`
    """
    parts = str(topic or "").split("/")
    last = parts[-1] if parts else ""

    def _mark(marker: str) -> Optional[int]:
        """Rightmost segment index equal to `marker`, else None."""
        for i in range(len(parts) - 1, -1, -1):
            if parts[i] == marker:
                return i
        return None

    # depth = how many segments follow the marker (1 → marker is parent)
    s = _mark("settings")
    if s is not None and last == "set" and len(parts) - 1 - s == 2:
        return "global_setting"
    if s is not None and last == "config" and len(parts) - 1 - s == 2:
        return "device_config"
    r = _mark("rooms")
    if r is not None:
        depth = len(parts) - 1 - r
        if last == "set" and depth == 3:
            return "node_setting"
        if depth == 2 and last == "status":
            return "node_status"
        if depth == 2 and last == "telemetry":
            return "node_telemetry"
        if depth == 3 and r + 2 < len(parts) - 1 and parts[r + 2] == "devices":
            return "device_sighting"
    d = _mark("devices")
    if d is not None and d >= 0 and len(parts) - 1 - d == 2:
        return "raw_device_distance"
    if d is not None and d >= 0 and len(parts) - 1 - d == 1:
        return "device_presence"
    c = _mark("companion")
    if c is not None and len(parts) - 1 - c == 1:
        return "companion_location"
    return "other"

    return "other"


def topics_view(records: list[dict], *, prefix: Optional[str] = None) -> dict:
    """Fold `watch()` records into an inventory of the broker's retained topics.

    Input is `watch()` records (ideally passed through `retained()` first —
    the caller decides, exactly like `settings_view` / `device_configs_view`).
    One row per topic: the value `latest_by_topic` picked (a retained read-beat
    over in-flight traffic), its family (`classify_topic`), the raw payload, the
    parsed payload (`parse_payload` — JSON where it parses, never raises) and
    `bytes` (the payload size, as a size-of-state number).

    With `prefix`, topics that are not under it are dropped — when the
    subscription was overridden with `--topic`, a foreign-prefix record folded
    into the same collection can never pollute the inventory.

    Returns `{"count": N, "families": {family: n}, "topics": [...]}` with
    topics sorted lexicographically, so the output is identical for two runs
    over the same broker state.
    """
    latest = latest_by_topic(records)
    rows: list[dict] = []
    for topic, rec in latest.items():
        if not bool(rec.get("retain")):
            continue
        if prefix is not None:
            t = str(topic)
            if t != prefix and not t.startswith(f"{prefix}/"):
                continue
        payload_raw = rec.get("payload", "")
        raw_str = payload_raw if isinstance(payload_raw, str) else str(payload_raw)
        rows.append(
            {
                "topic": topic,
                "family": classify_topic(topic),
                "retain": True,
                "bytes": len(raw_str),
                "payload_raw": raw_str,
                "payload": parse_payload(raw_str),
            }
        )
    rows.sort(key=lambda r: r["topic"])
    families: dict = {}
    for r in rows:
        families[r["family"]] = families.get(r["family"], 0) + 1
    return {"count": len(rows), "families": families, "topics": rows}


def device_configs_view(records: list[dict]) -> dict:
    """Fold per-device config records into {device_id: parsed payload}.

    Input is `watch()` records from a `<prefix>/settings/+/config`
    subscription — the retained fingerprints `publish_device_config` (and
    the companion itself) write, so the returned mapping is what nodes and
    the companion will re-apply at startup. The id is the `*` segment of
    the topic, so a record only counts when the topic literally reads
    `<...>/settings/<id>/config` — global settings
    (`<prefix>/settings/<key>/set`) and per-node writes
    (`<prefix>/rooms/<id>/<key>/set`) never misattribute a device, whatever
    collection they are folded with. Payloads go through `parse_payload` —
    JSON where it parses, raw string otherwise, never raises.
    """
    view: dict = {}
    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        topic = str(rec.get("topic") or "")
        parts = topic.split("/")
        if len(parts) < 4 or parts[-1] != "config" or parts[-3] != "settings":
            continue
        device_id = parts[-2]
        if not device_id:
            continue
        view[device_id] = parse_payload(rec.get("payload", ""))
    return view


# ────────────────────────────────────────────── per-node settings read-back
#
# `publish_setting` (`mqtt set-node`) writes a per-node setting to
# `<prefix>/rooms/<node>/<key>/set` as a retained message — that is what the
# node (any node, not just the addressed one) re-applies from the broker at
# startup, for keys like `room`, `absorption` or `fix`. The settings/devices
# families got their read-back twins in earlier releases; this folds the
# third and last *writing* family, so `set-node` can be verified with the
# broker alone — the exact scenario the MQTT route exists for. (The
# remaining read side — status, telemetry, sightings, distances, presence,
# companion locations — reads state the deployment produces, not state a
# harness command writes.)


def node_settings_view(records: list[dict]) -> dict:
    """Fold per-node setting records into {node_id: {key: parsed value}}.

    Input is `watch()` records from a `<prefix>/rooms/+/+/set` subscription —
    the retained writes `publish_setting` produces — so the returned mapping
    is what each node re-applies at startup. The node and key are the `*`
    segments of the topic, so a record only counts when the topic literally
    reads `<...>/rooms/<node>/<key>/set`: global settings
    (`<prefix>/settings/<key>/set`), per-device configs
    (`<prefix>/settings/<id>/config`), node status/telemetry and the
    sighting/distance/presence families never misattribute a node or a key,
    whatever collection they are folded with. Payloads go through
    `parse_payload` — JSON where it parses, raw string otherwise, never
    raises. Pure: folds records, does no I/O.
    """
    view: dict = {}
    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        topic = str(rec.get("topic") or "")
        parts = topic.split("/")
        if len(parts) < 4 or parts[-1] != "set" or parts[-4] != "rooms":
            continue
        node_id, key = parts[-3], parts[-2]
        if not node_id or not key:
            continue
        view.setdefault(node_id, {})[key] = parse_payload(rec.get("payload", ""))
    return view
    return view


# ─────────────────────────────────────────────────── device presence
#
# ESPresense mirrors each tracked device's presence onto the broker at
# `<prefix>/devices/<device>`: the room name while the device is tracked in
# a room (some producers append a confidence suffix, `room/100`), and the
# bare word `away` when the device has not been seen. This is the topic
# Home Assistant's device_tracker integration consumes, and it is retained —
# so the *broker alone* answers "who is inside, and where", without the
# companion REST API. That read-back completes the mqtt group's fleet of
# retained-state views: settings, per-device configs, node status, node
# telemetry, sightings, distances — and now presence.


def _presence_device_id(topic: str, prefix: str) -> Optional[str]:
    """The device id of a `<prefix>/devices/<device>` topic, else None.

    Only the bare one-level presence shape counts: the raw-distance shape
    (`<prefix>/devices/<device>/<node>`) is a different family and never
    misattributes, and topics outside `prefix` are foreign.
    """
    rest = _presence_strip_prefix(topic, prefix)
    if rest is None:
        return None
    parts = rest.split("/")
    if len(parts) == 2 and parts[0] == "devices" and parts[1]:
        return parts[1]
    return None


def _presence_strip_prefix(topic: str, prefix: str) -> Optional[str]:
    if topic == prefix:
        return ""
    if topic.startswith(prefix + "/"):
        return topic[len(prefix) + 1 :]
    return None


def parse_presence_payload(raw) -> dict:
    """Normalise a device-presence payload to `{"room": str|None, "away": bool}`.

    Accepted spellings, in the order they are tried:
      * `"away"` (case-insensitive) — the not-seen state,
      * a plain room name — `"Kitchen"`, and a `"room/100"` confidence
        suffix is split off, so both firmware spellings land on `"room"`,
      * a JSON object — the `room` (then `state`) key when it is a string.

    Anything else (empty, unknown shapes) returns `{"room": None, "away":
    False}` rather than guessing, and never raises.
    """
    payload = parse_payload(raw)
    if isinstance(payload, dict):
        value = payload.get("room", payload.get("state"))
        if isinstance(value, str):
            return _presence_scalar(value)
        return {"room": None, "away": False}
    return _presence_scalar("" if payload is None else str(payload))


def _presence_scalar(text: str) -> dict:
    value = str(text).strip()
    if not value:
        return {"room": None, "away": False}
    if value.lower() == "away":
        return {"room": None, "away": True}
    room = value.split("/", 1)[0].strip()
    if not room:
        return {"room": None, "away": False}
    return {"room": room, "away": False}


def presence_view(
    records: list[dict], *, prefix: Optional[str] = None, device: Optional[str] = None
) -> dict:
    """Fold `watch()` records into a device → presence mapping.

    Input is `watch()` records from a `<prefix>/devices/+` subscription.
    Per topic, `latest_by_topic` picks the winning record (a retained value
    read-beats in-flight traffic), and `parse_presence_payload` normalises
    it; both retained and live messages count — presence is *current* state,
    unlike the settings views, which fold retained state only. The row
    records `retain` so a caller can tell stored state from fresh transit.

    With `prefix`, topics outside it are dropped; with `device`, every
    other device is dropped. Returns `{"count": N, "inside": [...],
    "away": [...], "devices": {device: {room, away, retain, ts}}}` with the
    device lists sorted, so the output for a given broker state is stable.
    """
    latest = latest_by_topic(records)
    devices: dict = {}
    for topic, rec in latest.items():
        device_id = _presence_device_id(str(topic), prefix or "espresense")
        if device_id is None:
            continue
        if device and device_id != device:
            continue
        presence = parse_presence_payload(rec.get("payload", ""))
        devices[device_id] = {
            "room": presence["room"],
            "away": presence["away"],
            "retain": bool(rec.get("retain")),
            "ts": rec.get("ts"),
        }
    inside = sorted(d for d, r in devices.items() if not r["away"])
    away = sorted(d for d, r in devices.items() if r["away"])
    return {"count": len(devices), "inside": inside, "away": away, "devices": devices}


def presence_rows(snapshot: dict) -> list[dict]:
    """Render a `presence_view` snapshot as human-table rows, sorted by device."""
    rows: list[dict] = []
    for device_id in sorted(snapshot.get("devices", {})):
        entry = snapshot["devices"][device_id]
        rows.append(
            {
                "device": device_id,
                "room": "-" if entry["away"] else entry["room"],
                "presence": "away" if entry["away"] else "inside",
                "retained": entry["retain"],
            }
        )
    return rows


def presence_snapshot(
    host: str,
    *,
    duration: float = 5.0,
    prefix: str = "espresense",
    device_id: Optional[str] = None,
    port: int = 1883,
    username: Optional[str] = None,
    password: Optional[str] = None,
) -> dict:
    """Subscribe to `<prefix>/devices/<device>` for `duration` seconds.

    Returns the presence view plus topic_filter/duration/prefix context —
    the readable counterpart to `mqtt watch '<prefix>/devices/+'`.
    """
    topic_filter = f"{prefix}/devices/{device_id or '+'}"
    records = watch(
        host,
        topic_filter,
        port=port,
        username=username,
        password=password,
        duration=duration,
    )
    out = presence_view(records, prefix=prefix, device=device_id)
    out.update({"topic_filter": topic_filter, "duration": duration, "prefix": prefix})
    return out
