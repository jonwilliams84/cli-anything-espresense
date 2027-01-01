"""Unit tests for cli-anything-espresense core modules.

These exercise the YAML edit logic against synthetic config docs — no
network, no kubectl, no MQTT broker required.
"""

from __future__ import annotations

import math

import pytest

from unittest.mock import MagicMock, patch

from cli_anything.espresense.core import (
    calibration as calibration_core,
    config_devices as config_devices_core,
    config_yaml as config_yaml_core,
    connectors as connectors_core,
    devices,
    global_settings as global_settings_core,
    history as history_core,
    k8s_backend,
    mqtt as mqtt_core,
    nodes as nodes_core,
    settings as settings_core,
    telemetry as telemetry_core,
)
from cli_anything.espresense.core import rooms as rooms_core
from cli_anything.espresense.core.node_direct import NodeClient, NodeError
from cli_anything.espresense.utils import yaml_io


SAMPLE = """\
floors:
  - id: ground
    name: Ground Floor
    rooms:
      - name: Kitchen
        points: [[0,0],[1,0],[1,1],[0,1]]
      - name: Hall
        points: [[1,0],[2,0],[2,1],[1,1]]
  - id: first
    name: First Floor
    rooms:
      - name: Spare Room
        points: [[0,0],[1,0],[1,1],[0,1]]
      - name: Noah Bedroom
        points: [[1,0],[2,0],[2,1],[1,1]]
      - name: Sophie Bedroom
        points: [[2,0],[3,0],[3,1],[2,1]]
      - name: Master Bedroom
        points: [[3,0],[4,0],[4,1],[3,1]]

nodes:
  - name: kitchen
    point: [0.5, 0.5, 1.0]
    floors: ["ground"]
    room: Kitchen
  - name: noah-bedroom
    point: [0.5, 0.5, 1.0]
    floors: ["first"]
    room: "Sophie Bedroom "
  - name: sophie-bedroom
    point: [1.5, 0.5, 1.0]
    floors: ["first"]
    room: "Spare Room "
  - name: spare-room
    point: [2.5, 0.5, 1.0]
    floors: ["first"]
    room: Noah Bedroom
  - name: bedroom
    point: [3.5, 0.5, 1.0]
    floors: ["first"]
    room: "Master Bedroom "
"""


@pytest.fixture
def parsed():
    return yaml_io.load(SAMPLE)


# ── rooms.list_rooms ────────────────────────────────────────────────────────


class TestListRooms:
    def test_all_floors(self, parsed):
        rows = rooms_core.list_rooms(parsed)
        if len(rows) != 6:
            pytest.fail("Expected 6 rooms across all floors")
        names = [r["room_name"] for r in rows]
        if "Kitchen" not in names:
            pytest.fail("Kitchen should appear in room list")
        if "Sophie Bedroom" not in names:
            pytest.fail("Sophie Bedroom should appear in room list")

    def test_floor_filter(self, parsed):
        rows = rooms_core.list_rooms(parsed, floor_id="first")
        if len(rows) != 4:
            pytest.fail(f"Expected 4 rows on first floor, got {len(rows)}")
        if not all(r["floor_id"] == "first" for r in rows):
            pytest.fail("Not all rows have floor_id first")

    def test_node_assignment_strips_whitespace(self, parsed):
        rows = rooms_core.list_rooms(parsed, floor_id="first")
        by_name = {r["room_name"]: r for r in rows}
        # noah-bedroom node's `room: Sophie Bedroom ` (trailing space) should
        # still join to the Sophie Bedroom polygon thanks to strip()
        if "noah-bedroom" not in by_name["Sophie Bedroom"]["node_names"]:
            pytest.fail("noah-bedroom not found in node_names for Sophie Bedroom")


# ── rooms.rename ────────────────────────────────────────────────────────────


class TestRename:
    def test_simple_rename(self, parsed):
        summary = rooms_core.rename(parsed, "Kitchen", "Cook Room")
        # B101 fix: use pytest.fail instead of assert to prevent removal with -O
        if summary["rooms_renamed"] != 1:
            pytest.fail(f"Expected rooms_renamed == 1, got {summary['rooms_renamed']}")
        if summary["nodes_repointed"] != 1:
            pytest.fail(
                f"Expected nodes_repointed == 1, got {summary['nodes_repointed']}"
            )  # kitchen node
        if parsed["floors"][0]["rooms"][0]["name"] != "Cook Room":
            pytest.fail(
                f"Expected room name 'Cook Room', got {parsed['floors'][0]['rooms'][0]['name']}"
            )
        # node's room ref updated too
        kitchen_node = next(n for n in parsed["nodes"] if n["name"] == "kitchen")
        if kitchen_node["room"] != "Cook Room":
            pytest.fail(f"Expected kitchen node room == 'Cook Room', got {kitchen_node['room']}")

    def test_rename_strips_node_whitespace_globally(self, parsed):
        summary = rooms_core.rename(parsed, "Sophie Bedroom", "Sophie Bedroom NEW")
        # `noah-bedroom` had room "Sophie Bedroom " with trailing space; after
        # strip and rename it should now point to "Sophie Bedroom NEW".
        noah = next(n for n in parsed["nodes"] if n["name"] == "noah-bedroom")
        if noah["room"] != "Sophie Bedroom NEW":
            pytest.fail(f"Expected noah node room == 'Sophie Bedroom NEW', got {noah['room']}")
        # And `bedroom` node had room "Master Bedroom " — whitespace stripped
        # but value not renamed (since we renamed Sophie Bedroom only).
        bedroom = next(n for n in parsed["nodes"] if n["name"] == "bedroom")
        if bedroom["room"] != "Master Bedroom":
            pytest.fail(f"Expected bedroom node room == 'Master Bedroom', got {bedroom['room']}")
        if summary["whitespace_fixes"] < 2:
            pytest.fail(f"Expected whitespace_fixes >= 2, got {summary['whitespace_fixes']}")

    def test_rename_noop(self, parsed):
        summary = rooms_core.rename(parsed, "Spare Room", "Spare Room")
        if summary["rooms_renamed"] != 0:
            pytest.fail("Expected rooms_renamed == 0 for no-op rename")
        if summary["nodes_repointed"] != 0:
            pytest.fail("Expected nodes_repointed == 0 for no-op rename")


# ── rooms.rotate ────────────────────────────────────────────────────────────


class TestRotate:
    def test_three_way_cycle(self, parsed):
        """The actual real-world case: A→B→C→A rotation should leave each
        physical polygon labeled with the post-rotation room name."""
        rooms_core.rotate(
            parsed,
            {
                "Spare Room": "Noah Bedroom",
                "Noah Bedroom": "Sophie Bedroom",
                "Sophie Bedroom": "Spare Room",
            },
        )
        # All three should have rotated
        names = [r["name"] for r in parsed["floors"][1]["rooms"]]
        if sorted(names) != sorted(
            ["Noah Bedroom", "Sophie Bedroom", "Spare Room", "Master Bedroom"]
        ):
            pytest.fail("Expected rotated room names after three-way cycle")
        # Floor index 0 -> originally "Spare Room", now "Noah Bedroom"
        if parsed["floors"][1]["rooms"][0]["name"] != "Noah Bedroom":
            pytest.fail(
                f"Expected rooms[0].name == 'Noah Bedroom', got {parsed['floors'][1]['rooms'][0]['name']}"
            )
        if parsed["floors"][1]["rooms"][1]["name"] != "Sophie Bedroom":
            pytest.fail(
                f"Expected rooms[1].name == 'Sophie Bedroom', got {parsed['floors'][1]['rooms'][1]['name']}"
            )
        if parsed["floors"][1]["rooms"][2]["name"] != "Spare Room":
            pytest.fail(
                f"Expected rooms[2].name == 'Spare Room', got {parsed['floors'][1]['rooms'][2]['name']}"
            )
        # Node room: references should follow the rotation too
        n_noah = next(n for n in parsed["nodes"] if n["name"] == "noah-bedroom")
        n_sophie = next(n for n in parsed["nodes"] if n["name"] == "sophie-bedroom")
        n_spare = next(n for n in parsed["nodes"] if n["name"] == "spare-room")
        # noah-bedroom's room was "Sophie Bedroom" (with trailing space, stripped),
        # which rotated -> "Spare Room"
        if n_noah["room"] != "Spare Room":
            pytest.fail(f"Expected n_noah['room'] == 'Spare Room', got {n_noah['room']}")
        # sophie-bedroom's room was "Spare Room" -> rotated to "Noah Bedroom"
        if n_sophie["room"] != "Noah Bedroom":
            pytest.fail(f"Expected n_sophie['room'] == 'Noah Bedroom', got {n_sophie['room']}")
        # spare-room's room was "Noah Bedroom" -> rotated to "Sophie Bedroom"
        if n_spare["room"] != "Sophie Bedroom":
            pytest.fail(f"Expected n_spare['room'] == 'Sophie Bedroom', got {n_spare['room']}")
        # Master Bedroom node should be untouched
        n_master = next(n for n in parsed["nodes"] if n["name"] == "bedroom")
        if not n_master["room"] == "Master Bedroom":
            pytest.fail("Assertion failed")

    def test_rotate_rejects_duplicate_new(self, parsed):
        # dict literals can't have duplicate keys, so only `new` collisions
        # are reachable from CLI parsing. The validator should still catch it.
        with pytest.raises(ValueError, match="duplicate"):
            rooms_core.rotate(parsed, {"Kitchen": "X", "Hall": "X"})


# ── rooms.repoint_node ──────────────────────────────────────────────────────


class TestRepointNode:
    def test_found(self, parsed):
        out = rooms_core.repoint_node(parsed, "noah-bedroom", "Noah Bedroom")
        if out["found"] is not True:
            pytest.fail("Assertion failed")
        if not out["after"] == "Noah Bedroom":
            pytest.fail("Assertion failed")
        n = next(n for n in parsed["nodes"] if n["name"] == "noah-bedroom")
        if not n["room"] == "Noah Bedroom":
            pytest.fail("Assertion failed")

    def test_missing(self, parsed):
        out = rooms_core.repoint_node(parsed, "ghost-node", "Anywhere")
        if out["found"] is not False:
            pytest.fail("Assertion failed")


# ── nodes module ────────────────────────────────────────────────────────────


class TestNodesCore:
    def test_list_config_nodes_strips_whitespace(self, parsed):
        rows = nodes_core.list_config_nodes(parsed)
        by_name = {r["name"]: r for r in rows}
        if not by_name["noah-bedroom"]["room"] == "Sophie Bedroom":
            pytest.fail("Assertion failed")
        if not by_name["noah-bedroom"]["room_raw"] == "Sophie Bedroom ":
            pytest.fail("Assertion failed")

    def test_rename_in_config(self, parsed):
        out = nodes_core.rename_in_config(parsed, "spare-room", "noah-bedroom-new")
        if out["found"] is not True:
            pytest.fail("Assertion failed")
        names = [n["name"] for n in parsed["nodes"]]
        if not "spare-room" not in names:
            pytest.fail("Assertion failed")
        if "noah-bedroom-new" not in names:
            pytest.fail("Assertion failed")

    def test_set_point(self, parsed):
        out = nodes_core.set_point(parsed, "kitchen", [9.0, 8.0, 7.0])
        if out["found"] is not True:
            pytest.fail("Assertion failed")
        n = next(n for n in parsed["nodes"] if n["name"] == "kitchen")
        if not list(n["point"]) == [9.0, 8.0, 7.0]:
            pytest.fail("Assertion failed")

    def test_remove(self, parsed):
        if nodes_core.remove(parsed, "kitchen") is not True:
            pytest.fail("Assertion failed")
        names = [n["name"] for n in parsed["nodes"]]
        if not "kitchen" not in names:
            pytest.fail("Assertion failed")
        if nodes_core.remove(parsed, "ghost") is not False:
            pytest.fail("Assertion failed")


# ── yaml_io round-trip ──────────────────────────────────────────────────────


class TestYamlIO:
    def test_round_trip_preserves_structure(self):
        parsed = yaml_io.load(SAMPLE)
        text = yaml_io.dumps(parsed)
        reparsed = yaml_io.load(text)
        # node count, room count, names all preserved
        if not len(reparsed["nodes"]) == len(parsed["nodes"]):
            pytest.fail("Assertion failed")
        if not sum(len(f["rooms"]) for f in reparsed["floors"]) == 6:
            pytest.fail("Assertion failed")

    def test_edit_then_round_trip(self):
        parsed = yaml_io.load(SAMPLE)
        rooms_core.rotate(
            parsed,
            {
                "Spare Room": "Noah Bedroom",
                "Noah Bedroom": "Sophie Bedroom",
                "Sophie Bedroom": "Spare Room",
            },
        )
        text = yaml_io.dumps(parsed)
        if "Noah Bedroom" not in text:
            pytest.fail("Assertion failed")
        if "Sophie Bedroom" not in text:
            pytest.fail("Assertion failed")
        if "Spare Room" not in text:
            pytest.fail("Assertion failed")
        # round-trip stable
        reparsed = yaml_io.load(text)
        first_rooms = [r["name"] for r in reparsed["floors"][1]["rooms"]]
        if not first_rooms[0] == "Noah Bedroom":
            pytest.fail("Assertion failed")
        if not first_rooms[1] == "Sophie Bedroom":
            pytest.fail("Assertion failed")
        if not first_rooms[2] == "Spare Room":
            pytest.fail("Assertion failed")


# ── Regression: B101 assert_used fixes ───────────────────────────────────────
# The following tests replace assert statements that were flagged by bandit
# B101 (assert_used). Each guarded assertion is now expressed as a pytest.fail()
# call so the check is never optimized away. These tests verify the SAME
# conditions but in a dedicated regression class.


class TestB101Regression:
    """Regression tests: previously used bare assert, now use pytest.fail().
    These ensure the checks cannot be silently stripped by -O compilation.
    """

    def test_list_rooms_floor_filter_returns_correct_count(self, parsed):
        """Regression for former assert len(rows) == 4 (line 78)."""
        rows = rooms_core.list_rooms(parsed, floor_id="first")
        expected = 4
        if len(rows) != expected:
            pytest.fail(f"Expected {expected} rooms on floor 'first', got {len(rows)}")

    def test_list_rooms_floor_filter_all_match_floor(self, parsed):
        """Regression for former assert all(... for r in rows) (line 79)."""
        rows = rooms_core.list_rooms(parsed, floor_id="first")
        mismatches = [r for r in rows if r["floor_id"] != "first"]
        if mismatches:
            pytest.fail(
                f"Expected all rows to have floor_id 'first', but found mismatches: {mismatches}"
            )

    def test_node_assignment_whitespace_stripping(self, parsed):
        """Regression for former assert 'noah-bedroom' in node_names (line 86).

        The noah-bedroom node has room: "Sophie Bedroom " (trailing space).
        list_rooms must strip whitespace so the node joins the Sophie Bedroom
        polygon correctly.
        """
        rows = rooms_core.list_rooms(parsed, floor_id="first")
        by_name = {r["room_name"]: r for r in rows}
        if "Sophie Bedroom" not in by_name:
            pytest.fail(
                "Sophie Bedroom not found in room list — whitespace stripping may be broken"
            )
        if "noah-bedroom" not in by_name["Sophie Bedroom"]["node_names"]:
            pytest.fail(
                "noah-bedroom node not assigned to Sophie Bedroom — "
                "whitespace stripping of node room field may be broken"
            )

    def test_rename_returns_rooms_renamed_count(self, parsed):
        """Regression for former assert summary["rooms_renamed"] == 1 (line 94).

        Ensures rename returns the correct count of rooms renamed.
        """
        summary = rooms_core.rename(parsed, "Kitchen", "Cook Room")
        expected = 1
        if summary["rooms_renamed"] != expected:
            pytest.fail(f"Expected rooms_renamed == {expected}, got {summary['rooms_renamed']}")

    def test_rename_returns_nodes_repointed_count(self, parsed):
        """Regression for former assert summary["nodes_repointed"] == 1 (line 95).

        Ensures rename returns the correct count of nodes repointed.
        """
        summary = rooms_core.rename(parsed, "Kitchen", "Cook Room")
        expected = 1  # kitchen node
        if summary["nodes_repointed"] != expected:
            pytest.fail(f"Expected nodes_repointed == {expected}, got {summary['nodes_repointed']}")

    def test_rename_updates_floor_room_name(self, parsed):
        """Regression for former assert parsed["floors"][0]["rooms"][0]["name"] == "Cook Room" (line 96).

        Ensures the actual room name in the floor data structure is updated.
        """
        rooms_core.rename(parsed, "Kitchen", "Cook Room")
        actual = parsed["floors"][0]["rooms"][0]["name"]
        expected = "Cook Room"
        if actual != expected:
            pytest.fail(f"Expected room name '{expected}', got '{actual}'")


