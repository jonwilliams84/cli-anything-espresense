"""External connectors (Espalexa, ESPHome, the MQTT bridge, ...) management.

The companion ships pluggable "connectors" — components that bridge the
ESPresense presence state into external systems: Espalexa (Alexa device
discovery), ESPHome (presence exposed to ESPHome), the MQTT bridge, and
friends. Their settings live OUTSIDE config.yaml, in the companion's own
state, and are served at:

  GET /api/connectors        — every configured connector's settings
  GET /api/connectors/{id}   — one connector (the web UI's per-connector page)
  PUT /api/connectors/{id}   — write a connector's settings; the companion
                               applies them immediately — no config.yaml, no
                               push, no restart — the same surface as the
                               global settings.

Connector identities are the keys of the companion's `Connectors` section
(`mqtt`, `esphome`, `espalexa`, ...) and are matched case-insensitively, the
way the companion's own settings serialisation does. The harness treats the
LIST response as the truth (`get` narrows it), so an unknown connector id is
reported as "not configured" rather than depending on a 404 body shape; rows
carry whatever keys the running companion version serialises (camelCase and
snake_case spellings of `type` / `enabled` / `description` are both handled).
"""

from __future__ import annotations

from typing import Any, Optional

from cli_anything.espresense.utils.companion_client import CompanionClient


class ConnectorError(RuntimeError):
    pass


# The connectors the companion project ships, with a one-line purpose each.
# The companion owns the actual set (a newer release may add/move them) — the
# runtime truth is always `connectors list`; this catalog only tells an agent
# what the keys are for before it goes looking.
KNOWN_TYPES: tuple[dict, ...] = (
    {
        "type": "espalexa",
        "description": "Bridge tracked devices to Alexa (Echo) presence via Espalexa",
    },
    {
        "type": "esphome",
        "description": "Expose room presence to ESPHome devices/automations",
    },
    {
        "type": "mqtt",
        "description": "Publish rooms/devices state to the MQTT broker",
    },
)


def normalize_id(connector_id: str) -> str:
    """Normalise a connector id (strip whitespace) — empty ids are refused."""
    text = (connector_id or "").strip()
    if not text:
        raise ConnectorError("connector id must be non-empty")
    return text.lower()


def _first_key(entry: dict, *names: str) -> Any:
    """First key of NAMES present in ENTRY (camelCase/snake_case tolerant)."""
    for name in names:
        if name in entry:
            return entry[name]
    return None


def _identity(entry: dict) -> Optional[str]:
    if not isinstance(entry, dict):
        return None
    value = _first_key(entry, "type", "Type", "id", "Id", "ID")
    if isinstance(value, str):
        return value.lower()
    return None


def find(connectors: list, connector_id: str) -> Optional[dict]:
    """One connector's settings from a LIST response, or None.

    Ids are matched case-insensitively against whichever identity key the
    companion version serialises (`type` / `id`).
    """
    wanted = normalize_id(connector_id)
    for entry in connectors or []:
        if _identity(entry) == wanted:
            return entry
    return None


def _as_list(response: Any) -> list:
    if response is None:
        raise ConnectorError("companion returned no connectors payload")
    if isinstance(response, list):
        return [entry for entry in response if isinstance(entry, dict)]
    if isinstance(response, dict):
        # tolerate a wrapped container or an id->settings mapping
        for key in ("connectors", "items", "value"):
            if isinstance(response.get(key), list):
                return [entry for entry in response[key] if isinstance(entry, dict)]
        # a single connector's settings dict (identity key present)
        if _identity(response) is not None:
            return [response]
        if response and all(isinstance(v, dict) for v in response.values()):
            out = []
            for key, entry in response.items():
                if "type" not in entry and "Type" not in entry:
                    entry = {**entry, "type": key}
                out.append(entry)
            return out
    raise ConnectorError(
        f"companion returned an unexpected connectors payload ({type(response).__name__})"
    )


def list_connectors(client: CompanionClient) -> list[dict]:
    """Every configured connector's settings (GET /api/connectors)."""
    return _as_list(client.get("/api/connectors"))


def rows(connectors_list: list) -> list[dict]:
    """Table rows for `connectors list`: type / enabled / description."""
    out: list[dict] = []
    for entry in connectors_list:
        enabled = _first_key(entry, "enabled", "Enabled")
        out.append(
            {
                "type": _first_key(entry, "type", "Type", "id", "Id"),
                "enabled": bool(enabled) if enabled is not None else None,
                "description": _first_key(entry, "description", "Description"),
            }
        )
    return out


def get_connector(client: CompanionClient, connector_id: str) -> dict:
    """One connector's full settings; ConnectorError when not configured."""
    found = find(list_connectors(client), connector_id)
    if found is None:
        raise ConnectorError(
            f"connector '{normalize_id(connector_id)}' is not configured on the companion — "
            "'connectors list' shows what is; KNOWN_TYPES lists the ones the companion ships"
        )
    return found


def merge_settings(current: dict, patch: dict) -> dict:
    """Deep-merge PATCH onto CURRENT without mutating either input.

    Nested dicts merge recursively (so a patch may tune one sub-key of a
    settings blob); every other type replaces the current value wholesale.
    """
    merged: dict = dict(current)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge_settings(merged[key], value)
        else:
            merged[key] = value
    return merged


def describe_types() -> list[dict]:
    """The connector types the companion ships (catalog, not live state)."""
    return [dict(entry) for entry in KNOWN_TYPES]


def update_connector(
    client: CompanionClient,
    connector_id: str,
    *,
    patch: Optional[dict] = None,
    replace: Optional[dict] = None,
    dry_run: bool = False,
) -> dict:
    """Write one connector's settings (PUT /api/connectors/{id}).

    Two modes:
      * ``replace`` (a full settings object, e.g. a raw JSON payload) is PUT
        as-is — the escape hatch for a connector that is not configured yet;
      * ``patch`` is deep-merged onto the connector's CURRENT settings first
        (so `--enable` only flips the one flag), which is why the current
        settings are fetched first.
    The companion applies connector settings immediately — no restart involved.
    """
    cid = normalize_id(connector_id)
    if replace is not None:
        payload = replace
        mode = "replace"
    elif patch:
        try:
            current = get_connector(client, cid)
        except ConnectorError as exc:
            raise ConnectorError(
                f"connector '{cid}' is not configured on the companion; "
                "patch needs current settings — send a full JSON payload instead"
            ) from exc
        payload = merge_settings(current, patch)
        mode = "patch"
    else:
        raise ConnectorError(
            "nothing to apply: pass a JSON payload, or use --enable/--disable/"
            "--description/--set to patch the current settings"
        )
    out = {
        "type": cid,
        "mode": mode,
        "applied": payload,
        "dry_run": bool(dry_run),
    }
    if not dry_run:
        client.put(f"/api/connectors/{cid}", json=payload)
    return out