# ── global_settings ─────────────────────────────────────────────────────────
# The companion's deployment-wide settings (GET/POST /api/settings), which
# live outside config.yaml and are therefore reachable by no other module.


class FakeCompanion:
    """Records get/post calls against /api/settings like the real client."""

    def __init__(self, state: dict):
        self.state = state
        self.posts: list[dict] = []

    def get(self, path: str, params=None):
        assert path == global_settings_core.SETTINGS_API_PATH
        return dict(self.state)

    def post(self, path: str, json=None, data=None):
        assert path == global_settings_core.SETTINGS_API_PATH
        self.posts.append(dict(json))
        self.state.update(json)
        return {"ok": True}


class TestGlobalSettingsFetch:
    def test_returns_full_mapping_redacted(self):
        client = FakeCompanion({"telemetry": True, "expiration": 300, "mqtt_token": "s3cr3t"})
        out = global_settings_core.fetch(client)
        assert out["source"] == "/api/settings"
        assert out["settings"]["telemetry"] is True
        assert out["settings"]["mqtt_token"] == settings_core.REDACTED

    def test_reveal_passes_values_through(self):
        client = FakeCompanion({"mqtt_token": "s3cr3t"})
        out = global_settings_core.fetch(client, reveal=True)
        assert out["settings"]["mqtt_token"] == "s3cr3t"

    def test_single_key_read(self):
        client = FakeCompanion({"expiration": 300})
        out = global_settings_core.fetch(client, key="expiration")
        assert out == {"key": "expiration", "found": True, "value": 300, "secret": False}

    def test_single_secret_key_is_masked(self):
        client = FakeCompanion({"broker_password": "hunter2"})
        out = global_settings_core.fetch(client, key="broker_password")
        assert out["secret"] is True
        assert out["value"] == settings_core.REDACTED

    def test_single_secret_key_revealed(self):
        client = FakeCompanion({"broker_password": "hunter2"})
        out = global_settings_core.fetch(client, key="broker_password", reveal=True)
        assert out["value"] == "hunter2"

    def test_unknown_key_raises(self):
        client = FakeCompanion({"expiration": 300})
        with pytest.raises(global_settings_core.GlobalSettingsError, match="no_such_key"):
            global_settings_core.fetch(client, key="no_such_key")

    def test_error_names_settings_keys(self):
        client = FakeCompanion({})
        with pytest.raises(global_settings_core.GlobalSettingsError, match="settings-keys"):
            global_settings_core.fetch(client, key="nope")


class TestGlobalSettingsUpdate:
    def test_declared_kind_is_applied_for_known_keys(self):
        """expiration is declared int, so '300' must post as the number 300."""
        client = FakeCompanion({"expiration": 600})
        out = global_settings_core.update(client, "expiration", "300")
        assert client.posts == [{"expiration": 300}]
        assert out["after"] == 300
        assert out["before"] == 600
        assert out["changed"] is True

    def test_bool_key_coerces(self):
        client = FakeCompanion({"telemetry": True})
        out = global_settings_core.update(client, "telemetry", "off")
        assert client.posts == [{"telemetry": False}]
        assert out["after"] is False

    def test_json_key_parses_objects(self):
        client = FakeCompanion({})
        global_settings_core.update(client, "gps", '{"lat":51.5,"lng":-0.1}')
        assert client.posts == [{"gps": {"lat": 51.5, "lng": -0.1}}]

    def test_unknown_key_falls_back_to_auto(self):
        client = FakeCompanion({})
        global_settings_core.update(client, "brand_new_knob", "42")
        assert client.posts == [{"brand_new_knob": 42}]

    def test_explicit_kind_overrides_declared(self):
        client = FakeCompanion({})
        # 'on' is a legal channel label — force it to stay a string.
        global_settings_core.update(client, "expiration", "on", kind="str")
        assert client.posts == [{"expiration": "on"}]

    def test_unchanged_value_reports_changed_false(self):
        client = FakeCompanion({"expiration": 300})
        out = global_settings_core.update(client, "expiration", "300")
        assert out["changed"] is False

    def test_secret_values_are_masked_in_summary(self):
        client = FakeCompanion({"api_key": "abc"})
        out = global_settings_core.update(client, "api_key", "xyz")
        assert out["secret"] is True
        assert out["before"] == settings_core.REDACTED
        assert out["after"] == settings_core.REDACTED

    def test_bad_value_raises(self):
        client = FakeCompanion({})
        with pytest.raises(global_settings_core.GlobalSettingsError, match="integer"):
            global_settings_core.update(client, "expiration", "soon")

    def test_empty_key_raises(self):
        client = FakeCompanion({})
        with pytest.raises(global_settings_core.GlobalSettingsError, match="non-empty"):
            global_settings_core.update(client, "", "1")

    def test_key_with_slash_raises(self):
        client = FakeCompanion({})
        with pytest.raises(global_settings_core.GlobalSettingsError, match="/"):
            global_settings_core.update(client, "a/b", "1")


class TestGlobalSettingsDescribe:
    def test_lists_known_keys_sorted(self):
        keys = [row["key"] for row in global_settings_core.describe()]
        assert keys == sorted(keys)
        assert {"telemetry", "expiration", "gps"} <= set(keys)

    def test_rows_carry_kind_and_description(self):
        row = next(r for r in global_settings_core.describe() if r["key"] == "gps")
        assert row["kind"] == "json"
        assert "GPS" in row["description"]


class TestMqttPublishGlobalSetting:
    """The broker-side twin — topic shape, payload stringification, guard."""

    def _publish(self, value, key="expiration", retain=True, prefix="espresense"):
        with patch("cli_anything.espresense.core.mqtt.mqtt") as mock_mqtt:
            fake = MagicMock()
            mock_mqtt.Client.return_value = fake
            out = mqtt_core.publish_global_setting(
                "broker.local", key, value, retain=retain, prefix=prefix
            )
        return out, fake, mock_mqtt

    def test_topic_and_payload(self):
        out, fake, _ = self._publish(300)
        assert out["topic"] == "espresense/settings/expiration/set"
        assert out["payload"] == "300"
        fake.publish.assert_called_once_with(out["topic"], "300", qos=0, retain=True)

    def test_json_value_passes_as_json_text(self):
        out, _, _ = self._publish({"lat": 51.5}, key="gps")
        assert out["payload"] == '{"lat": 51.5}'

    def test_bool_value(self):
        out, _, _ = self._publish(True, key="telemetry")
        assert out["payload"] == "true"

    def test_no_retain(self):
        _, fake, _ = self._publish("1", retain=False)
        assert fake.publish.call_args[1]["retain"] is False

    def test_custom_prefix(self):
        out, _, _ = self._publish("1", prefix="home")
        assert out["topic"] == "home/settings/expiration/set"

    def test_empty_key_rejected(self):
        with pytest.raises(mqtt_core.MqttError, match="non-empty"):
            mqtt_core.publish_global_setting("broker.local", "", "1")

    def test_key_with_slash_rejected(self):
        with pytest.raises(mqtt_core.MqttError, match="/"):
            mqtt_core.publish_global_setting("broker.local", "a/b", "1")

    def test_client_disconnected_even_on_publish_failure(self):
        with patch("cli_anything.espresense.core.mqtt.mqtt") as mock_mqtt:
            fake = MagicMock()
            fake.publish.return_value.wait_for_publish.side_effect = RuntimeError("boom")
            mock_mqtt.Client.return_value = fake
            with pytest.raises(RuntimeError, match="boom"):
                mqtt_core.publish_global_setting("broker.local", "expiration", "1")
            fake.disconnect.assert_called_once()


# ════════════════════════════════════════════════════ telemetry (live queries)


def _dist_rec(topic, payload, ts=1000.0):
    return {"topic": topic, "payload": payload, "ts": ts}


class TestParseDistancePayload:
    """Nodes have shipped both a bare number and a JSON object as distance."""

    def test_plain_float(self):
        assert telemetry_core.parse_distance_payload("3.4") == 3.4

    def test_plain_int_string(self):
        assert telemetry_core.parse_distance_payload("3") == 3.0

    def test_json_object_with_distance(self):
        assert telemetry_core.parse_distance_payload('{"distance": 2.5, "rssi": -70}') == 2.5

    def test_json_without_distance_key(self):
        assert telemetry_core.parse_distance_payload('{"rssi": -70}') is None

    def test_non_numeric_distance_key(self):
        assert telemetry_core.parse_distance_payload('{"distance": "far"}') is None

    def test_boolean_distance_is_not_a_number(self):
        # bool is an int subclass in Python — must be rejected explicitly.
        assert telemetry_core.parse_distance_payload('{"distance": true}') is None

    def test_json_array_is_not_a_distance(self):
        assert telemetry_core.parse_distance_payload("[1, 2]") is None

    def test_garbage_is_none(self):
        assert telemetry_core.parse_distance_payload("not a distance") is None

    def test_empty_payload(self):
        assert telemetry_core.parse_distance_payload("") is None
        assert telemetry_core.parse_distance_payload(None) is None

    def test_whitespace_is_tolerated(self):
        assert telemetry_core.parse_distance_payload("  1.25 \n") == 1.25


class TestTopicParsing:
    def test_distance_topic_roundtrip(self):
        assert telemetry_core._parse_distance_topic(
            "espresense/rooms/kitchen/devices/apple:1", "espresense"
        ) == ("kitchen", "apple:1")

    def test_distance_topic_custom_prefix(self):
        assert telemetry_core._parse_distance_topic("home/rooms/kitchen/devices/d1", "home") == (
            "kitchen",
            "d1",
        )

    def test_distance_topic_wrong_prefix_is_ignored(self):
        assert telemetry_core._parse_distance_topic("other/rooms/a/devices/b", "espresense") is None

    def test_distance_topic_wrong_depth_is_ignored(self):
        assert (
            telemetry_core._parse_distance_topic("espresense/rooms/a/devices/b/extra", "x") is None
        )
        assert telemetry_core._parse_distance_topic("espresense/rooms/a", "x") is None

    def test_distance_topic_non_devices_branch_is_ignored(self):
        assert (
            telemetry_core._parse_distance_topic("espresense/rooms/kitchen/telemetry", "x") is None
        )

    def test_status_topic(self):
        assert telemetry_core._parse_status_topic("espresense/rooms/kitchen/status", "x") is None
        assert telemetry_core._parse_status_topic("x/rooms/kitchen/status", "x") == "kitchen"

    def test_status_topic_wrong_shape(self):
        assert telemetry_core._parse_status_topic("x/rooms/kitchen/telemetry", "x") is None
        assert telemetry_core._parse_status_topic("x/rooms/kitchen/status/extra", "x") is None

    def test_empty_topic_is_ignored(self):
        assert telemetry_core._parse_distance_topic("", "espresense") is None
        assert telemetry_core._parse_status_topic(None, "espresense") is None


class TestAggregateDistances:
    RECORDS = [
        _dist_rec("espresense/rooms/kitchen/devices/d1", "3.0"),
        _dist_rec("espresense/rooms/hall/devices/d1", "5.0", ts=101.0),
        _dist_rec("espresense/rooms/hall/devices/d1", "4.0", ts=102.0),
        _dist_rec("espresense/rooms/kitchen/devices/d2", '{"distance": 2.0}'),
        _dist_rec("espresense/rooms/kitchen/devices/d2", "not-a-number"),
        _dist_rec("other/rooms/kitchen/devices/d2", "9.9"),
        _dist_rec("espresense/rooms/kitchen/telemetry", "{}"),
    ]

    def test_aggregates_per_device_and_node(self):
        snap = telemetry_core.aggregate_distances(self.RECORDS)
        d1 = snap["devices"]["d1"]
        assert set(d1) == {"kitchen", "hall"}
        assert d1["kitchen"] == {
            "samples": 1,
            "min": 3.0,
            "max": 3.0,
            "distance": 3.0,
            "last_ts": 1000.0,
        }
        # hall saw two samples; the most recent (4.0) wins as `distance`
        assert d1["hall"]["distance"] == 4.0
        assert d1["hall"]["samples"] == 2
        assert d1["hall"]["min"] == 4.0
        assert d1["hall"]["max"] == 5.0

    def test_message_count_counts_only_usable_records(self):
        snap = telemetry_core.aggregate_distances(self.RECORDS)
        # 3 usable distance records; garbage topics/payloads are not counted
        assert snap["messages"] == 4

    def test_device_filter(self):
        snap = telemetry_core.aggregate_distances(self.RECORDS, device_id="d2")
        assert set(snap["devices"]) == {"d2"}

    def test_node_filter(self):
        snap = telemetry_core.aggregate_distances(self.RECORDS, node_id="kitchen")
        for dev in snap["devices"]:
            assert set(snap["devices"][dev]) == {"kitchen"}

    def test_custom_prefix(self):
        recs = [_dist_rec("home/rooms/kitchen/devices/d1", "1.0")]
        snap = telemetry_core.aggregate_distances(recs, prefix="home")
        assert "d1" in snap["devices"]
        assert "kitchen" in snap["devices"]["d1"]

    def test_last_ts_is_recorded(self):
        snap = telemetry_core.aggregate_distances(self.RECORDS)
        assert snap["devices"]["d1"]["hall"]["last_ts"] == 102.0

    def test_no_records_yields_empty(self):
        assert telemetry_core.aggregate_distances([]) == {"devices": {}, "messages": 0}


class TestNearest:
    def test_sorted_by_distance(self):
        devices = {
            "d1": {
                "hall": {"distance": 5.0, "samples": 1, "min": 5.0, "max": 5.0},
                "kitchen": {"distance": 2.0, "samples": 3, "min": 1.5, "max": 2.2},
            }
        }
        out = telemetry_core.nearest(devices)["d1"]
        assert [r["node"] for r in out] == ["kitchen", "hall"]

    def test_empty_device_has_empty_ranking(self):
        assert telemetry_core.nearest({"d1": {}}) == {"d1": []}


class TestDistanceRows:
    def test_rows_flag_closest_node_and_are_sorted(self):
        snap = telemetry_core.aggregate_distances(
            [
                _dist_rec("espresense/rooms/hall/devices/d1", "5.0"),
                _dist_rec("espresense/rooms/kitchen/devices/d1", "2.0"),
            ]
        )
        snap["nearest"] = telemetry_core.nearest(snap["devices"])
        rows = telemetry_core.distance_rows(snap)
        # sorted by distance within the device: kitchen (closest) first
        assert rows[0]["node"] == "kitchen"
        assert rows[0]["nearest"] is True
        assert rows[1]["node"] == "hall"
        assert rows[1]["nearest"] is False
        assert all(r["device"] == "d1" for r in rows)

    def test_derives_nearest_when_snapshot_lacks_it(self):
        snap = telemetry_core.aggregate_distances(
            [_dist_rec("espresense/rooms/hall/devices/d1", "5.0")]
        )
        rows = telemetry_core.distance_rows(snap)
        assert rows[0]["nearest"] is True

    def test_empty_snapshot_gives_no_rows(self):
        assert telemetry_core.distance_rows({"devices": {}, "messages": 0}) == []


class TestDistanceSnapshot:
    def test_subscribes_and_aggregates(self):
        records = [_dist_rec("espresense/rooms/kitchen/devices/d1", "3.0")]
        with patch.object(mqtt_core, "watch", return_value=records) as mock_watch:
            out = telemetry_core.distance_snapshot("broker.local", duration=2.5)
        mock_watch.assert_called_once_with(
            "broker.local",
            "espresense/devices/+/+",
            port=1883,
            username=None,
            password=None,
            duration=2.5,
        )
        assert out["devices"]["d1"]["kitchen"]["distance"] == 3.0
        assert out["topic_filter"] == "espresense/devices/+/+"
        assert out["duration"] == 2.5
        assert out["nearest"]["d1"][0]["node"] == "kitchen"

    def test_filters_are_forwarded(self):
        with patch.object(mqtt_core, "watch", return_value=[]) as mock_watch:
            telemetry_core.distance_snapshot(
                "broker.local", device_id="d1", node_id="kitchen", prefix="home"
            )
        assert mock_watch.call_args[0][1] == "home/devices/d1/kitchen"


class TestAggregateStatus:
    def test_online_and_offline_split(self):
        records = [
            {"topic": "espresense/rooms/kitchen/status", "payload": "online", "ts": 1},
            {"topic": "espresense/rooms/hall/status", "payload": "offline", "ts": 1},
            {"topic": "espresense/rooms/attic/status", "payload": "online", "ts": 1},
        ]
        out = telemetry_core.aggregate_status(records)
        assert out == {"online": ["attic", "kitchen"], "offline": ["hall"]}

    def test_unknown_payloads_ignored(self):
        records = [
            {"topic": "espresense/rooms/kitchen/status", "payload": "maybe?", "ts": 1},
            {"topic": "espresense/rooms/hall/status", "payload": "", "ts": 1},
        ]
        assert telemetry_core.aggregate_status(records) == {"online": [], "offline": []}

    def test_payload_is_case_insensitive(self):
        records = [{"topic": "x/rooms/k/status", "payload": "ONLINE"}]
        assert telemetry_core.aggregate_status(records, prefix="x")["online"] == ["k"]

    def test_wrong_topics_ignored(self):
        records = [{"topic": "espresense/rooms/k/telemetry", "payload": "online"}]
        assert telemetry_core.aggregate_status(records)["online"] == []


class TestStatusSnapshot:
    def test_subscribes_to_status_topic(self):
        records = [{"topic": "espresense/rooms/k/status", "payload": "online"}]
        with patch.object(mqtt_core, "watch", return_value=records) as mock_watch:
            out = telemetry_core.status_snapshot("broker.local", duration=1.5)
        assert mock_watch.call_args[0][1] == "espresense/rooms/+/status"
        assert out["online"] == ["k"]
        assert out["duration"] == 1.5
        assert out["topic_filter"] == "espresense/rooms/+/status"


class TestOccupancy:
    ROWS = [
        {"id": "d1", "name": "Phone", "room": "Office", "floor": "Ground"},
        {"id": "d2", "name": "Watch", "room": "Office", "floor": "Ground"},
        {"id": "d3", "name": "Keys", "room": " Kitchen ", "floor": "Ground"},
        {"id": "d4", "name": "Tag", "room": None, "floor": "Ground"},
        {"id": "d5", "name": "Laptop", "room": "Attic", "floor": "Second"},
    ]

    def test_groups_by_room_sorted(self):
        out = telemetry_core.occupancy(self.ROWS)
        assert list(out["rooms"]) == ["Attic", "Kitchen", "Office"]
        assert out["rooms"]["Office"] == [
            {"id": "d1", "name": "Phone"},
            {"id": "d2", "name": "Watch"},
        ]
        # room names are whitespace-stripped
        assert out["rooms"]["Kitchen"] == [{"id": "d3", "name": "Keys"}]
        assert out["unplaced"] == [{"id": "d4", "name": "Tag"}]

    def test_floor_filter_is_case_insensitive(self):
        out = telemetry_core.occupancy(self.ROWS, floor="ground")
        assert set(out["rooms"]) == {"Office", "Kitchen"}
        assert out["unplaced"] == [{"id": "d4", "name": "Tag"}]

    def test_floor_filter_by_other_floor(self):
        out = telemetry_core.occupancy(self.ROWS, floor="Second")
        assert out["rooms"] == {"Attic": [{"id": "d5", "name": "Laptop"}]}
        assert out["unplaced"] == []

    def test_no_rows(self):
        assert telemetry_core.occupancy([]) == {"rooms": {}, "unplaced": []}


class FakeHistoryClient:
    """Mimics the companion's /api/history/<id> responses."""

    def __init__(self, rows):
        self.rows = rows
        self.paths: list[str] = []

    def get(self, path, params=None):
        self.paths.append(path)
        return {"history": self.rows}


class TestWhereis:
    ROW = {
        "x": 1.5,
        "y": 2.0,
        "z": 0.9,
        "roomName": "Office",
        "floorName": "Ground",
        "unixTs": 1760000000,
    }

    def test_returns_last_row_reduced(self):
        client = FakeHistoryClient([dict(self.ROW, roomName="Kitchen", unixTs=1), self.ROW])
        out = telemetry_core.whereis(client, "d1")
        assert out == {
            "device_id": "d1",
            "found": True,
            "room": "Office",
            "floor": "Ground",
            "x": 1.5,
            "y": 2.0,
            "z": 0.9,
            "when": 1760000000,
        }
        assert client.paths == ["/api/history/d1"]

    def test_alternate_row_spellings(self):
        row = {"x": 0.0, "y": 0.0, "z": 0.0, "room": "Hall", "floor": "G", "ts": 42}
        out = telemetry_core.whereis(FakeHistoryClient([row]), "d1")
        assert out["room"] == "Hall"
        assert out["when"] == 42

    def test_never_seen_reports_found_false(self):
        out = telemetry_core.whereis(FakeHistoryClient([]), "d1")
        assert out == {"device_id": "d1", "found": False}

    def test_empty_device_id_raises(self):
        with pytest.raises(telemetry_core.TelemetryError, match="non-empty"):
            telemetry_core.whereis(FakeHistoryClient([]), "  ")

    def test_device_id_is_stripped(self):
        client = FakeHistoryClient([])
        out = telemetry_core.whereis(client, " d1 ")
        assert out["device_id"] == "d1"
        assert client.paths == ["/api/history/d1"]


class TestHistoryTrail:
    """Pure movement-summary aggregation behind `history trail`."""

    def test_empty_rows(self):
        assert history_core.trail([]) == {
            "points": 0,
            "first_seen": None,
            "last_seen": None,
            "rooms_visited": [],
            "segments": [],
        }

    def test_single_room_is_one_segment(self):
        rows = [
            {"roomName": "Office", "unixTs": 1},
            {"roomName": "Office", "unixTs": 2},
            {"roomName": "Office", "unixTs": 3},
        ]
        out = history_core.trail(rows)
        assert out["points"] == 3
        assert out["first_seen"] == 1
        assert out["last_seen"] == 3
        assert out["rooms_visited"] == ["Office"]
        assert out["segments"] == [{"room": "Office", "points": 3, "first_seen": 1, "last_seen": 3}]

    def test_room_change_starts_new_segment(self):
        rows = [
            {"roomName": "Kitchen", "unixTs": 1},
            {"roomName": "Kitchen", "unixTs": 2},
            {"roomName": "Office", "unixTs": 5},
        ]
        out = history_core.trail(rows)
        assert out["segments"] == [
            {"room": "Kitchen", "points": 2, "first_seen": 1, "last_seen": 2},
            {"room": "Office", "points": 1, "first_seen": 5, "last_seen": 5},
        ]
        assert out["rooms_visited"] == ["Kitchen", "Office"]

    def test_revisit_gets_its_own_segment_but_room_listed_once(self):
        rows = [
            {"roomName": "Kitchen", "unixTs": 1},
            {"roomName": "Office", "unixTs": 2},
            {"roomName": "Kitchen", "unixTs": 3},
        ]
        out = history_core.trail(rows)
        assert [s["room"] for s in out["segments"]] == ["Kitchen", "Office", "Kitchen"]
        assert out["rooms_visited"] == ["Kitchen", "Office"]

    def test_alternate_row_spellings(self):
        rows = [{"room": "Hall", "ts": 10}, {"room": "Hall", "timestamp": 11}]
        out = history_core.trail(rows)
        assert out["segments"] == [{"room": "Hall", "points": 2, "first_seen": 10, "last_seen": 11}]

    def test_rows_without_room_are_kept_as_none_segments(self):
        rows = [
            {"roomName": "Office", "unixTs": 1},
            {"x": 1.0, "y": 2.0, "unixTs": 2},
            {"roomName": "Office", "unixTs": 3},
        ]
        out = history_core.trail(rows)
        assert [s["room"] for s in out["segments"]] == ["Office", None, "Office"]
        assert out["points"] == 3
        # an unknown room is not a visit
        assert out["rooms_visited"] == ["Office"]

    def test_first_row_without_room_still_opens_segment(self):
        rows = [{"x": 1.0, "y": 2.0, "ts": 0}, {"roomName": "Office", "ts": 1}]
        out = history_core.trail(rows)
        assert [s["room"] for s in out["segments"]] == [None, "Office"]
        assert out["first_seen"] == 0

    def test_non_dict_rows_are_ignored(self):
        out = history_core.trail([None, "garbage", {"roomName": "Office", "unixTs": 7}])
        assert out["points"] == 1
        assert out["segments"] == [{"room": "Office", "points": 1, "first_seen": 7, "last_seen": 7}]

    def test_row_order_is_preserved_not_sorted(self):
        rows = [
            {"roomName": "Office", "unixTs": 9},
            {"roomName": "Kitchen", "unixTs": 2},
        ]
        out = history_core.trail(rows)
        assert out["first_seen"] == 9
        assert out["last_seen"] == 2
        assert [s["room"] for s in out["segments"]] == ["Office", "Kitchen"]

    def test_composes_with_get_history_wrapper(self):
        client = FakeHistoryClient(
            [{"roomName": "Office", "unixTs": 1}, {"roomName": "Hall", "unixTs": 2}]
        )
        rows = history_core.get_history(client, "d1")
        assert history_core.trail(rows)["rooms_visited"] == ["Office", "Hall"]


# ── node telemetry snapshots (v0.7.0) ────────────────────────────────────────


def _telem_rec(topic, payload, ts=1.0):
    return {"topic": topic, "payload": payload, "ts": ts}


class TestParseTelemetryPayload:
    def test_canonical_json_payload(self):
        out = telemetry_core.parse_telemetry_payload(
            '{"uptime": 3600, "freeMem": 143000, "rssi": -62, "ip": "10.0.0.5", "ver": "1.0"}'
        )
        assert out == {
            "uptime": 3600,
            "free_mem": 143000,
            "rssi": -62,
            "ip": "10.0.0.5",
            "version": "1.0",
        }

    def test_unknown_keys_pass_through(self):
        out = telemetry_core.parse_telemetry_payload('{"uptime": 5, "custom": "x"}')
        assert out == {"uptime": 5, "custom": "x"}

    def test_numeric_strings_are_coerced(self):
        out = telemetry_core.parse_telemetry_payload('{"uptime": "120", "rssi": "-55"}')
        assert out["uptime"] == 120
        assert out["rssi"] == -55

    def test_non_json_rejected(self):
        assert telemetry_core.parse_telemetry_payload("online") is None
        assert telemetry_core.parse_telemetry_payload("") is None
        assert telemetry_core.parse_telemetry_payload(None) is None

    def test_non_object_json_rejected(self):
        assert telemetry_core.parse_telemetry_payload("[1,2,3]") is None
        assert telemetry_core.parse_telemetry_payload('"hello"') is None

    def test_non_numeric_string_in_numeric_field_is_rejected(self):
        assert telemetry_core.parse_telemetry_payload('{"uptime": "soon"}') is None


class TestAggregateNodeTelemetry:
    def test_per_node_worst_case_and_latest(self):
        records = [
            _telem_rec("espresense/rooms/kitchen/telemetry", '{"uptime": 100, "freeMem": 150}'),
            _telem_rec("espresense/rooms/kitchen/telemetry", '{"uptime": 260, "freeMem": 120}', 2),
            _telem_rec("espresense/rooms/hall/telemetry", '{"uptime": 10, "rssi": -50}', 3),
        ]
        out = telemetry_core.aggregate_node_telemetry(records)
        assert out["messages"] == 3
        assert out["nodes_reporting"] == ["hall", "kitchen"]
        k = out["nodes"]["kitchen"]
        assert k["samples"] == 2
        assert k["uptime"] == 260
        assert k["free_mem"] == 120
        assert k["latest"] == {"uptime": 260, "free_mem": 120}  # ts=2 record is latest
        assert k["last_ts"] == 2
        assert out["nodes"]["hall"]["rssi"] == -50

    def test_lowest_free_mem_is_flagged(self):
        records = [
            _telem_rec("espresense/rooms/kitchen/telemetry", '{"freeMem": 40000}'),
            _telem_rec("espresense/rooms/hall/telemetry", '{"freeMem": 90000}'),
        ]
        assert telemetry_core.aggregate_node_telemetry(records)["lowest_free_mem"] == {
            "node": "kitchen",
            "free_mem": 40000,
        }

    def test_no_free_mem_anywhere_gives_none(self):
        records = [_telem_rec("espresense/rooms/kitchen/telemetry", '{"uptime": 1}')]
        assert telemetry_core.aggregate_node_telemetry(records)["lowest_free_mem"] is None

    def test_node_filter(self):
        records = [
            _telem_rec("espresense/rooms/kitchen/telemetry", '{"uptime": 1}'),
            _telem_rec("espresense/rooms/hall/telemetry", '{"uptime": 2}'),
        ]
        out = telemetry_core.aggregate_node_telemetry(records, node_id="hall")
        assert out["nodes_reporting"] == ["hall"]
        assert out["messages"] == 1

    def test_prefix_is_stripped(self):
        records = [_telem_rec("home/rooms/k/telemetry", '{"uptime": 7}')]
        assert telemetry_core.aggregate_node_telemetry(records, prefix="home")[
            "nodes_reporting"
        ] == ["k"]

    def test_wrong_topics_and_payloads_ignored(self):
        records = [
            _telem_rec("espresense/rooms/k/status", '{"uptime": 1}'),  # not telemetry
            _telem_rec("espresense/rooms/k/telemetry", "online"),  # not JSON
            _telem_rec("espresense/other/k/telemetry", '{"uptime": 1}'),  # wrong shape
            _telem_rec("espresense/rooms/k/telemetry", '{"uptime": "soon"}'),  # bad number
        ]
        out = telemetry_core.aggregate_node_telemetry(records)
        assert out["messages"] == 0
        assert out["nodes"] == {}

    def test_bool_is_not_a_number(self):
        records = [_telem_rec("espresense/rooms/k/telemetry", '{"uptime": true}')]
        out = telemetry_core.aggregate_node_telemetry(records)
        assert out["nodes"]["k"]["samples"] == 1
        assert "uptime" not in out["nodes"]["k"]


class TestTelemetryRows:
    def test_rows_are_sorted_and_flattened(self):
        snap = {
            "nodes": {
                "hall": {"samples": 1, "latest": {"uptime": 5, "ip": "10.0.0.6"}, "uptime": 5},
                "kitchen": {
                    "samples": 2,
                    "latest": {"free_mem": 100, "version": "1.0"},
                    "uptime": 200,
                    "free_mem": 90,
                    "rssi": -70,
                    "last_ts": 9.0,
                },
            }
        }
        rows = telemetry_core.telemetry_rows(snap)
        assert [r["node"] for r in rows] == ["hall", "kitchen"]
        assert rows[1] == {
            "node": "kitchen",
            "samples": 2,
            "uptime": 200,
            "free_mem": 90,
            "rssi": -70,
            "ip": None,
            "model": None,
            "version": "1.0",
            "last_ts": 9.0,
        }
        assert rows[0]["free_mem"] is None

    def test_empty_snapshot(self):
        assert telemetry_core.telemetry_rows({"nodes": {}}) == []


class TestTelemetrySnapshot:
    def test_subscribes_and_aggregates(self):
        records = [_telem_rec("espresense/rooms/kitchen/telemetry", '{"uptime": 60}')]
        with patch.object(mqtt_core, "watch", return_value=records) as mock_watch:
            out = telemetry_core.telemetry_snapshot("broker.local", duration=1.5)
        mock_watch.assert_called_once_with(
            "broker.local",
            "espresense/rooms/+/telemetry",
            port=1883,
            username=None,
            password=None,
            duration=1.5,
        )
        assert out["nodes"]["kitchen"]["uptime"] == 60
        assert out["topic_filter"] == "espresense/rooms/+/telemetry"
        assert out["duration"] == 1.5

    def test_node_filter_is_forwarded(self):
        records = [
            _telem_rec("home/rooms/kitchen/telemetry", '{"uptime": 60}'),
            _telem_rec("home/rooms/hall/telemetry", '{"uptime": 90}'),
        ]
        with patch.object(mqtt_core, "watch", return_value=records) as mock_watch:
            out = telemetry_core.telemetry_snapshot(
                "broker.local", node_id="kitchen", prefix="home"
            )
        assert mock_watch.call_args[0][1] == "home/rooms/+/telemetry"
        assert out["nodes_reporting"] == ["kitchen"]


# ── device sightings (v0.13.0) ────────────────────────────────────────────────


def _sight_rec(topic, payload, ts=1.0):
    return {"topic": topic, "payload": payload, "ts": ts}


class TestParseSightingPayload:
    def test_full_sighting_is_canonicalised(self):
        out = telemetry_core.parse_sighting_payload(
            '{"id": "d1", "name": "Dev", "rssi": -61, "distance": 2.4, "expRssi": -75}'
        )
        assert out == {"id": "d1", "name": "Dev", "rssi": -61, "distance": 2.4, "exp_rssi": -75}

    def test_adj_rssi_alias_is_normalised(self):
        out = telemetry_core.parse_sighting_payload('{"adjRssi": -63, "rssi": -60}')
        assert out["adj_rssi"] == -63
        assert "adjRssi" not in out

    def test_numeric_strings_are_coerced(self):
        out = telemetry_core.parse_sighting_payload('{"rssi": "-62.5", "distance": "3"}')
        assert out["rssi"] == -62.5
        assert out["distance"] == 3

    def test_unknown_keys_pass_through(self):
        out = telemetry_core.parse_sighting_payload('{"rssi": -60, "futureField": {"a": 1}}')
        assert out["futureField"] == {"a": 1}

    def test_missing_rssi_is_accepted(self):
        out = telemetry_core.parse_sighting_payload('{"name": "Dev"}')
        assert out == {"name": "Dev"}

    def test_non_numeric_rssi_string_is_rejected(self):
        assert telemetry_core.parse_sighting_payload('{"rssi": "strong"}') is None

    def test_bare_number_distance_payload_is_rejected(self):
        assert telemetry_core.parse_sighting_payload("3.4") is None

    def test_broken_json_is_rejected(self):
        assert telemetry_core.parse_sighting_payload('{"rssi": -6') is None

    def test_empty_payload_is_rejected(self):
        assert telemetry_core.parse_sighting_payload("") is None
        assert telemetry_core.parse_sighting_payload("  ") is None

    def test_null_payload_is_rejected(self):
        assert telemetry_core.parse_sighting_payload(None) is None


class TestSightingTopicParsing:
    def test_bare_device_topic_matches(self):
        assert telemetry_core._parse_sighting_topic(
            "espresense/rooms/kitchen/devices/d1", "espresense"
        ) == ("kitchen", "d1")

    def test_distance_subtopic_is_rejected(self):
        assert (
            telemetry_core._parse_sighting_topic(
                "espresense/rooms/kitchen/devices/d1/distance", "espresense"
            )
            is None
        )

    def test_distance_raw_subtopic_is_rejected(self):
        assert (
            telemetry_core._parse_sighting_topic(
                "espresense/rooms/kitchen/devices/d1/distance_raw", "espresense"
            )
            is None
        )

    def test_neighbour_families_never_become_sightings(self):
        for topic in (
            "espresense/rooms/kitchen/telemetry",
            "espresense/rooms/kitchen/status",
            "espresense/settings/gps/set",
            "espresense/settings/d1/config",
            "other/rooms/kitchen/devices/d1",
            "espresense/rooms/kitchen/devices",
            "espresense/rooms//devices/d1",
            "espresense/rooms/kitchen/devices/",
        ):
            assert telemetry_core._parse_sighting_topic(topic, "espresense") is None

    def test_custom_prefix(self):
        assert telemetry_core._parse_sighting_topic("home/rooms/hall/devices/d1", "home") == (
            "hall",
            "d1",
        )


class TestAggregateSightings:
    def test_empty_records(self):
        out = telemetry_core.aggregate_sightings([])
        assert out["devices"] == {}
        assert out["messages"] == 0
        assert out["strongest"] == {}
        assert out["closest"] == {}

    def test_samples_min_max_latest_and_ts(self):
        records = [
            _sight_rec(
                "espresense/rooms/kitchen/devices/d1", '{"rssi": -61, "distance": 2.4}', 10.0
            ),
            _sight_rec(
                "espresense/rooms/kitchen/devices/d1", '{"rssi": -58, "distance": 2.1}', 11.0
            ),
        ]
        out = telemetry_core.aggregate_sightings(records)
        entry = out["devices"]["d1"]["kitchen"]
        assert entry["samples"] == 2
        assert entry["min_rssi"] == -61
        assert entry["max_rssi"] == -58
        assert entry["min_distance"] == 2.1
        assert entry["max_distance"] == 2.4
        assert entry["last_ts"] == 11.0
        assert entry["latest"] == {"rssi": -58, "distance": 2.1}

    def test_distance_records_in_the_same_collection_are_ignored(self):
        records = [
            _sight_rec("espresense/rooms/kitchen/devices/d1", '{"rssi": -61, "distance": 2.4}'),
            _sight_rec("espresense/rooms/kitchen/devices/d1/distance", "4.5"),
            _sight_rec("espresense/rooms/kitchen/devices/d1/distance_raw", "4.5"),
            _sight_rec("espresense/rooms/kitchen/telemetry", '{"uptime": 9}'),
        ]
        out = telemetry_core.aggregate_sightings(records)
        assert out["messages"] == 1
        assert list(out["devices"]) == ["d1"]

    def test_device_and_room_filters(self):
        records = [
            _sight_rec("espresense/rooms/kitchen/devices/d1", '{"rssi": -61, "distance": 2.4}'),
            _sight_rec("espresense/rooms/hall/devices/d1", '{"rssi": -70, "distance": 4.0}'),
            _sight_rec("espresense/rooms/hall/devices/d2", '{"rssi": -60, "distance": 1.0}'),
        ]
        out = telemetry_core.aggregate_sightings(records, device_id="d1", room="hall")
        assert list(out["devices"]) == ["d1"]
        assert list(out["devices"]["d1"]) == ["hall"]

    def test_strongest_and_closest_are_computed_per_device(self):
        records = [
            _sight_rec("espresense/rooms/kitchen/devices/d1", '{"rssi": -61, "distance": 4.9}'),
            _sight_rec("espresense/rooms/hall/devices/d1", '{"rssi": -85, "distance": 1.2}'),
        ]
        out = telemetry_core.aggregate_sightings(records)
        assert out["strongest"]["d1"] == "kitchen"
        assert out["closest"]["d1"] == "hall"

    def test_device_without_rssi_still_gets_closest(self):
        records = [
            _sight_rec("espresense/rooms/kitchen/devices/d1", '{"distance": 2.0}'),
            _sight_rec("espresense/rooms/hall/devices/d1", '{"distance": 5.0}'),
        ]
        out = telemetry_core.aggregate_sightings(records)
        assert out["strongest"]["d1"] is None
        assert out["closest"]["d1"] == "kitchen"

    def test_rssi_only_device_gets_strongest_but_no_closest(self):
        records = [
            _sight_rec("espresense/rooms/kitchen/devices/d1", '{"rssi": -60}'),
            _sight_rec("espresense/rooms/hall/devices/d1", '{"rssi": -55}'),
        ]
        out = telemetry_core.aggregate_sightings(records)
        assert out["strongest"]["d1"] == "hall"
        assert out["closest"]["d1"] is None


class TestSightingsRows:
    def test_rows_are_ordered_closest_first_and_flagged_once(self):
        records = [
            _sight_rec("espresense/rooms/kitchen/devices/d1", '{"rssi": -61, "distance": 4.9}'),
            _sight_rec("espresense/rooms/hall/devices/d1", '{"rssi": -85, "distance": 1.2}'),
        ]
        rows = telemetry_core.sightings_rows(telemetry_core.aggregate_sightings(records))
        assert [r["room"] for r in rows] == ["hall", "kitchen"]
        hall, kitchen = rows
        assert hall["closest"] is True and hall["strongest"] is False
        assert kitchen["strongest"] is True and kitchen["closest"] is False
        assert hall["samples"] == 1

    def test_multiple_devices_are_separate_groups(self):
        records = [
            _sight_rec("espresense/rooms/kitchen/devices/d1", '{"rssi": -61, "distance": 4.9}'),
            _sight_rec("espresense/rooms/hall/devices/d2", '{"rssi": -55, "distance": 1.0}'),
        ]
        rows = telemetry_core.sightings_rows(telemetry_core.aggregate_sightings(records))
        assert [(r["device"], r["room"]) for r in rows] == [("d1", "kitchen"), ("d2", "hall")]

    def test_room_without_distance_sorts_last(self):
        records = [
            _sight_rec("espresense/rooms/kitchen/devices/d1", '{"rssi": -61}'),
            _sight_rec("espresense/rooms/hall/devices/d1", '{"rssi": -70, "distance": 3.0}'),
        ]
        rows = telemetry_core.sightings_rows(telemetry_core.aggregate_sightings(records))
        assert [r["room"] for r in rows] == ["hall", "kitchen"]

    def test_empty_snapshot_gives_no_rows(self):
        assert telemetry_core.sightings_rows({"devices": {}}) == []


class TestSightingsSnapshot:
    def test_subscribes_to_the_devices_topic_filter(self):
        with patch.object(mqtt_core, "watch", return_value=[]) as mock_watch:
            out = telemetry_core.sightings_snapshot("broker.local", duration=2.0)
        mock_watch.assert_called_once_with(
            "broker.local",
            "espresense/devices/+/+",
            port=1883,
            username=None,
            password=None,
            duration=2.0,
        )
        assert out["topic_filter"] == "espresense/devices/+/+"
        assert out["duration"] == 2.0
        assert out["prefix"] == "espresense"

    def test_filters_are_forwarded(self):
        with patch.object(mqtt_core, "watch", return_value=[]) as mock_watch:
            telemetry_core.sightings_snapshot(
                "broker.local", device_id="d1", room="kitchen", prefix="home"
            )
        assert mock_watch.call_args[0][1] == "home/devices/d1/kitchen"


class TestHistoryHeatmap:
    """Pure fleet-level room-usage aggregation behind `history heatmap`."""

    def test_empty_input(self):
        out = history_core.heatmap({})
        assert out == {
            "device_count": 0,
            "points": 0,
            "visits": 0,
            "seconds": 0,
            "rooms": [],
        }

    def test_no_rows_for_a_device_still_counts_the_device(self):
        out = history_core.heatmap({"d1": []})
        assert out["device_count"] == 1
        assert out["rooms"] == []

    def test_single_device_single_room(self):
        rows = [
            {"roomName": "Office", "unixTs": 1},
            {"roomName": "Office", "unixTs": 3},
            {"roomName": "Office", "unixTs": 6},
        ]
        out = history_core.heatmap({"d1": rows})
        assert out["device_count"] == 1
        assert out["points"] == 3
        assert out["visits"] == 1
        assert out["seconds"] == 5.0
        assert out["rooms"] == [
            {
                "room": "Office",
                "points": 3,
                "visits": 1,
                "seconds": 5.0,
                "devices": ["d1"],
                "first_seen": 1,
                "last_seen": 6,
            }
        ]

    def test_reentries_count_as_separate_visits(self):
        rows = [
            {"roomName": "Kitchen", "unixTs": 1},
            {"roomName": "Office", "unixTs": 3},
            {"roomName": "Kitchen", "unixTs": 5},
            {"roomName": "Kitchen", "unixTs": 8},
        ]
        out = history_core.heatmap({"d1": rows})
        kitchen = out["rooms"][0]
        assert kitchen["room"] == "Kitchen"
        assert kitchen["points"] == 3
        assert kitchen["visits"] == 2
        assert kitchen["seconds"] == (0 + 3)  # spans 1-1 and 5-8
        assert kitchen["devices"] == ["d1"]

    def test_multiple_devices_are_merged_per_room(self):
        d1 = [{"roomName": "Office", "unixTs": 1}, {"roomName": "Office", "unixTs": 4}]
        d2 = [
            {"room": "Office", "ts": 10},  # alternate spellings accepted
            {"room": "Hall", "ts": 20},
        ]
        out = history_core.heatmap({"d1": d1, "d2": d2})
        office = next(r for r in out["rooms"] if r["room"] == "Office")
        assert office["points"] == 3
        assert office["visits"] == 2
        assert office["seconds"] == 3.0  # (4-1) + single-point visit (10-10)
        assert office["devices"] == ["d1", "d2"]
        assert office["first_seen"] == 1
        assert office["last_seen"] == 10
        hall = next(r for r in out["rooms"] if r["room"] == "Hall")
        assert hall["points"] == 1
        assert hall["devices"] == ["d2"]
        assert out["visits"] == 3
        assert out["device_count"] == 2

    def test_rooms_sorted_most_used_first(self):
        d1 = [
            {"roomName": "Hall", "unixTs": 1},
            {"roomName": "Office", "unixTs": 2},
            {"roomName": "Office", "unixTs": 3},
            {"roomName": "Office", "unixTs": 4},
        ]
        out = history_core.heatmap({"d1": d1})
        assert [r["room"] for r in out["rooms"]] == ["Office", "Hall"]

    def test_unattributed_bucket_sorts_last_and_has_no_visits(self):
        d1 = [
            {"unixTs": 1},
            {"roomName": "Office", "unixTs": 2},
        ]
        out = history_core.heatmap({"d1": d1})
        assert [r["room"] for r in out["rooms"]] == ["Office", None]
        unattr = out["rooms"][-1]
        assert unattr["points"] == 1
        assert unattr["visits"] == 0
        assert unattr["devices"] == []
        assert out["points"] == 2  # unattributed points stay in the total

    def test_non_numeric_timestamps_contribute_no_seconds(self):
        d1 = [
            {"roomName": "Office", "unixTs": "not-a-number"},
            {"roomName": "Office", "unixTs": "also-not"},
        ]
        out = history_core.heatmap({"d1": d1})
        assert out["rooms"][0]["seconds"] == 0.0
        assert out["seconds"] == 0.0

    def test_rows_may_be_any_iterable_of_dicts(self):
        # trail() ignores non-dict rows; heatmap inherits that resilience.
        out = history_core.heatmap({"d1": [{"roomName": "Office", "unixTs": 1}, "junk"]})
        assert out["points"] == 1


# ── config diff (v0.9.0) ─────────────────────────────────────────────────────


class TestConfigDiff:
    """`config_yaml.diff_configs` — the pure semantic diff behind `config diff`."""

    def test_empty_docs_are_identical(self):
        assert config_yaml_core.diff_configs({}, {}) == {"identical": True, "differences": []}

    def test_same_doc_is_identical(self):
        doc = {"timeout": 30, "floors": [{"id": "ground"}]}
        assert config_yaml_core.diff_configs(doc, dict(doc))["identical"] is True

    def test_scalar_change_at_root(self):
        out = config_yaml_core.diff_configs({"timeout": 30}, {"timeout": 45})
        assert out["identical"] is False
        assert out["differences"] == [{"path": "timeout", "kind": "changed", "old": 30, "new": 45}]

    def test_nested_dict_paths_are_dotted(self):
        out = config_yaml_core.diff_configs(
            {"mqtt": {"url": "a", "port": 1883}}, {"mqtt": {"url": "b", "port": 1883}}
        )
        assert out["differences"] == [
            {"path": "mqtt.url", "kind": "changed", "old": "a", "new": "b"}
        ]

    def test_keys_added_on_b_and_removed_from_a(self):
        out = config_yaml_core.diff_configs({"gone": 1, "kept": 2}, {"kept": 2, "fresh": 3})
        kinds = {(d["path"], d["kind"]) for d in out["differences"]}
        assert ("gone", "removed") in kinds
        assert ("fresh", "added") in kinds
        assert ("kept", "changed") not in kinds

    def test_list_element_change_uses_index_path(self):
        a = {"rooms": [{"name": "Kitchen", "timeout": 10}, {"name": "Hall", "timeout": 10}]}
        b = {"rooms": [{"name": "Kitchen", "timeout": 10}, {"name": "Hall", "timeout": 20}]}
        out = config_yaml_core.diff_configs(a, b)
        assert out["differences"] == [
            {"path": "rooms[1].timeout", "kind": "changed", "old": 10, "new": 20}
        ]

    def test_list_length_change_reports_added_and_removed(self):
        out = config_yaml_core.diff_configs({"rooms": ["a", "b"]}, {"rooms": ["a", "b", "c"]})
        assert [(d["path"], d["kind"]) for d in out["differences"]] == [("rooms[2]", "added")]
        out = config_yaml_core.diff_configs({"rooms": ["a", "b", "c"]}, {"rooms": ["a"]})
        assert [(d["path"], d["kind"]) for d in out["differences"]] == [
            ("rooms[1]", "removed"),
            ("rooms[2]", "removed"),
        ]

    def test_container_type_change_is_a_single_changed_record(self):
        out = config_yaml_core.diff_configs({"x": {"a": 1}}, {"x": [1]})
        assert out["differences"] == [{"path": "x", "kind": "changed", "old": {"a": 1}, "new": [1]}]

    def test_secret_leaves_are_redacted_by_default(self):
        out = config_yaml_core.diff_configs(
            {"mqtt": {"password": "hunter2"}}, {"mqtt": {"password": "newpass"}}
        )
        assert out["differences"] == [
            {"path": "mqtt.password", "kind": "changed", "old": "***", "new": "***"}
        ]

    def test_non_secret_values_are_not_masked(self):
        out = config_yaml_core.diff_configs(
            {"mqtt": {"password": "x", "url": "a"}}, {"mqtt": {"password": "y", "url": "b"}}
        )
        by_path = {d["path"]: d for d in out["differences"]}
        assert by_path["mqtt.url"]["old"] == "a"
        assert by_path["mqtt.password"]["old"] == "***"

    def test_redact_secrets_false_reveals_values(self):
        out = config_yaml_core.diff_configs(
            {"mqtt": {"password": "hunter2"}},
            {"mqtt": {"password": "newpass"}},
            redact_secrets=False,
        )
        assert out["differences"] == [
            {"path": "mqtt.password", "kind": "changed", "old": "hunter2", "new": "newpass"}
        ]

    def test_secret_redaction_survives_list_index_paths(self):
        out = config_yaml_core.diff_configs(
            {"trackers": [{"token": "a"}]}, {"trackers": [{"token": "b"}]}
        )
        assert out["differences"][0]["path"] == "trackers[0].token"
        assert out["differences"][0]["old"] == "***"

    def test_added_secret_only_side_is_masked(self):
        out = config_yaml_core.diff_configs({}, {"api_token": "s3cr3t"})
        # both sides are masked, even the absent one — simpler and leak-proof
        assert out["differences"] == [
            {"path": "api_token", "kind": "added", "old": "***", "new": "***"}
        ]

    def test_works_on_ruamel_parsed_documents(self):
        # The CLI feeds it the output of yaml_io.load / the companion API;
        # ruamel's CommentedMap/CommentedSeq subclass dict/list, so equality
        # and isinstance checks must hold.
        a = yaml_io.load("timeout: 30\nfloors:\n  - id: ground\n")
        b = yaml_io.load("timeout: 45\nfloors:\n  - id: ground\n")
        out = config_yaml_core.diff_configs(a, b)
        assert out["differences"] == [{"path": "timeout", "kind": "changed", "old": 30, "new": 45}]


# ── calibration.compute_rssi_at_1m (v0.10.0) ─────────────────────────────────


class TestComputeRssiAt1m:
    def test_free_space_measurement_at_one_metre_is_identity(self):
        # at d=1, log10(1)=0 — the measurement IS the rssi@1m
        assert calibration_core.compute_rssi_at_1m(-59.0, 1.0) == -59.0

    def test_formula_inverts_log_distance_model(self):
        # -76.5 measured at 1.4 m with n=2: R1 = -76.5 + 20*log10(1.4) = -72.98
        exact = calibration_core.compute_rssi_at_1m(-76.5, 1.4)
        assert abs(exact - (-76.5 + 20 * math.log10(1.4))) < 1e-9

    def test_absorption_exponent_scales_the_correction(self):
        near = calibration_core.compute_rssi_at_1m(-70, 1.5, absorption=2.0)
        far = calibration_core.compute_rssi_at_1m(-70, 1.5, absorption=3.0)
        # stronger absorption => a reading at >1m implies a HIGHER rssi@1m
        assert far > near

    def test_reading_within_one_metre_implies_below_the_measurement(self):
        # log10(0.5) < 0, so the correction subtracts
        assert calibration_core.compute_rssi_at_1m(-60, 0.5) < -60

    def test_zero_distance_raises_value_error(self):
        with pytest.raises(ValueError, match="distance"):
            calibration_core.compute_rssi_at_1m(-60, 0)

    def test_zero_absorption_raises_value_error(self):
        with pytest.raises(ValueError, match="absorption"):
            calibration_core.compute_rssi_at_1m(-60, 1.0, absorption=0)

    def test_accepts_and_returns_floats_from_strings(self):
        # the CLI passes click-validated floats; accept the str() spelling too
        assert calibration_core.compute_rssi_at_1m("-59", "1.0") == -59.0


# ── node_direct.calibrate (v0.10.0) ──────────────────────────────────────────


class TestNodeCalibrate:
    def test_sends_name_and_distance_params(self):
        c = NodeClient("host")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json = MagicMock(return_value={"rssi@1m": -58})
        with patch.object(c.session, "request", return_value=mock_resp) as mock_req:
            result = c.calibrate("apple:1005:9-12", 1.4)
        assert result == {"rssi@1m": -58}
        assert mock_req.call_args[1]["params"] == {
            "name": "apple:1005:9-12",
            "distance": 1.4,
        }
        assert mock_req.call_args[0][0] == "GET"
        assert mock_req.call_args[0][1].endswith("/calibrate")

    def test_http_error_raises_node_error(self):
        c = NodeClient("host")
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_resp.text = "boom"
        with patch.object(c.session, "request", return_value=mock_resp):
            with pytest.raises(NodeError, match="500"):
                c.calibrate("phone", 1.0)

    def test_bad_json_falls_back_to_raw_text(self):
        c = NodeClient("host")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json = MagicMock(side_effect=ValueError("bad json"))
        mock_resp.text = "ok"
        with patch.object(c.session, "request", return_value=mock_resp):
            assert c.calibrate("phone", 1.0) == {"raw": "ok"}

    def test_zero_distance_raises_value_error(self):
        c = NodeClient("host")
        with pytest.raises(ValueError, match="distance"):
            c.calibrate("phone", 0)

    def test_empty_name_raises_value_error(self):
        c = NodeClient("host")
        with pytest.raises(ValueError, match="name"):
            c.calibrate("", 1.0)


class TestNodeOtaUpdate:
    """POST /update — the firmware HTTPUpdateServer OTA upload (v0.20.0)."""

    def _make_fw(self, tmp_path, payload=b"ESPRESENSE-FW", name="firmware.bin"):
        path = tmp_path / name
        path.write_bytes(payload)
        return str(path)

    def test_uploads_multipart_file_field_named_update(self, tmp_path):
        path = self._make_fw(tmp_path)
        c = NodeClient("host")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = "OK"
        with patch.object(c.session, "request", return_value=mock_resp) as mock_req:
            result = c.ota_update(path)
        assert mock_req.call_args[0][0] == "POST"
        assert mock_req.call_args[0][1].endswith("/update")
        files = mock_req.call_args[1]["files"]
        assert set(files) == {"update"}
        upload_name, body, mimetype = files["update"]
        assert upload_name == "firmware.bin"
        assert mimetype == "application/octet-stream"
        assert body == b"ESPRESENSE-FW"

    def test_success_result_reports_status_body_bytes_filename(self, tmp_path):
        path = self._make_fw(tmp_path, b"\x01\x02\x03", name="esp32.factory.bin")
        c = NodeClient("host")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = "OK"
        with patch.object(c.session, "request", return_value=mock_resp):
            result = c.ota_update(path)
        assert result["status"] == 200
        assert result["body"] == "OK"
        assert result["bytes"] == 3
        assert result["filename"] == "esp32.factory.bin"

    def test_timeout_is_forwarded_to_the_upload_request(self, tmp_path):
        path = self._make_fw(tmp_path)
        c = NodeClient("host")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = "OK"
        with patch.object(c.session, "request", return_value=mock_resp) as mock_req:
            c.ota_update(path, timeout=600)
        assert mock_req.call_args[1]["timeout"] == 600

    def test_timeout_defaults_to_none_client_budget_applies(self, tmp_path):
        path = self._make_fw(tmp_path)
        c = NodeClient("host")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = "OK"
        with patch.object(c.session, "request", return_value=mock_resp) as mock_req:
            c.ota_update(path)
        assert mock_req.call_args[1]["timeout"] is None

    def test_http_error_raises_node_error_with_status_and_body(self, tmp_path):
        path = self._make_fw(tmp_path)
        c = NodeClient("host")
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_resp.text = "Not Enough Space"
        with patch.object(c.session, "request", return_value=mock_resp):
            with pytest.raises(NodeError, match="500.*Not Enough Space"):
                c.ota_update(path)

    def test_transport_error_wraps_in_node_error(self, tmp_path):
        import requests as _requests

        path = self._make_fw(tmp_path)
        c = NodeClient("host")
        with patch.object(
            c.session,
            "request",
            side_effect=_requests.ConnectionError("host unreachable"),
        ):
            with pytest.raises(NodeError, match="host unreachable"):
                c.ota_update(path)

    def test_missing_file_raises_node_error_not_traceback(self, tmp_path):
        c = NodeClient("host")
        with pytest.raises(NodeError, match="firmware file not found"):
            c.ota_update(str(tmp_path / "nope.bin"))

    def test_empty_path_raises_value_error(self):
        c = NodeClient("host")
        with pytest.raises(ValueError, match="firmware_path"):
            c.ota_update("")

    def test_directory_is_not_a_firmware_file(self, tmp_path):
        c = NodeClient("host")
        with pytest.raises(NodeError, match="firmware file not found"):
            c.ota_update(str(tmp_path))


# ══════════════════════════════════════════════════ mqtt read side (v0.11.0)


class TestParseMqttPayload:
    """JSON where it parses, raw string otherwise; never raises."""

    def test_json_object_parsed(self):
        assert mqtt_core.parse_payload('{"lat": 51.5, "lng": -0.1}') == {
            "lat": 51.5,
            "lng": -0.1,
        }

    def test_int_payload_parsed(self):
        assert mqtt_core.parse_payload("300") == 300

    def test_bool_payload_parsed(self):
        assert mqtt_core.parse_payload("true") is True

    def test_list_payload_parsed(self):
        assert mqtt_core.parse_payload("[1, 2]") == [1, 2]

    def test_bare_text_stays_a_string(self):
        assert mqtt_core.parse_payload("online") == "online"

    def test_broken_json_stays_a_string(self):
        assert mqtt_core.parse_payload("{not json") == "{not json"

    def test_empty_payload_is_none(self):
        assert mqtt_core.parse_payload("") is None
        assert mqtt_core.parse_payload("null") is None

    def test_never_raises_on_any_string(self):
        # a firmware can send anything; "3.5" parses as float, whitespace-only
        # payloads collapse to None, and the rest survives as text.
        for odd in [" 3.5 ", "   ", "-0", "{}", "e5"]:
            try:
                mqtt_core.parse_payload(odd)
            except Exception as exc:  # pragma: no cover - asserted below
                pytest.fail(f"parse_payload raised on {odd!r}: {exc}")


class TestRetainedFilter:
    def test_keeps_only_retained(self):
        recs = [
            {"topic": "a", "retain": True},
            {"topic": "b", "retain": False},
            {"topic": "c", "retain": True},
        ]
        assert mqtt_core.retained(recs) == [
            {"topic": "a", "retain": True},
            {"topic": "c", "retain": True},
        ]

    def test_missing_retain_key_is_dropped(self):
        # old-shape records (v0.10 watches) carry no retain flag and must not
        # sneak in as stored state.
        assert mqtt_core.retained([{"topic": "a"}, {"topic": "b", "retain": True}]) == [
            {"topic": "b", "retain": True}
        ]

    def test_none_and_junk_are_safe(self):
        assert mqtt_core.retained(None) == []
        assert mqtt_core.retained([None, "x", 5]) == []


class TestLatestByTopic:
    def test_keeps_latest_per_topic(self):
        recs = [
            {"topic": "a", "payload": "1", "ts": 1.0},
            {"topic": "a", "payload": "2", "ts": 2.0},
            {"topic": "b", "payload": "9", "ts": 3.0},
        ]
        view = mqtt_core.latest_by_topic(recs)
        assert view["a"]["payload"] == "2"
        assert view["b"]["payload"] == "9"

    def test_retained_beats_a_newer_live_message(self):
        # the retained value is what the broker serves to the next subscriber;
        # recency alone would misreport it.
        recs = [
            {"topic": "a", "payload": "live", "ts": 9.0, "retain": False},
            {"topic": "a", "payload": "stored", "ts": 2.0, "retain": True},
        ]
        assert mqtt_core.latest_by_topic(recs)["a"]["payload"] == "stored"

    def test_junk_rows_ignored(self):
        assert mqtt_core.latest_by_topic([None, {}, {"topic": "t", "ts": 1}])["t"]["ts"] == 1

    def test_empty(self):
        assert mqtt_core.latest_by_topic([]) == {}
        assert mqtt_core.latest_by_topic(None) == {}


class TestMqttSettingsView:
    """Folds <prefix>/settings/+/set records into {key: parsed value}."""

    def test_grouped_by_key_with_payload_parsing(self):
        recs = [
            {"topic": "espresense/settings/expiration/set", "payload": "300"},
            {"topic": "espresense/settings/telemetry/set", "payload": "true"},
            {"topic": "espresense/settings/gps/set", "payload": '{"lat": 51.5, "lng": -0.1}'},
        ]
        assert mqtt_core.settings_view(recs) == {
            "expiration": 300,
            "telemetry": True,
            "gps": {"lat": 51.5, "lng": -0.1},
        }

    def test_custom_prefix_key_still_parsed(self):
        recs = [{"topic": "home/settings/duration/set", "payload": "90"}]
        assert mqtt_core.settings_view(recs) == {"duration": 90}

    def test_device_config_and_node_topics_are_ignored(self):
        recs = [
            {"topic": "espresense/settings/apple:1:2/config", "payload": '{"name": "x"}'},
            {"topic": "espresense/rooms/kitchen/absorption/set", "payload": "2"},
            {"topic": "espresense/rooms/kitchen/status", "payload": "online"},
        ]
        assert mqtt_core.settings_view(recs) == {}

    def test_malformed_topic_ignored(self):
        assert mqtt_core.settings_view([{"topic": "justaset", "payload": "1"}]) == {}

    def test_junk_and_empty(self):
        assert mqtt_core.settings_view(None) == {}
        assert mqtt_core.settings_view([None, "x"]) == {}

    def test_composes_with_retained(self):
        recs = [
            {"topic": "espresense/settings/expiration/set", "payload": "300", "retain": True},
            {"topic": "espresense/settings/expiration/set", "payload": "999", "retain": False},
        ]
        assert mqtt_core.settings_view(mqtt_core.retained(recs)) == {"expiration": 300}


class TestDeviceConfigsView:
    """Folds <prefix>/settings/+/config records into {device_id: payload}."""

    def test_grouped_by_device_with_payload_parsing(self):
        recs = [
            {
                "topic": "espresense/settings/apple:1005:9-12/config",
                "payload": '{"name": "Front Pocket", "rssi@1m": -63}',
            },
            {"topic": "espresense/settings/tags:leash/config", "payload": '{"alias": "leash"}'},
        ]
        assert mqtt_core.device_configs_view(recs) == {
            "apple:1005:9-12": {"name": "Front Pocket", "rssi@1m": -63},
            "tags:leash": {"alias": "leash"},
        }

    def test_custom_prefix_and_scalar_payload(self):
        # payload that is not JSON (a raw fingerprint string) survives as text
        recs = [{"topic": "home/settings/dev1/config", "payload": "{not json"}]
        assert mqtt_core.device_configs_view(recs) == {"dev1": "{not json"}

    def test_settings_and_node_topics_are_ignored(self):
        recs = [
            {"topic": "espresense/settings/expiration/set", "payload": "300"},
            {"topic": "espresense/rooms/kitchen/absorption/set", "payload": "2"},
            {"topic": "espresense/rooms/kitchen/status", "payload": "online"},
            {"topic": "espresense/settings/telemetry", "payload": "{}"},
        ]
        assert mqtt_core.device_configs_view(recs) == {}

    def test_malformed_topic_ignored(self):
        assert mqtt_core.device_configs_view([{"topic": "config", "payload": "1"}]) == {}
        assert mqtt_core.device_configs_view([{"topic": "settings//config", "payload": "1"}]) == {}

    def test_junk_and_empty(self):
        assert mqtt_core.device_configs_view(None) == {}
        assert mqtt_core.device_configs_view([]) == {}
        assert mqtt_core.device_configs_view([None, "x", 5]) == {}

    def test_composes_with_retained(self):
        recs = [
            {
                "topic": "espresense/settings/d1/config",
                "payload": '{"name": "old"}',
                "retain": False,
                "ts": 9.0,
            },
            {
                "topic": "espresense/settings/d1/config",
                "payload": '{"name": "new"}',
                "retain": True,
                "ts": 1.0,
            },
        ]
        # in-flight traffic must not win: read-back folds the retained-only set
        assert mqtt_core.device_configs_view(mqtt_core.retained(recs)) == {"d1": {"name": "new"}}

    def test_composes_with_latest_by_topic(self):
        recs = [
            {
                "topic": "espresense/settings/d1/config",
                "payload": '{"v": 1}',
                "retain": True,
                "ts": 1,
            },
            {
                "topic": "espresense/settings/d1/config",
                "payload": '{"v": 2}',
                "retain": True,
                "ts": 2,
            },
        ]
        view = mqtt_core.device_configs_view(mqtt_core.latest_by_topic(recs).values())
        assert view == {"d1": {"v": 2}}


def _deliver(fake, topic, payload, retain=True):
    msg = MagicMock()
    msg.topic = topic
    msg.payload = payload if isinstance(payload, (bytes, bytearray)) else payload.encode()
    msg.retain = retain
    fake.on_message(None, None, msg)


class TestWatchCarriesRetainFlag:
    """The v0.11.0 read side stands on watch() records carrying msg.retain."""

    def _watch(self, deliveries, topic_filter="espresense/settings/+/set", client_id=None):
        with patch("cli_anything.espresense.core.mqtt.mqtt") as mock_mqtt:
            fake = MagicMock()
            mock_mqtt.Client.return_value = fake
            received = []
            import threading
            import time as _time

            t = threading.Thread(
                target=lambda: received.append(
                    mqtt_core.watch("broker.local", topic_filter, duration=0.15)
                )
            )
            t.start()
            _time.sleep(0.05)
            fake.subscribe.assert_called_once_with(topic_filter, qos=0)
            for topic, payload, retain in deliveries:
                _deliver(fake, topic, payload, retain)
            t.join(5)
        return received[0] if received else []

    def test_retained_message_marked(self):
        out = self._watch([("espresense/settings/expiration/set", "300", True)])
        assert out == [
            {"topic": "espresense/settings/expiration/set", "payload": "300", "retain": True}
        ] or (len(out) == 1 and out[0]["retain"] is True)

    def test_live_message_not_retained(self):
        out = self._watch([("espresense/settings/expiration/set", "300", False)])
        assert len(out) == 1
        assert out[0]["retain"] is False

    def test_mixin_feeds_readback(self):
        out = self._watch(
            [
                ("espresense/settings/expiration/set", "300", True),
                ("espresense/settings/expiration/set", "999", False),
            ]
        )
        view = mqtt_core.settings_view(mqtt_core.retained(out))
        assert view == {"expiration": 300}


# ── broker inventory (v0.14.0) ────────────────────────────────────────────────


def _rec(topic, payload, *, ts=1.0, retain=True):
    return {"topic": topic, "payload": payload, "ts": ts, "retain": retain}


class TestClassifyTopic:
    def test_global_setting(self):
        assert mqtt_core.classify_topic("espresense/settings/expiration/set") == "global_setting"

    def test_device_config(self):
        assert (
            mqtt_core.classify_topic("espresense/settings/apple:1:9-12/config") == "device_config"
        )

    def test_node_setting(self):
        assert mqtt_core.classify_topic("espresense/rooms/kitchen/absorption/set") == "node_setting"

    def test_node_status_lwt(self):
        assert mqtt_core.classify_topic("espresense/rooms/kitchen/status") == "node_status"

    def test_node_telemetry(self):
        assert mqtt_core.classify_topic("espresense/rooms/kitchen/telemetry") == "node_telemetry"

    def test_device_sighting(self):
        assert mqtt_core.classify_topic("espresense/rooms/kitchen/devices/d1") == "device_sighting"

    def test_raw_device_distance(self):
        assert mqtt_core.classify_topic("espresense/devices/d1/kitchen") == "raw_device_distance"

    def test_companion_location(self):
        assert mqtt_core.classify_topic("espresense/companion/d1") == "companion_location"

    def test_prefix_length_is_irrelevant(self):
        assert mqtt_core.classify_topic("home/settings/gps/set") == "global_setting"
        assert mqtt_core.classify_topic("a/b/rooms/x/devices/d1") == "device_sighting"
        assert mqtt_core.classify_topic("a/b/c/companion/d1") == "companion_location"

    def test_set_wins_before_bare_suffixes(self):
        # a write topic is always classified as a write, never as the bare
        # reading topic its key was named after
        assert mqtt_core.classify_topic("espresense/settings/telemetry/set") == "global_setting"

    def test_unknown_suffixes_are_other(self):
        assert mqtt_core.classify_topic("espresense/rooms/x/nothing") == "other"
        assert mqtt_core.classify_topic("espresense/rooms/x/whatever/set") == "node_setting"
        assert mqtt_core.classify_topic("some/other/thing") == "other"

    def test_empty_and_none_are_other(self):
        assert mqtt_core.classify_topic("") == "other"
        assert mqtt_core.classify_topic(None) == "other"


class TestTopicsView:
    def test_folds_retained_records_into_rows(self):
        out = mqtt_core.topics_view(
            [
                _rec("espresense/settings/expiration/set", "300", ts=1.0),
                _rec("espresense/rooms/kitchen/status", "online", ts=2.0),
            ]
        )
        assert out["count"] == 2
        assert out["families"] == {"global_setting": 1, "node_status": 1}
        by_topic = {t["topic"]: t for t in out["topics"]}
        assert by_topic["espresense/settings/expiration/set"] == {
            "topic": "espresense/settings/expiration/set",
            "family": "global_setting",
            "retain": True,
            "bytes": 3,
            "payload_raw": "300",
            "payload": 300,
        }
        assert by_topic["espresense/rooms/kitchen/status"]["family"] == "node_status"

    def test_live_records_are_not_stored_state(self):
        out = mqtt_core.topics_view(
            [
                _rec("espresense/settings/expiration/set", "1", retain=False),
                _rec("espresense/rooms/kitchen/status", "online", retain=True),
            ]
        )
        assert out["count"] == 1
        assert [t["topic"] for t in out["topics"]] == ["espresense/rooms/kitchen/status"]

    def test_retained_beats_a_newer_live_message_on_the_same_topic(self):
        # a publisher rewriting a value during the window must not hide the
        # stored one; latest_by_topic picks the retained record first
        out = mqtt_core.topics_view(
            [
                _rec("espresense/settings/expiration/set", "300", ts=1.0),
                _rec("espresense/settings/expiration/set", "999", ts=2.0, retain=False),
            ]
        )
        assert out["count"] == 1
        assert out["topics"][0]["payload"] == 300

    def test_rewrites_keep_the_latest_retained_value(self):
        out = mqtt_core.topics_view(
            [
                _rec("espresense/settings/expiration/set", "100", ts=1.0),
                _rec("espresense/settings/expiration/set", "200", ts=2.0),
            ]
        )
        assert out["topics"][0]["payload"] == 200
        assert out["count"] == 1

    def test_json_payloads_arrive_parsed(self):
        out = mqtt_core.topics_view([_rec("espresense/settings/gps/set", '{"lat":1.0}')])
        assert out["topics"][0]["payload"] == {"lat": 1.0}
        assert out["topics"][0]["bytes"] == len('{"lat":1.0}')

    def test_broken_json_never_raises(self):
        out = mqtt_core.topics_view([_rec("espresense/rooms/x/status", "{broken")])
        assert out["topics"][0]["payload"] == "{broken"
        assert out["topics"][0]["family"] == "node_status"

    def test_foreign_prefix_dropped_with_prefix(self):
        out = mqtt_core.topics_view(
            [
                _rec("espresense/rooms/kitchen/status", "online"),
                _rec("home2/rooms/kitchen/status", "online"),
                _rec("nope/rooms/kitchen/status", "online"),
            ],
            prefix="espresense",
        )
        assert out["count"] == 1
        assert out["topics"][0]["topic"] == "espresense/rooms/kitchen/status"

    def test_no_prefix_keeps_everything(self):
        out = mqtt_core.topics_view(
            [
                _rec("espresense/rooms/x/status", "a"),
                _rec("home2/rooms/x/status", "b"),
            ]
        )
        assert out["count"] == 2

    def test_topics_sorted_and_families_counted(self):
        out = mqtt_core.topics_view(
            [
                _rec("espresense/rooms/b/status", "x", ts=3.0),
                _rec("espresense/rooms/a/status", "x", ts=1.0),
                _rec("espresense/settings/expiration/set", "1", ts=2.0),
            ]
        )
        assert [t["topic"] for t in out["topics"]] == [
            "espresense/rooms/a/status",
            "espresense/rooms/b/status",
            "espresense/settings/expiration/set",
        ]
        assert out["families"] == {"node_status": 2, "global_setting": 1}

    def test_malformed_records_are_skipped(self):
        out = mqtt_core.topics_view(
            [None, "nope", {"topic": "espresense/rooms/x/status", "retain": True}, {}]
        )
        assert out["count"] == 1
        assert out["topics"][0]["family"] == "node_status"

    def test_empty_input(self):
        out = mqtt_core.topics_view([])
        assert out == {"count": 0, "families": {}, "topics": []}

    def test_agrees_with_the_family_views(self):
        """The inventory must tell the same story as the dedicated read-backs."""
        records = [
            _rec("espresense/settings/expiration/set", "300"),
            _rec("espresense/settings/apple:1/config", '{"name":"Watch"}'),
            _rec("espresense/rooms/kitchen/status", "online"),
        ]
        out = mqtt_core.topics_view(mqtt_core.retained(records))
        by_topic = {t["topic"]: t["payload"] for t in out["topics"]}
        assert (
            by_topic["espresense/settings/expiration/set"]
            == mqtt_core.settings_view(mqtt_core.retained(records))["expiration"]
        )
        assert (
            by_topic["espresense/settings/apple:1/config"]
            == mqtt_core.device_configs_view(mqtt_core.retained(records))["apple:1"]
        )


class TestFirmwareDeviceTopic:
    """Live ESPresense v4 nodes publish sightings to <prefix>/devices/<id>/<room>.

    Regression: distances/sightings listened only on <prefix>/rooms/+/devices/+,
    a shape the firmware never publishes, so both returned 0 messages.
    """

    PAYLOAD = (
        '{"mac":"d5a89ae7ad29","id":"tile:d5a89ae7ad29","rssi@1m":-71,'
        '"rssi":-47.50,"rxAdj":-13,"rssiVar":10.89,"distance":0.01,'
        '"var":0.00,"close":true,"int":6467}'
    )

    def _rec(self, room, payload=None):
        return {
            "topic": f"espresense/devices/tile:d5a89ae7ad29/{room}",
            "payload": payload or self.PAYLOAD,
            "ts": 1,
        }

    def test_firmware_topic_parses_room_and_device(self):
        assert telemetry_core._parse_device_topic(
            "espresense/devices/tile:d5a89ae7ad29/dining_room", "espresense"
        ) == ("dining_room", "tile:d5a89ae7ad29")

    def test_legacy_topic_still_parses(self):
        assert telemetry_core._parse_device_topic(
            "espresense/rooms/kitchen/devices/d1", "espresense"
        ) == ("kitchen", "d1")

    def test_other_shapes_are_rejected(self):
        for topic in (
            "espresense/devices/d1",
            "espresense/devices/d1/kitchen/extra",
            "espresense/devices//kitchen",
            "espresense/rooms/kitchen/telemetry",
            "other/devices/d1/kitchen",
        ):
            assert telemetry_core._parse_device_topic(topic, "espresense") is None, topic

    def test_filter_defaults_and_narrows(self):
        f = telemetry_core.device_topic_filter
        assert f("espresense") == "espresense/devices/+/+"
        assert f("espresense", "tile:abc") == "espresense/devices/tile:abc/+"
        assert f("espresense", room="kitchen") == "espresense/devices/+/kitchen"

    def test_sightings_from_firmware_records(self):
        weaker = self.PAYLOAD.replace('"rssi":-47.50', '"rssi":-60.00').replace(
            '"distance":0.01', '"distance":0.09'
        )
        out = telemetry_core.aggregate_sightings(
            [self._rec("dining_room"), self._rec("kitchen", weaker)]
        )
        assert out["messages"] == 2
        assert out["devices"]["tile:d5a89ae7ad29"]["dining_room"]["latest"]["rssi"] == -47.5
        assert out["strongest"]["tile:d5a89ae7ad29"] == "dining_room"
        assert out["closest"]["tile:d5a89ae7ad29"] == "dining_room"

    def test_distances_from_firmware_records(self):
        snap = telemetry_core.aggregate_distances([self._rec("dining_room")])
        assert snap["devices"]["tile:d5a89ae7ad29"]["dining_room"]["distance"] == 0.01


# ── devices in config.yaml: the per-device location filters ─────────────────


class TestConfigDeviceFilters:
    """`core/config_devices` — filter fields beyond id/name/rssi@1m."""

    BASE = 'devices:\n  - id: "irk:aaa"\n    name: Phone\n'

    @pytest.fixture
    def cfg(self):
        return yaml_io.load(self.BASE)

    def _yaml(self, cfg):
        return yaml_io.dumps(cfg)

    # ── add ──────────────────────────────────────────────────────────────

    def test_add_with_every_filter_field(self):
        cfg = yaml_io.load(self.BASE)
        out = config_devices_core.add(
            cfg,
            "beacon-9",
            discovery=False,
            include="irk:abc,tile:1",
            exclude="ghost",
            id_prefix_filter="irk:",
            accuracy=1.5,
            distance=8,
        )
        assert out["added"] is True
        for field, expected in [
            ("discovery", False),
            ("include", "irk:abc,tile:1"),
            ("exclude", "ghost"),
            ("id_prefix_filter", "irk:"),
            ("accuracy", 1.5),
            ("distance", 8),
        ]:
            assert out[field] == expected

    def test_add_filter_fields_land_on_disk(self):
        cfg = yaml_io.load(self.BASE)
        config_devices_core.add(cfg, "beacon-9", distance=8, include="a,b")
        text = self._yaml(cfg)
        assert "distance: 8" in text
        assert "include: a,b" in text

    def test_add_integral_clamps_stay_integral(self):
        cfg = yaml_io.load(self.BASE)
        config_devices_core.add(cfg, "b", accuracy=3, distance=10)
        text = self._yaml(cfg)
        assert "accuracy: 3" in text
        assert "distance: 10" in text

    def test_add_none_fields_are_absent(self):
        cfg = yaml_io.load(self.BASE)
        config_devices_core.add(cfg, "b")
        assert "include" not in self._yaml(cfg)

    def test_add_refuses_zero_clamp(self):
        cfg = yaml_io.load(self.BASE)
        with pytest.raises(config_devices_core.DeviceConfigError):
            config_devices_core.add(cfg, "b", distance=0)

    def test_add_refuses_negative_clamp(self):
        cfg = yaml_io.load(self.BASE)
        with pytest.raises(config_devices_core.DeviceConfigError, match="accuracy"):
            config_devices_core.add(cfg, "b", accuracy=-1)

    def test_add_refuses_empty_filter_string(self):
        cfg = yaml_io.load(self.BASE)
        with pytest.raises(config_devices_core.DeviceConfigError, match="include"):
            config_devices_core.add(cfg, "b", include="   ")

    # ── rows ─────────────────────────────────────────────────────────────

    def test_rows_promote_filter_fields(self):
        cfg = yaml_io.load(self.BASE)
        config_devices_core.add(cfg, "b", discovery=False, distance=8)
        rows = config_devices_core.list_devices(cfg)
        assert rows[1]["distance"] == 8
        assert rows[1]["discovery"] is False

    def test_rows_keep_unknown_keys_in_extra(self):
        cfg = yaml_io.load(
            "devices:\n  - id: a\n    unknown_future_key: keep-me\n    distance: 5\n"
        )
        row = config_devices_core.list_devices(cfg)[0]
        assert row["extra"] == {"unknown_future_key": "keep-me"}
        assert row["distance"] == 5

    # ── update ───────────────────────────────────────────────────────────

    def test_update_sets_and_reports_filters(self, cfg):
        out = config_devices_core.update(cfg, "irk:aaa", include="a,b", exclude="ghost")
        assert set(out["changed"]) == {"include", "exclude"}
        assert out["after"]["include"] == "a,b"

    def test_update_clears_a_filter(self, cfg):
        config_devices_core.update(cfg, "irk:aaa", distance=8)
        out = config_devices_core.update(cfg, "irk:aaa", distance=None)
        assert out["changed"] == ["distance"]
        assert "distance" not in cfg["devices"][0]

    def test_update_clearing_an_absent_filter_changes_nothing(self, cfg):
        out = config_devices_core.update(cfg, "irk:aaa", include=None)
        assert out["changed"] == []

    def test_update_untouched_fields_survive(self, cfg):
        config_devices_core.update(cfg, "irk:aaa", exclude="ghost")
        text = self._yaml(cfg)
        assert "name: Phone" in text

    def test_update_to_the_same_value_changes_nothing(self, cfg):
        config_devices_core.update(cfg, "irk:aaa", include="a,b")
        out = config_devices_core.update(cfg, "irk:aaa", include="a,b")
        assert out["changed"] == []

    def test_update_refuses_bad_clamp(self, cfg):
        with pytest.raises(config_devices_core.DeviceConfigError):
            config_devices_core.update(cfg, "irk:aaa", distance=0)

    def test_update_allows_discovery_flag(self, cfg):
        out = config_devices_core.update(cfg, "irk:aaa", discovery=True)
        assert out["changed"] == ["discovery"]
        assert out["after"]["discovery"] is True

    # ── round trip with the rest of the block ────────────────────────────

    def test_full_edit_cycle_is_reversible(self):
        text = "devices:\n  - id: a\n    name: A\n"
        cfg = yaml_io.load(text)
        config_devices_core.add(cfg, "b", include="x", distance=5)
        config_devices_core.update(cfg, "b", distance=None)
        config_devices_core.remove(cfg, "b")
        assert self._yaml(cfg) == text


# ── devices.update_device: the runtime-side location filters (v0.16.0) ──────


class TestRuntimeDeviceFilters:
    """devices.update_device carries the six filters on the runtime PUT.

    v0.15.0 brought them to config.yaml; this completes the live half —
    the same guard rails (non-empty strings, clamps > 0) and the same
    camelCase spellings the companion's device object exposes, with NO
    clear-twins because the runtime store cannot express an absent key.
    """

    def _client(self):
        client = MagicMock()
        client.put = MagicMock(return_value={"ok": True})
        return client

    def test_discovery_flag_sent_as_bool(self):
        client = self._client()
        devices.update_device(client, "dev1", discovery=False)
        sent = client.put.call_args[1]["json"]
        assert sent == {"discovery": False}

    def test_include_sent_stripped(self):
        client = self._client()
        devices.update_device(client, "dev1", include=" a,b ")
        sent = client.put.call_args[1]["json"]
        assert sent == {"include": "a,b"}

    def test_exclude_and_prefix_map_to_camel_case(self):
        client = self._client()
        devices.update_device(client, "dev1", exclude="ghost", id_prefix_filter="tile:")
        sent = client.put.call_args[1]["json"]
        assert sent == {"exclude": "ghost", "idPrefixFilter": "tile:"}

    def test_integral_clamp_stays_int(self):
        client = self._client()
        devices.update_device(client, "dev1", accuracy=3.0)
        assert client.put.call_args[1]["json"] == {"accuracy": 3}

    def test_fractional_clamp_stays_float(self):
        client = self._client()
        devices.update_device(client, "dev1", distance=10.5)
        assert client.put.call_args[1]["json"] == {"distance": 10.5}

    def test_filters_mix_with_identity(self):
        client = self._client()
        devices.update_device(client, "dev1", name="Watch", include="w1", distance=8)
        sent = client.put.call_args[1]["json"]
        assert sent == {"name": "Watch", "include": "w1", "distance": 8}

    def test_zero_clamp_refused(self):
        client = self._client()
        with pytest.raises(devices.DeviceSettingsError) as exc:
            devices.update_device(client, "dev1", accuracy=0)
        assert "disables" in str(exc.value)
        client.put.assert_not_called()

    def test_negative_clamp_refused(self):
        client = self._client()
        with pytest.raises(devices.DeviceSettingsError):
            devices.update_device(client, "dev1", distance=-1)
        client.put.assert_not_called()

    def test_non_numeric_clamp_refused(self):
        with pytest.raises(devices.DeviceSettingsError):
            devices.update_device(self._client(), "dev1", distance="ten")

    def test_empty_string_filter_refused(self):
        client = self._client()
        with pytest.raises(devices.DeviceSettingsError) as exc:
            devices.update_device(client, "dev1", include="")
        assert "non-empty" in str(exc.value)
        client.put.assert_not_called()

    def test_whitespace_only_filter_refused(self):
        with pytest.raises(devices.DeviceSettingsError):
            devices.update_device(self._client(), "dev1", include="   ")

    def test_runtime_filter_keys_are_the_only_spellings(self):
        # the PUT must use the companion's camelCase key set, pinned here so
        # a rename can never silently drift into a key the companion ignores
        assert set(devices.RUNTIME_FILTER_KEYS.values()) == {
            "include",
            "exclude",
            "idPrefixFilter",
            "accuracy",
            "distance",
        }

    def test_no_settings_at_all_still_returns_none(self):
        client = self._client()
        assert devices.update_device(client, "dev1") is None
        client.put.assert_not_called()


# ───────────────────────────────────────────── device presence (mqtt presence)


def _rec(topic, payload, *, retain=True, ts=0.0):
    return {"topic": topic, "payload": payload, "ts": ts, "retain": retain}


class TestDevicePresenceClassification:
    """`<prefix>/devices/<device>` is now its own family: device_presence."""

    def test_bare_device_topic(self):
        assert mqtt_core.classify_topic("espresense/devices/apple:1:9-12") == "device_presence"

    def test_prefix_is_irrelevant(self):
        assert mqtt_core.classify_topic("home/devices/tag") == "device_presence"

    def test_never_shadows_raw_device_distance(self):
        # one segment deeper is the per-node raw distance, unchanged
        assert mqtt_core.classify_topic("espresense/devices/d1/kitchen") == "raw_device_distance"

    def test_never_shadowed_by_rooms_shapes(self):
        assert mqtt_core.classify_topic("espresense/rooms/kitchen/devices/d1") == "device_sighting"

    def test_topic_inventory_counts_the_family(self):
        records = [
            _rec("espresense/devices/d1", "Kitchen"),
            _rec("espresense/devices/d2", "away"),
            _rec("espresense/rooms/kitchen/status", "online"),
        ]
        view = mqtt_core.topics_view(records)
        assert view["families"]["device_presence"] == 2


class TestParsePresencePayload:
    def test_plain_room_name(self):
        assert mqtt_core.parse_presence_payload("Kitchen") == {"room": "Kitchen", "away": False}

    def test_room_with_confidence_suffix(self):
        assert mqtt_core.parse_presence_payload("garage/100") == {"room": "garage", "away": False}

    def test_away_is_case_insensitive(self):
        for payload in ("away", "AWAY", "Away"):
            assert mqtt_core.parse_presence_payload(payload) == {"room": None, "away": True}

    def test_json_room_object(self):
        assert mqtt_core.parse_presence_payload('{"room": "Office"}') == {
            "room": "Office",
            "away": False,
        }

    def test_json_state_object(self):
        assert mqtt_core.parse_presence_payload('{"state": "Kitchen"}') == {
            "room": "Kitchen",
            "away": False,
        }

    def test_json_away_state(self):
        assert mqtt_core.parse_presence_payload('{"state": "away"}') == {"room": None, "away": True}

    def test_json_without_usable_key_is_not_a_room(self):
        assert mqtt_core.parse_presence_payload('{"x": 1}') == {"room": None, "away": False}

    def test_empty_payload_is_no_presence(self):
        assert mqtt_core.parse_presence_payload("") == {"room": None, "away": False}

    def test_broken_json_is_text_and_land_on_a_room(self):
        assert mqtt_core.parse_presence_payload('{"room"') == {"room": '{"room"', "away": False}

    def test_slash_only_room_becomes_no_presence(self):
        assert mqtt_core.parse_presence_payload("/100") == {"room": None, "away": False}

    def test_whitespace_is_trimmed(self):
        assert mqtt_core.parse_presence_payload("  Kitchen  ") == {
            "room": "Kitchen",
            "away": False,
        }


class TestPresenceDeviceId:
    def test_bare_shape(self):
        assert mqtt_core._presence_device_id("espresense/devices/d1", "espresense") == "d1"

    def test_raw_distance_shape_is_not_presence(self):
        assert mqtt_core._presence_device_id("espresense/devices/d1/kitchen", "espresense") is None

    def test_foreign_prefix_is_dropped(self):
        assert mqtt_core._presence_device_id("other/devices/d1", "espresense") is None

    def test_empty_device_segment(self):
        assert mqtt_core._presence_device_id("espresense/devices/", "espresense") is None


class TestPresenceView:
    def test_rooms_and_away_split(self):
        records = [
            _rec("espresense/devices/d1", "Kitchen"),
            _rec("espresense/devices/d2", "away"),
            _rec("espresense/devices/d3", "Office", retain=False),
        ]
        view = mqtt_core.presence_view(records)
        assert view["count"] == 3
        assert view["inside"] == ["d1", "d3"]
        assert view["away"] == ["d2"]
        assert view["devices"]["d2"]["away"] is True

    def test_retained_beats_newer_live(self):
        records = [
            _rec("espresense/devices/d1", "Kitchen", retain=True, ts=1.0),
            _rec("espresense/devices/d1", "Gym", retain=False, ts=99.0),
        ]
        view = mqtt_core.presence_view(records)
        assert view["devices"]["d1"]["room"] == "Kitchen"
        assert view["devices"]["d1"]["retain"] is True

    def test_recency_breaks_ties_within_same_retain_flag(self):
        records = [
            _rec("espresense/devices/d1", "Kitchen", retain=False, ts=1.0),
            _rec("espresense/devices/d1", "Gym", retain=False, ts=2.0),
        ]
        assert mqtt_core.presence_view(records)["devices"]["d1"]["room"] == "Gym"

    def test_raw_distance_neighbours_never_misattribute(self):
        records = [_rec("espresense/devices/d1/kitchen", "Kitchen")]
        view = mqtt_core.presence_view(records)
        assert view["count"] == 0
        assert view["devices"] == {}

    def test_prefix_filter_drops_foreign_topics(self):
        records = [
            _rec("home/devices/d1", "Kitchen"),
            _rec("espresense/devices/d2", "Gym"),
        ]
        view = mqtt_core.presence_view(records, prefix="home")
        assert view["inside"] == ["d1"]

    def test_device_filter_narrows(self):
        records = [
            _rec("espresense/devices/d1", "Kitchen"),
            _rec("espresense/devices/d2", "Gym"),
        ]
        view = mqtt_core.presence_view(records, device="d2")
        assert view["count"] == 1
        assert view["devices"]["d2"]["room"] == "Gym"

    def test_non_dict_records_are_ignored(self):
        assert mqtt_core.presence_view(["junk", None])["count"] == 0


class TestPresenceRowsAndSnapshot:
    def test_rows_sorted_by_device_with_away_marker(self):
        snapshot = mqtt_core.presence_view(
            [
                _rec("espresense/devices/b-d2", "away"),
                _rec("espresense/devices/a-d1", "Kitchen", retain=False),
            ]
        )
        rows = mqtt_core.presence_rows(snapshot)
        assert [r["device"] for r in rows] == ["a-d1", "b-d2"]
        assert rows[0]["presence"] == "inside"
        assert rows[0]["retained"] is False
        assert rows[1]["room"] == "-"
        assert rows[1]["presence"] == "away"

    def test_snapshot_subscribes_to_the_narrow_filter(self):
        with patch.object(mqtt_core, "watch", return_value=[]) as mock_watch:
            out = mqtt_core.presence_snapshot(
                "broker.local",
                duration=3.0,
                prefix="home",
                device_id="d1",
                username="u",
                password="p",
            )
        assert mock_watch.call_args[0][0] == "broker.local"
        assert mock_watch.call_args[0][1] == "home/devices/d1"
        assert out["topic_filter"] == "home/devices/d1"
        assert out["duration"] == 3.0
        assert out["prefix"] == "home"
        assert out["count"] == 0

    def test_snapshot_fold_matches_the_view(self):
        records = [_rec("espresense/devices/d1", "Kitchen")]
        with patch.object(mqtt_core, "watch", return_value=records):
            out = mqtt_core.presence_snapshot("broker.local")
        assert out["devices"]["d1"]["room"] == "Kitchen"
        assert out["topic_filter"] == "espresense/devices/+"


# ── per-node settings read-back (v0.18.0) ────────────────────────────────────


class TestNodeSettingsView:
    """Folds <prefix>/rooms/+/+/set records into {node: {key: parsed value}}."""

    def test_grouped_by_node_then_key_with_payload_parsing(self):
        recs = [
            {"topic": "espresense/rooms/kitchen/room/set", "payload": "Kitchen"},
            {"topic": "espresense/rooms/kitchen/absorption/set", "payload": "2"},
            {"topic": "espresense/rooms/office/fix/set", "payload": "false"},
            {"topic": "home/rooms/desk/tx_ref_rssi/set", "payload": "-59"},
        ]
        view = mqtt_core.node_settings_view(recs)
        assert view["kitchen"] == {"room": "Kitchen", "absorption": 2}
        assert view["office"] == {"fix": False}
        assert view["desk"] == {"tx_ref_rssi": -59}

    def test_json_object_payload_parses(self):
        recs = [
            {
                "topic": "espresense/rooms/kitchen/device_settings/set",
                "payload": '{"apple:1005:9-12": {"rssi@1m": -63}}',
            },
        ]
        view = mqtt_core.node_settings_view(recs)
        assert view == {"kitchen": {"device_settings": {"apple:1005:9-12": {"rssi@1m": -63}}}}

    def test_families_never_bleed(self):
        recs = [
            # global setting: wrong 3rd-from-last marker
            {"topic": "espresense/settings/expiration/set", "payload": "300"},
            # device config: ends config, not set
            {"topic": "espresense/settings/apple:1:2/config", "payload": "{}"},
            # status / telemetry: bare suffix
            {"topic": "espresense/rooms/kitchen/status", "payload": "online"},
            {"topic": "espresense/rooms/kitchen/telemetry", "payload": '{"count": 1}'},
            # sighting: <room>/devices/<id> under rooms
            {"topic": "espresense/rooms/kitchen/devices/apple:1:2", "payload": "1.5"},
            # raw distance + presence under devices
            {"topic": "espresense/devices/apple:1:2/kitchen", "payload": "1.5"},
            {"topic": "espresense/devices/apple:1:2", "payload": "Kitchen"},
            # companion mirror
            {"topic": "espresense/companion/apple:1:2", "payload": "{}"},
            {"topic": "espresense/rooms/kitchen/room/set", "payload": "Kitchen"},
        ]
        view = mqtt_core.node_settings_view(recs)
        assert view == {"kitchen": {"room": "Kitchen"}}
        # and folding the same collection into the sibling views never
        # leaks the node-setting record
        assert mqtt_core.settings_view(recs) == {"expiration": 300}
        assert mqtt_core.device_configs_view(recs) == {"apple:1:2": {}}
        assert mqtt_core.presence_view(recs, prefix="espresense") != {}

    def test_malformed_topic_ignored(self):
        assert mqtt_core.node_settings_view([{"topic": "set", "payload": "1"}]) == {}
        assert mqtt_core.node_settings_view([{"topic": "rooms//  /set", "payload": "1"}]) == {}

    def test_junk_and_empty(self):
        assert mqtt_core.node_settings_view(None) == {}
        assert mqtt_core.node_settings_view([]) == {}
        assert mqtt_core.node_settings_view([None, "x", 5]) == {}

    def test_empty_node_or_key_segment_ignored(self):
        assert mqtt_core.node_settings_view([{"topic": "x/rooms//set", "payload": "1"}]) == {}

    def test_composes_with_retained(self):
        recs = [
            {"topic": "espresense/rooms/kitchen/room/set", "payload": "old", "retain": False},
            {"topic": "espresense/rooms/kitchen/room/set", "payload": "Kitchen", "retain": True},
        ]
        view = mqtt_core.node_settings_view(mqtt_core.retained(recs))
        assert view == {"kitchen": {"room": "Kitchen"}}

    def test_composes_with_latest_by_topic(self):
        recs = [
            {
                "topic": "espresense/rooms/kitchen/room/set",
                "payload": "v1",
                "retain": True,
                "ts": 1,
            },
            {
                "topic": "espresense/rooms/kitchen/room/set",
                "payload": "v2",
                "retain": True,
                "ts": 2,
            },
        ]
        view = mqtt_core.node_settings_view(mqtt_core.latest_by_topic(recs).values())
        assert view == {"kitchen": {"room": "v2"}}


# ── external connectors (core/connectors.py) ─────────────────────────────────


CONNECTOR_LIST = [
    {"type": "mqtt", "enabled": True, "description": "MQTT bridge", "rooms": ["kitchen"]},
    {"type": "esphome", "enabled": False, "description": "ESPHome export"},
]


class TestNormalizeConnectorId:
    def test_strips_and_lowercases(self):
        assert connectors_core.normalize_id("  MQTT ") == "mqtt"

    def test_empty_id_raises(self):
        with pytest.raises(connectors_core.ConnectorError, match="non-empty"):
            connectors_core.normalize_id("   ")
        with pytest.raises(connectors_core.ConnectorError, match="non-empty"):
            connectors_core.normalize_id("")
        with pytest.raises(connectors_core.ConnectorError, match="non-empty"):
            connectors_core.normalize_id(None)  # type: ignore[arg-type]


class TestFindConnectorById:
    def test_finds_settings_by_type_case_insensitively(
        self,
    ):
        found = connectors_core.find(CONNECTOR_LIST, "MQTT")
        assert found is not None
        assert found["description"] == "MQTT bridge"

    def test_matching_identity_key_can_be_id_too(self):
        found = connectors_core.find([{"id": "Espalexa", "enabled": True}], "espalexa")
        assert found is not None
        assert found["enabled"] is True

    def test_absent_returns_none(self):
        assert connectors_core.find(CONNECTOR_LIST, "espalexa") is None
        assert connectors_core.find([], "mqtt") is None

    def test_non_dict_entries_ignored(self):
        assert connectors_core.find(["x", None, 5], "mqtt") is None

    def test_identity_lookup_normalises_empty_case(self):
        assert connectors_core.find([{}], "mqtt") is None


class TestConnectorRows:
    def test_rows_normalize_the_three_display_columns(self):
        rows = connectors_core.rows(CONNECTOR_LIST)
        assert rows == [
            {"type": "mqtt", "enabled": True, "description": "MQTT bridge"},
            {"type": "esphome", "enabled": False, "description": "ESPHome export"},
        ]

    def test_camel_case_spellings_are_handled(self):
        rows = connectors_core.rows([{"Type": "MQTT", "Enabled": True, "Description": "bridge"}])
        assert rows == [{"type": "MQTT", "enabled": True, "description": "bridge"}]

    def test_absent_optional_fields_are_none(self):
        rows = connectors_core.rows([{"type": "mqtt"}])
        assert rows == [{"type": "mqtt", "enabled": None, "description": None}]

    def test_absent_enabled_is_none_not_false(self):
        """A missing flag must not print as a configured-off connector."""
        rows = connectors_core.rows([{"type": "mqtt"}])
        assert rows[0]["enabled"] is None


class TestListConnectors:
    def _client(self, response):
        client = MagicMock()
        client.get.return_value = response
        return client

    def test_list_is_the_wire_response(self):
        client = self._client(CONNECTOR_LIST)
        assert connectors_core.list_connectors(client) == CONNECTOR_LIST
        client.get.assert_called_once_with("/api/connectors")

    def test_wrapped_container_unwrapped(self):
        assert (
            connectors_core.list_connectors(self._client({"connectors": CONNECTOR_LIST}))
            == CONNECTOR_LIST
        )

    def test_id_settings_mapping_annotated_with_keys(self):
        got = connectors_core.list_connectors(
            self._client({"mqtt": {"enabled": True}, "esphome": {"enabled": False}})
        )
        assert [row["type"] for row in connectors_core.rows(got)] == ["mqtt", "esphome"]

    def test_single_settings_dict_is_one_entry(self):
        got = connectors_core.list_connectors(self._client({"type": "mqtt", "enabled": True}))
        assert got == [{"type": "mqtt", "enabled": True}]

    def test_none_response_raises(self):
        with pytest.raises(connectors_core.ConnectorError, match="no connectors payload"):
            connectors_core.list_connectors(self._client(None))

    def test_scalar_response_raises(self):
        with pytest.raises(connectors_core.ConnectorError, match="unexpected"):
            connectors_core.list_connectors(self._client("nope"))

    def test_empty_list_is_valid_but_empty(self):
        assert connectors_core.list_connectors(self._client([])) == []


class TestGetConnector:
    def test_found_returns_full_settings(self):
        client = MagicMock()
        client.get.return_value = CONNECTOR_LIST
        assert connectors_core.get_connector(client, "mqtt") == CONNECTOR_LIST[0]

    def test_absent_connector_raises_with_guidance(self):
        client = MagicMock()
        client.get.return_value = CONNECTOR_LIST
        with pytest.raises(connectors_core.ConnectorError, match="'espalexa' is not configured"):
            connectors_core.get_connector(client, "espalexa")


class TestMergeSettings:
    def test_nested_dicts_merge_recursively(self):
        merged = connectors_core.merge_settings(
            {"a": {"x": 1, "y": 2}, "b": 1}, {"a": {"y": 3, "z": 4}}
        )
        assert merged == {"a": {"x": 1, "y": 3, "z": 4}, "b": 1}

    def test_scalars_replace(self):
        assert connectors_core.merge_settings({"enabled": True}, {"enabled": False}) == {
            "enabled": False
        }

    def test_non_dict_patch_value_replaces_wholesale(self):
        merged = connectors_core.merge_settings({"a": {"x": 1}}, {"a": [1, 2]})
        assert merged == {"a": [1, 2]}

    def test_inputs_not_mutated(self):
        current = {"a": {"x": 1}}
        patch = {"a": {"y": 2}}
        connectors_core.merge_settings(current, patch)
        assert current == {"a": {"x": 1}}
        assert patch == {"a": {"y": 2}}

    def test_merge_over_empty_current(self):
        assert connectors_core.merge_settings({}, {"enabled": True}) == {"enabled": True}


class TestDescribeTypes:
    def test_catalog_lists_the_shipped_connectors(self):
        types = connectors_core.describe_types()
        names = [entry["type"] for entry in types]
        assert {"mqtt", "esphome", "espalexa"} <= set(names)
        assert all(entry.get("description") for entry in types)

    def test_returns_copies_not_the_modules(self):
        types = connectors_core.describe_types()
        types[0]["description"] = "mutated"
        assert connectors_core.describe_types()[0]["description"] != "mutated"


class TestUpdateConnector:
    def _client(self, response=CONNECTOR_LIST):
        client = MagicMock()
        client.get.return_value = response
        return client

    def test_patch_mode_merges_onto_current_and_puts(self):
        client = self._client()
        out = connectors_core.update_connector(client, "mqtt", patch={"enabled": False})
        assert out == {
            "type": "mqtt",
            "mode": "patch",
            "applied": {**CONNECTOR_LIST[0], "enabled": False},
            "dry_run": False,
        }
        client.get.assert_called_once_with("/api/connectors")
        client.put.assert_called_once_with(
            "/api/connectors/mqtt", json={**CONNECTOR_LIST[0], "enabled": False}
        )

    def test_patch_keeps_unmentioned_subkeys(self):
        current = {"type": "mqtt", "rooms": {"kitchen": True, "study": True}}
        client = self._client([current])
        out = connectors_core.update_connector(client, "mqtt", patch={"rooms": {"study": False}})
        assert out["applied"]["rooms"] == {"kitchen": True, "study": False}

    def test_replace_mode_puts_the_payload_as_is_without_getting(self):
        client = self._client()
        payload = {"enabled": False, "rooms": ["kitchen"]}
        out = connectors_core.update_connector(client, "espalexa", replace=payload)
        assert out["mode"] == "replace"
        assert out["applied"] == payload
        client.get.assert_not_called()
        client.put.assert_called_once_with("/api/connectors/espalexa", json=payload)

    def test_dry_run_reports_without_putting(self):
        client = self._client()
        out = connectors_core.update_connector(
            client, "mqtt", patch={"enabled": False}, dry_run=True
        )
        assert out["dry_run"] is True
        client.put.assert_not_called()

    def test_patch_into_unconfigured_connector_is_refused(self):
        client = self._client()
        with pytest.raises(connectors_core.ConnectorError, match="not configured"):
            connectors_core.update_connector(client, "espalexa", patch={"enabled": False})
        client.put.assert_not_called()

    def test_no_patch_and_no_replace_refused(self):
        with pytest.raises(connectors_core.ConnectorError, match="nothing to apply"):
            connectors_core.update_connector(self._client(), "mqtt")

    def test_patch_flag_false_is_still_a_patch(self):
        """`--disable` must map to a real patch even when dict is falsy-ish."""
        client = self._client()
        out = connectors_core.update_connector(client, "mqtt", patch={"enabled": False})
        assert out["applied"]["enabled"] is False


# ── companion deployment logs (k8s_backend.logs) ────────────────────────────


class TestK8sLogsBackend:
    """`companion logs` — kubectl logs against the deployment, safely."""

    TARGET = k8s_backend.K8sTarget()

    @pytest.fixture()
    def run_mock(self):
        """Patch the kubectl runner and hand back a mock returning one log line."""
        with patch.object(k8s_backend, "_run") as mock:
            mock.return_value = MagicMock(returncode=0, stdout="log line 1\n", stderr="")
            yield mock

    def _argv(self, run_mock):
        return run_mock.call_args[0][0]

    def test_default_call_targets_the_deployment_and_container(self, run_mock):
        out = k8s_backend.logs(self.TARGET, tail=200)
        assert out == "log line 1\n"
        argv = self._argv(run_mock)
        assert argv[:3] == ["-n", "espresense", "logs"]
        assert argv[3] == "deployment/espresense-companion"
        assert argv[4:6] == ["-c", "espresense-companion"]
        assert argv[6] == "--tail=200"
        assert "--previous" not in argv

    def test_since_is_forwarded_as_one_attached_flag(self, run_mock):
        k8s_backend.logs(self.TARGET, since="1h")
        argv = self._argv(run_mock)
        assert "--since=1h" in argv
        assert not any(a.startswith("--tail") for a in argv)  # no tail -> no --tail

    def test_previous_reads_the_crashed_container(self, run_mock):
        k8s_backend.logs(self.TARGET, tail=100, previous=True)
        assert "--previous" in self._argv(run_mock)

    def test_container_override_replaces_the_default(self, run_mock):
        other = k8s_backend.K8sTarget(container="other")
        k8s_backend.logs(other, tail=1)
        argv = self._argv(run_mock)
        assert argv[argv.index("-c") + 1] == "other"

    def test_tail_none_fetches_the_whole_log(self, run_mock):
        k8s_backend.logs(self.TARGET)
        argv = self._argv(run_mock)
        assert not any(a.startswith("--tail") for a in argv)

    def test_stdout_only_stderr_never_leaks_into_the_log_text(self):
        mock_run = MagicMock(returncode=0, stdout="line", stderr="warning on stderr")
        with patch.object(k8s_backend, "_run", return_value=mock_run):
            assert k8s_backend.logs(self.TARGET) == "line"

    def test_tail_must_be_positive(self):
        with patch.object(k8s_backend, "_run") as mock_run:
            for bad in (0, -5):
                with pytest.raises(ValueError, match="--tail must be >= 1"):
                    k8s_backend.logs(self.TARGET, tail=bad)
        mock_run.assert_not_called()

    @pytest.mark.parametrize(
        "since",
        [
            "5m",  # duration — fine
            "1h",  # duration — fine
            "2026-01-01T00:00:00Z",  # RFC3339 — fine
        ],
    )
    def test_since_accepts_durations_and_rfc3339(self, run_mock, since):
        k8s_backend.logs(self.TARGET, since=since)
        assert f"--since={since}" in self._argv(run_mock)

    @pytest.mark.parametrize(
        "since",
        [
            "",  # empty
            " ",  # whitespace only
            "\0",  # null byte
            "rm -rf /;x",  # shell metacharacters
            "-extra-flag",  # leading dash would look like another kubectl flag
            "a b",  # spaces
            "abc\n-1",  # newline / additional flag
        ],
    )
    def test_since_rejects_unsafe_values_before_kubectl(self, run_mock, since):
        with pytest.raises(ValueError):
            k8s_backend.logs(self.TARGET, since=since)
        run_mock.assert_not_called()

    def test_since_is_stripped_before_validation(self, run_mock):
        k8s_backend.logs(self.TARGET, since="  5m  ")
        assert "--since=5m" in self._argv(run_mock)

    def test_kubectl_failure_raises_runtime_error(self):
        """`_run(check=True)` must surface a non-zero kubectl exit."""
        fail = MagicMock(returncode=1, stdout="", stderr="connection refused")
        with patch.object(k8s_backend, "_kubectl", return_value="/bin/kubectl"):
            with patch.object(k8s_backend.subprocess, "run", return_value=fail):
                with pytest.raises(RuntimeError, match="failed"):
                    k8s_backend.logs(self.TARGET, tail=10)
