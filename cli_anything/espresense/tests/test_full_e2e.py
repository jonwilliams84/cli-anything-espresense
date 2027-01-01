"""End-to-end tests for the live presence-query commands (v0.3.0 refine pass).

Runs the real Click CLI (CliRunner) with mocked transports — no companion, no
broker — asserting that the new commands parse `--json`, render human tables,
fail cleanly, and compose with the existing `history` / `mqtt watch` commands.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from click.testing import CliRunner

from cli_anything.espresense.core import mqtt as mqtt_core
from cli_anything.espresense.espresense_cli import cli
from cli_anything.espresense import espresense_cli as cli_mod_k8s
from cli_anything.espresense.utils import yaml_io

# ── shared helpers ───────────────────────────────────────────────────────────


def _cfg(tmp_path, body="{}"):
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(body)
    return cfg_path


DIST_RECORDS = [
    {"topic": "espresense/rooms/kitchen/devices/d1", "payload": "3.0", "ts": 101.0},
    {"topic": "espresense/rooms/hall/devices/d1", "payload": "5.0", "ts": 102.0},
    {"topic": "espresense/rooms/hall/devices/d1", "payload": "4.5", "ts": 103.0},
    {"topic": "espresense/rooms/kitchen/devices/d2", "payload": "2.0", "ts": 104.0},
]

STATUS_RECORDS = [
    {"topic": "espresense/rooms/kitchen/status", "payload": "online", "ts": 1.0},
    {"topic": "espresense/rooms/hall/status", "payload": "offline", "ts": 1.0},
]

TELEM_RECORDS = [
    {
        "topic": "espresense/rooms/kitchen/telemetry",
        "payload": '{"uptime": 3600, "freeMem": 143000, "rssi": -62, "ip": "10.0.0.5", "ver": "1.0"}',
        "ts": 10.0,
    },
    {
        "topic": "espresense/rooms/kitchen/telemetry",
        "payload": '{"uptime": 3700, "freeMem": 139000, "rssi": -64, "ip": "10.0.0.5", "ver": "1.0"}',
        "ts": 11.0,
    },
    {
        "topic": "espresense/rooms/hall/telemetry",
        "payload": '{"uptime": 120, "freeMem": 220000, "rssi": -55, "ip": "10.0.0.6", "ver": "1.0"}',
        "ts": 12.0,
    },
]

# JSON sightings on the bare <room>/devices/<id> topic (rssi, distance,
# expRssi), next to bare-number payloads on the /distance subtopic.
SIGHTING_RECORDS = [
    {
        "topic": "espresense/rooms/kitchen/devices/d1",
        "payload": '{"id": "d1", "name": "Phone", "rssi": -61, "distance": 4.9, "expRssi": -75}',
        "ts": 20.0,
    },
    {
        "topic": "espresense/rooms/kitchen/devices/d1",
        "payload": '{"rssi": "-58", "distance": "4.5"}',
        "ts": 21.0,
    },
    {
        "topic": "espresense/rooms/hall/devices/d1",
        "payload": '{"rssi": -85, "distance": 1.2}',
        "ts": 22.0,
    },
    {"topic": "espresense/rooms/hall/devices/d1/distance", "payload": "1.3", "ts": 23.0},
]


# ── devices whereis ──────────────────────────────────────────────────────────


class TestDevicesWhereisE2E:
    def test_json_last_known_position(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        client = MagicMock()
        client.get.return_value = {
            "history": [
                {"x": 1.0, "y": 1.0, "z": 1.0, "roomName": "Kitchen", "unixTs": 1},
                {"x": 2.5, "y": 3.0, "z": 0.9, "roomName": "Office", "unixTs": 42},
            ]
        }
        with patch("cli_anything.espresense.espresense_cli.make_client", return_value=client):
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "devices", "whereis", "d1"]
            )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out == {
            "device_id": "d1",
            "found": True,
            "room": "Office",
            "floor": None,
            "x": 2.5,
            "y": 3.0,
            "z": 0.9,
            "when": 42,
        }

    def test_never_seen_exits_1_but_still_emits_json(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        client = MagicMock()
        client.get.return_value = {"history": []}
        with patch("cli_anything.espresense.espresense_cli.make_client", return_value=client):
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "devices", "whereis", "ghost"]
            )
        assert result.exit_code == 1
        assert json.loads(result.output) == {"device_id": "ghost", "found": False}

    def test_human_output_names_the_room(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        client = MagicMock()
        client.get.return_value = {
            "history": [{"x": 2.5, "y": 3.0, "roomName": "Office", "unixTs": 42}]
        }
        with patch("cli_anything.espresense.espresense_cli.make_client", return_value=client):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "devices", "whereis", "d1"])
        assert result.exit_code == 0
        assert "Office" in result.output

    def test_empty_device_id_aborts(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        result = CliRunner().invoke(cli, ["--config", str(cfg), "devices", "whereis", "  "])
        assert result.exit_code == 1
        assert "non-empty" in result.output

    def test_help(self):
        result = CliRunner().invoke(cli, ["devices", "whereis", "--help"])
        assert result.exit_code == 0
        assert "history" in result.output


# ── devices occupancy ────────────────────────────────────────────────────────


class TestDevicesOccupancyE2E:
    DEVICE_ROWS = [
        {"id": "d1", "name": "Phone", "room": "Office", "floor": "Ground"},
        {"id": "d2", "name": "Watch", "room": "Office", "floor": "Ground"},
        {"id": "d3", "name": "Tag", "room": None, "floor": "Ground"},
    ]

    def test_json_groups_devices_by_room(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        client = MagicMock()
        client.get.return_value = self.DEVICE_ROWS
        with patch("cli_anything.espresense.espresense_cli.make_client", return_value=client):
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "devices", "occupancy"]
            )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["rooms"]["Office"] == [
            {"id": "d1", "name": "Phone"},
            {"id": "d2", "name": "Watch"},
        ]
        assert out["unplaced"] == [{"id": "d3", "name": "Tag"}]

    def test_floor_filter_is_passed_through(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        client = MagicMock()
        client.get.return_value = self.DEVICE_ROWS
        with patch("cli_anything.espresense.espresense_cli.make_client", return_value=client):
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "devices", "occupancy", "--floor", "ground"]
            )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert set(out["rooms"]) == {"Office"}

    def test_human_output_lists_room_and_occupants(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        client = MagicMock()
        client.get.return_value = self.DEVICE_ROWS
        with patch("cli_anything.espresense.espresense_cli.make_client", return_value=client):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "devices", "occupancy"])
        assert result.exit_code == 0
        assert "Office" in result.output
        assert "Phone" in result.output

    def test_help(self):
        result = CliRunner().invoke(cli, ["devices", "occupancy", "--help"])
        assert result.exit_code == 0


# ── mqtt distances ───────────────────────────────────────────────────────────


class TestMqttDistancesE2E:
    def test_requires_broker(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "distances"])
        assert result.exit_code == 1
        assert "no MQTT broker" in result.output

    def test_json_snapshot(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.core.telemetry.mqtt_core.watch",
            return_value=DIST_RECORDS,
        ) as mock_watch:
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "mqtt", "distances", "--duration", "3"]
            )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["topic_filter"] == "espresense/devices/+/+"
        assert out["duration"] == 3
        assert out["messages"] == 4
        assert out["devices"]["d1"]["hall"]["distance"] == 4.5
        assert out["nearest"]["d1"][0]["node"] == "kitchen"
        mock_watch.assert_called_once()

    def test_filters_reach_the_snapshot(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch("cli_anything.espresense.core.telemetry.mqtt_core.watch", return_value=[]):
            result = CliRunner().invoke(
                cli,
                [
                    "--config",
                    str(cfg),
                    "--json",
                    "mqtt",
                    "distances",
                    "--device",
                    "d1",
                    "--node",
                    "kitchen",
                    "--prefix",
                    "home",
                ],
            )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["topic_filter"] == "home/devices/d1/kitchen"

    def test_human_output_renders_distance_table(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.core.telemetry.mqtt_core.watch", return_value=DIST_RECORDS
        ):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "distances"])
        assert result.exit_code == 0
        assert "kitchen" in result.output
        assert "nearest" in result.output

    def test_help(self):
        result = CliRunner().invoke(cli, ["mqtt", "distances", "--help"])
        assert result.exit_code == 0


# ── mqtt node-status ─────────────────────────────────────────────────────────


class TestMqttNodeStatusE2E:
    def test_requires_broker(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "node-status"])
        assert result.exit_code == 1
        assert "no MQTT broker" in result.output

    def test_json_online_offline(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.core.telemetry.mqtt_core.watch",
            return_value=STATUS_RECORDS,
        ) as mock_watch:
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "mqtt", "node-status"]
            )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["online"] == ["kitchen"]
        assert out["offline"] == ["hall"]
        assert mock_watch.call_args[0][1] == "espresense/rooms/+/status"

    def test_human_output_lists_both_sides(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.core.telemetry.mqtt_core.watch", return_value=STATUS_RECORDS
        ):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "node-status"])
        assert result.exit_code == 0
        assert "online:" in result.output
        assert "kitchen" in result.output
        assert "hall" in result.output

    def test_help(self):
        result = CliRunner().invoke(cli, ["mqtt", "node-status", "--help"])
        assert result.exit_code == 0


class TestMqttTelemetryE2E:
    def test_requires_broker(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "telemetry"])
        assert result.exit_code == 1
        assert "no MQTT broker" in result.output

    def test_json_snapshot(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.core.telemetry.mqtt_core.watch",
            return_value=TELEM_RECORDS,
        ) as mock_watch:
            result = CliRunner().invoke(cli, ["--config", str(cfg), "--json", "mqtt", "telemetry"])
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["nodes_reporting"] == ["hall", "kitchen"]
        kitchen = out["nodes"]["kitchen"]
        assert kitchen["samples"] == 2
        assert kitchen["uptime"] == 3700  # max over the window
        assert kitchen["free_mem"] == 139000  # min over the window
        assert kitchen["latest"]["ip"] == "10.0.0.5"
        assert kitchen["latest"]["version"] == "1.0"  # `ver` normalised
        assert out["lowest_free_mem"] == {"node": "kitchen", "free_mem": 139000}
        assert out["topic_filter"] == "espresense/rooms/+/telemetry"
        assert mock_watch.call_args[0][1] == "espresense/rooms/+/telemetry"

    def test_node_filter_flows_to_snapshot(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.core.telemetry.mqtt_core.watch",
            return_value=TELEM_RECORDS,
        ):
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "mqtt", "telemetry", "--node", "hall"]
            )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["nodes_reporting"] == ["hall"]
        assert "kitchen" not in out["nodes"]

    def test_human_output_renders_health_table(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.core.telemetry.mqtt_core.watch",
            return_value=TELEM_RECORDS,
        ):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "telemetry"])
        assert result.exit_code == 0
        assert "kitchen" in result.output
        assert "139000" in result.output  # the min free_mem, worst case
        assert "10.0.0.5" in result.output

    def test_human_output_when_nothing_heard(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch("cli_anything.espresense.core.telemetry.mqtt_core.watch", return_value=[]):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "telemetry"])
        assert result.exit_code == 0
        assert "no node telemetry" in result.output

    def test_help(self):
        result = CliRunner().invoke(cli, ["mqtt", "telemetry", "--help"])
        assert result.exit_code == 0
        assert "telemetry" in result.output


# ── workflows: the new commands compose with the existing ones ───────────────


class TestPresenceWorkflow:
    """distances is the aggregated view of exactly what `mqtt watch` streams."""

    def test_distances_agrees_with_a_raw_watch_of_the_same_topic(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.core.mqtt.watch", return_value=DIST_RECORDS
        ) as mock_watch:
            snapshot = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "mqtt", "distances", "--duration", "1"]
            )
            firehose = CliRunner().invoke(
                cli,
                [
                    "--config",
                    str(cfg),
                    "--json",
                    "mqtt",
                    "watch",
                    "espresense/devices/+/+",
                    "--duration",
                    "1",
                ],
            )
        assert snapshot.exit_code == 0 and firehose.exit_code == 0
        assert mock_watch.call_count == 2
        # both commands subscribe to the same topic filter (positional vs kwarg)
        snapshot_filter = mock_watch.call_args_list[0].args[1]
        watched_filter = (
            mock_watch.call_args_list[1].kwargs.get("topic_filter")
            or mock_watch.call_args_list[1].args[1]
        )
        assert watched_filter == snapshot_filter
        snap = json.loads(snapshot.output)
        watched = json.loads(firehose.output)
        # every row in the snapshot comes from a message the firehose saw
        snapshot_topics = {f"{r.get('topic')}" for r in watched}
        for dev, nodes in snap["devices"].items():
            for node in nodes:
                assert f"espresense/rooms/{node}/devices/{dev}" in snapshot_topics

    def test_whereis_then_occupancy_for_one_device(self, tmp_path, monkeypatch):
        """The device's last-known room must be a room occupancy reports as occupied."""
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)

        def fake_get(path, params=None):
            if path.startswith("/api/history/"):
                return {"history": [{"x": 1.0, "y": 1.0, "roomName": "Office", "unixTs": 5}]}
            if path.startswith("/api/state/devices"):
                return [
                    {
                        "id": "d1",
                        "name": "Phone",
                        "room": {"name": "Office"},
                        "floor": {"name": "G"},
                    },
                    {"id": "d9", "name": "Tag", "room": None},
                ]
            raise AssertionError(f"unexpected path {path}")

        client = MagicMock()
        client.get.side_effect = fake_get
        with patch("cli_anything.espresense.espresense_cli.make_client", return_value=client):
            where = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "devices", "whereis", "d1"]
            )
            occ = CliRunner().invoke(cli, ["--config", str(cfg), "--json", "devices", "occupancy"])
        assert where.exit_code == 0 and occ.exit_code == 0
        room = json.loads(where.output)["room"]
        assert room in json.loads(occ.output)["rooms"]


# ── mqtt sightings ───────────────────────────────────────────────────────────


class TestMqttSightingsE2E:
    def test_requires_broker(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "sightings"])
        assert result.exit_code == 1
        assert "no MQTT broker" in result.output

    def test_json_snapshot(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.core.telemetry.mqtt_core.watch",
            return_value=SIGHTING_RECORDS,
        ) as mock_watch:
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "mqtt", "sightings", "--duration", "3"]
            )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["topic_filter"] == "espresense/devices/+/+"
        assert out["duration"] == 3
        assert out["messages"] == 3  # the bare-number /distance payload is not a sighting
        kitchen = out["devices"]["d1"]["kitchen"]
        assert kitchen["samples"] == 2
        assert kitchen["latest"]["rssi"] == -58
        # latest is the record as published — the second sighting had no name
        assert kitchen["latest"] == {"rssi": -58, "distance": 4.5}
        assert kitchen["min_rssi"] == -61
        assert out["strongest"]["d1"] == "kitchen"
        assert out["closest"]["d1"] == "hall"
        mock_watch.assert_called_once()

    def test_filters_reach_the_snapshot(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch("cli_anything.espresense.core.telemetry.mqtt_core.watch", return_value=[]):
            result = CliRunner().invoke(
                cli,
                [
                    "--config",
                    str(cfg),
                    "--json",
                    "mqtt",
                    "sightings",
                    "--device",
                    "d1",
                    "--room",
                    "kitchen",
                    "--prefix",
                    "home",
                ],
            )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["topic_filter"] == "home/devices/d1/kitchen"
        assert out["devices"] == {}

    def test_human_output_renders_the_signal_table(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.core.telemetry.mqtt_core.watch",
            return_value=SIGHTING_RECORDS,
        ):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "sightings"])
        assert result.exit_code == 0
        assert "kitchen" in result.output
        assert "strongest" in result.output
        assert "True" in result.output

    def test_human_output_when_nothing_heard(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch("cli_anything.espresense.core.telemetry.mqtt_core.watch", return_value=[]):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "sightings"])
        assert result.exit_code == 0
        assert "no device sightings heard in the window" in result.output

    def test_help(self):
        result = CliRunner().invoke(cli, ["mqtt", "sightings", "--help"])
        assert result.exit_code == 0
        assert "rssi" in result.output.lower()


class TestSightingsWorkflow:
    """sightings and distances listen on the same topic but answer different
    questions: distance rows carry the metres, sighting rows carry the signal
    picture (rssi/exp_rssi) behind them."""

    def test_sightings_and_distances_agree_on_rooms(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.core.telemetry.mqtt_core.watch",
            return_value=SIGHTING_RECORDS,
        ):
            sight = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "mqtt", "sightings", "--duration", "1"]
            )
            dist = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "mqtt", "distances", "--duration", "1"]
            )
        assert sight.exit_code == 0 and dist.exit_code == 0
        sight_out = json.loads(sight.output)
        dist_out = json.loads(dist.output)
        # same device, same rooms — the two views share the topic family
        assert list(sight_out["devices"]) == list(dist_out["devices"])
        assert list(sight_out["devices"]["d1"]) == list(dist_out["devices"]["d1"])
        # distances only understands a numeric `distance` field — the second
        # sighting's string-valued one is invisible to it; sightings coerces
        # the same payload and keeps the rssi the distance view drops
        assert dist_out["devices"]["d1"]["kitchen"]["samples"] == 1
        assert sight_out["devices"]["d1"]["kitchen"]["samples"] == 2
        assert sight_out["devices"]["d1"]["kitchen"]["latest"]["rssi"] == -58
        assert "rssi" not in dist_out["devices"]["d1"]["kitchen"]

    def test_human_table_covers_every_device_in_the_json_snapshot(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.core.telemetry.mqtt_core.watch",
            return_value=SIGHTING_RECORDS,
        ):
            res = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "sightings"])
            snap = CliRunner().invoke(cli, ["--config", str(cfg), "--json", "mqtt", "sightings"])
        assert res.exit_code == 0 and snap.exit_code == 0
        for dev in json.loads(snap.output)["devices"]:
            assert dev in res.output


# ── history trail ────────────────────────────────────────────────────────────


class TestHistoryTrailE2E:
    ROWS = [
        {"x": 1.0, "y": 1.0, "roomName": "Kitchen", "unixTs": 1},
        {"x": 1.2, "y": 1.1, "roomName": "Kitchen", "unixTs": 2},
        {"x": 2.5, "y": 3.0, "roomName": "Office", "unixTs": 7},
    ]

    def _client(self):
        client = MagicMock()
        client.get.return_value = {"history": self.ROWS}
        return client

    def test_json_movement_summary(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.espresense_cli.make_client",
            return_value=self._client(),
        ):
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "history", "trail", "d1"]
            )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["device_id"] == "d1"
        assert out["points"] == 3
        assert out["first_seen"] == 1
        assert out["last_seen"] == 7
        assert out["rooms_visited"] == ["Kitchen", "Office"]
        assert out["segments"] == [
            {"room": "Kitchen", "points": 2, "first_seen": 1, "last_seen": 2},
            {"room": "Office", "points": 1, "first_seen": 7, "last_seen": 7},
        ]

    def test_human_output_is_summary_plus_segment_table(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.espresense_cli.make_client",
            return_value=self._client(),
        ):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "history", "trail", "d1"])
        assert result.exit_code == 0
        assert "Kitchen, Office" in result.output
        assert "Kitchen" in result.output and "Office" in result.output

    def test_limit_is_applied_before_folding(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.espresense_cli.make_client",
            return_value=self._client(),
        ):
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "history", "trail", "d1", "--limit", "1"]
            )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["points"] == 1
        assert out["rooms_visited"] == ["Office"]

    def test_never_seen_still_emits_empty_summary(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        client = MagicMock()
        client.get.return_value = {"history": []}
        with patch("cli_anything.espresense.espresense_cli.make_client", return_value=client):
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "history", "trail", "ghost"]
            )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["points"] == 0
        assert out["segments"] == []

    def test_help(self):
        result = CliRunner().invoke(cli, ["history", "trail", "--help"])
        assert result.exit_code == 0
        assert "Summarise where a device has been" in result.output


class TestHistoryWorkflow:
    """`history get` is the firehose; `history trail` is its readable fold —
    the two must agree on the same transport call."""

    def test_trail_segments_are_consistent_with_raw_rows(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        client = MagicMock()
        client.get.return_value = {
            "history": [
                {"roomName": "Kitchen", "unixTs": 1},
                {"roomName": "Office", "unixTs": 2},
                {"roomName": "Office", "unixTs": 3},
                {"roomName": "Kitchen", "unixTs": 4},
            ]
        }
        with patch("cli_anything.espresense.espresense_cli.make_client", return_value=client):
            raw = CliRunner().invoke(cli, ["--config", str(cfg), "--json", "history", "get", "d1"])
            trail = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "history", "trail", "d1"]
            )
        assert raw.exit_code == 0 and trail.exit_code == 0
        rows = json.loads(raw.output)
        out = json.loads(trail.output)
        # both commands hit the same endpoint with the same device
        assert all(call.args[0] == "/api/history/d1" for call in client.get.call_args_list)
        assert out["points"] == len(rows)
        # folding the raw rows by hand must give the same segments
        segments = []
        for row in rows:
            if not segments or segments[-1]["room"] != row["roomName"]:
                segments.append(
                    {
                        "room": row["roomName"],
                        "points": 1,
                        "first_seen": row["unixTs"],
                        "last_seen": row["unixTs"],
                    }
                )
            else:
                segments[-1]["points"] += 1
                segments[-1]["last_seen"] = row["unixTs"]
        assert out["segments"] == segments


class TestNodeHealthWorkflow:
    """`mqtt telemetry` and `mqtt node-status` describe the same fleet.

    Both subscribe to the `<prefix>/rooms/<node>/…` topic family, so the set
    of nodes each command hears must agree — an operator cross-checking a
    flapping node should never get two different stories from the broker.
    """

    def test_telemetry_and_status_see_the_same_nodes(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.core.telemetry.mqtt_core.watch",
            return_value=TELEM_RECORDS,
        ):
            telem = CliRunner().invoke(cli, ["--config", str(cfg), "--json", "mqtt", "telemetry"])
        with patch(
            "cli_anything.espresense.core.telemetry.mqtt_core.watch",
            return_value=[
                {"topic": "espresense/rooms/kitchen/status", "payload": "online", "ts": 1},
                {"topic": "espresense/rooms/hall/status", "payload": "online", "ts": 1},
            ],
        ):
            status = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "mqtt", "node-status"]
            )
        assert telem.exit_code == 0 and status.exit_code == 0
        telem_nodes = set(json.loads(telem.output)["nodes_reporting"])
        status_nodes = set(json.loads(status.output)["online"])
        assert telem_nodes == status_nodes == {"kitchen", "hall"}

    def test_telemetry_rows_agree_with_the_json_snapshot(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.core.telemetry.mqtt_core.watch",
            return_value=TELEM_RECORDS,
        ):
            as_json = CliRunner().invoke(cli, ["--config", str(cfg), "--json", "mqtt", "telemetry"])
            as_table = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "telemetry"])
        assert as_json.exit_code == 0 and as_table.exit_code == 0
        out = json.loads(as_json.output)
        # every node in the JSON snapshot appears in the human table, and the
        # worst-case free_mem shown is the min the aggregation computed
        for node, entry in out["nodes"].items():
            assert node in as_table.output
            if entry.get("free_mem") is not None:
                assert str(entry["free_mem"]) in as_table.output


class TestHistoryHeatmapE2E:
    """`history heatmap` — room usage across many devices (v0.8.0 refine)."""

    ROWS = {
        "d1": [
            {"x": 1.0, "y": 1.0, "roomName": "Kitchen", "unixTs": 1},
            {"x": 1.2, "y": 1.1, "roomName": "Kitchen", "unixTs": 3},
            {"x": 2.5, "y": 3.0, "roomName": "Office", "unixTs": 7},
        ],
        "d2": [
            {"x": 2.0, "y": 2.0, "roomName": "Office", "unixTs": 10},
            {"x": 2.1, "y": 2.0, "roomName": "Office", "unixTs": 14},
        ],
    }

    def _client(self):
        client = MagicMock()

        def fake_get(path, params=None, **kw):
            if path == "/api/state/devices":
                return [{"id": "d1", "name": "Jon Phone"}, {"id": "d2", "name": "Watch"}]
            if path.startswith("/api/history/"):
                return {"history": self.ROWS[path.rsplit("/", 1)[-1]]}
            raise AssertionError(f"unexpected path {path}")

        client.get.side_effect = fake_get
        return client

    def _run(self, tmp_path, monkeypatch, *args):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.espresense_cli.make_client",
            return_value=self._client(),
        ):
            return CliRunner().invoke(cli, ["--config", str(cfg), *args])

    def test_json_aggregates_all_tracked_devices(self, tmp_path, monkeypatch):
        result = self._run(tmp_path, monkeypatch, "--json", "history", "heatmap")
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["device_count"] == 2
        assert out["devices_queried"] == 2
        assert out["points"] == 5
        assert out["visits"] == 3
        assert out["seconds"] == 6.0  # kitchen 1-3 (2) + office 7-7 (0) + office 10-14 (4)
        rooms = {r["room"]: r for r in out["rooms"]}
        assert rooms["Kitchen"]["points"] == 2
        assert rooms["Kitchen"]["visits"] == 1
        assert rooms["Office"]["devices"] == ["d1", "d2"]
        # most-used room first
        assert out["rooms"][0]["room"] == "Office"

    def test_fetches_every_tracked_device_by_default(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        client = self._client()
        with patch("cli_anything.espresense.espresense_cli.make_client", return_value=client):
            CliRunner().invoke(cli, ["--config", str(cfg), "--json", "history", "heatmap"])
        paths = [c.args[0] for c in client.get.call_args_list]
        assert "/api/state/devices" in paths
        assert "/api/history/d1" in paths and "/api/history/d2" in paths

    def test_device_filter_skips_the_discovery_call(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        client = self._client()
        with patch("cli_anything.espresense.espresense_cli.make_client", return_value=client):
            result = CliRunner().invoke(
                cli,
                [
                    "--config",
                    str(cfg),
                    "--json",
                    "history",
                    "heatmap",
                    "--device",
                    "d2",
                ],
            )
        assert result.exit_code == 0
        paths = [c.args[0] for c in client.get.call_args_list]
        assert "/api/state/devices" not in paths
        assert "/api/history/d1" not in paths
        out = json.loads(result.output)
        assert out["device_count"] == 1
        assert out["devices_queried"] == 1
        assert [r["room"] for r in out["rooms"]] == ["Office"]

    def test_limit_is_applied_per_device(self, tmp_path, monkeypatch):
        result = self._run(tmp_path, monkeypatch, "--json", "history", "heatmap", "--limit", "1")
        assert result.exit_code == 0
        out = json.loads(result.output)
        # only each device's last point survives the fold
        assert out["points"] == 2
        assert [r["room"] for r in out["rooms"]] == ["Office"]

    def test_empty_history_renders_the_no_data_line(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        client = MagicMock()
        client.get.side_effect = lambda path, params=None, **kw: (
            [{"id": "d1"}] if path == "/api/state/devices" else {"history": []}
        )
        with patch("cli_anything.espresense.espresense_cli.make_client", return_value=client):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "history", "heatmap"])
        assert result.exit_code == 0
        assert "no room history" in result.output

    def test_human_output_is_a_usage_table(self, tmp_path, monkeypatch):
        result = self._run(tmp_path, monkeypatch, "history", "heatmap")
        assert result.exit_code == 0
        assert "devices: 2 (of 2 queried)" in result.output
        assert "Office" in result.output and "Kitchen" in result.output
        assert "visits" in result.output  # header


class TestRoomUsageWorkflow:
    """`history trail` (one device) and `history heatmap` (the fleet) agree.

    Both fold the same /api/history/<id> rows with the same segment rules, so
    the rooms a per-device trail reports must be a subset of what the heatmap
    attributes to that same device — an agent triangulating "which room does
    this phone actually live in" must never get two different stories.
    """

    ROWS = {
        "d1": [
            {"roomName": "Kitchen", "unixTs": 1},
            {"roomName": "Kitchen", "unixTs": 4},
            {"roomName": "Office", "unixTs": 6},
            {"roomName": "Kitchen", "unixTs": 9},
        ],
        "d2": [{"roomName": "Office", "unixTs": 2}, {"roomName": "Office", "unixTs": 5}],
    }

    def test_trail_rooms_are_attributed_to_the_device_in_the_heatmap(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        client = MagicMock()

        def fake_get(path, params=None, **kw):
            if path == "/api/state/devices":
                return [{"id": "d1"}, {"id": "d2"}]
            return {"history": self.ROWS[path.rsplit("/", 1)[-1]]}

        client.get.side_effect = fake_get
        with patch("cli_anything.espresense.espresense_cli.make_client", return_value=client):
            trail = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "history", "trail", "d1"]
            )
            heat = CliRunner().invoke(cli, ["--config", str(cfg), "--json", "history", "heatmap"])

        assert trail.exit_code == 0 and heat.exit_code == 0
        trail_out = json.loads(trail.output)
        heat_out = json.loads(heat.output)
        trail_rooms = set(trail_out["rooms_visited"])
        by_room = {r["room"]: r for r in heat_out["rooms"]}
        assert trail_rooms <= set(by_room)
        assert "d1" in by_room["Kitchen"]["devices"]
        assert "d1" in by_room["Office"]["devices"]
        # visit counts agree: d1 enters Kitchen twice
        assert by_room["Kitchen"]["visits"] == 2
        assert by_room["Office"]["visits"] == 2  # d1 once + d2 once


# ── config diff (v0.9.0) ─────────────────────────────────────────────────────

CONFIG_YAML_A = """\
timeout: 30
mqtt:
  url: mqtt://broker:1883
  password: hunter2
floors:
  - id: ground
    name: Ground Floor
    rooms:
      - name: Kitchen
        points: [[0,0],[4,0],[4,4],[0,4]]
"""

CONFIG_YAML_B = """\
timeout: 45
mqtt:
  url: mqtt://broker:1883
  password: hunter2
floors:
  - id: ground
    name: Ground Floor
    rooms:
      - name: Kitchen
        points: [[0,0],[4,0],[4,4],[0,4]]
      - name: Hall
        points: [[4,0],[8,0],[8,4],[4,4]]
"""


class TestConfigDiffE2E:
    """`config diff` — did the companion actually pick up the deployed config?"""

    def _run(self, tmp_path, monkeypatch, args, parsed, client=None, source_kind="k8s"):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        mock_source = MagicMock()
        mock_source.fetch.return_value = ("raw", parsed)
        mock_source.describe.return_value = f"{source_kind}://deployed/config.yaml"
        needs_client = "--against" not in args and client is not None
        with patch(
            "cli_anything.espresense.espresense_cli.make_config_source",
            return_value=mock_source,
        ):
            if needs_client:
                with patch(
                    "cli_anything.espresense.espresense_cli.make_client", return_value=client
                ):
                    return CliRunner().invoke(cli, ["--config", str(cfg), *args])
            return CliRunner().invoke(cli, ["--config", str(cfg), *args])

    def test_json_identical_when_companion_runs_the_deployed_config(self, tmp_path, monkeypatch):
        parsed = {"timeout": 30, "floors": [{"id": "ground"}]}
        client = MagicMock()
        client.get.return_value = parsed
        result = self._run(tmp_path, monkeypatch, ["--json", "config", "diff"], parsed, client)
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["identical"] is True
        assert out["difference_count"] == 0
        assert out["differences"] == []
        assert "left" in out and "right" in out

    def test_json_reports_drift_and_exits_1(self, tmp_path, monkeypatch):
        running = {"timeout": 30}
        deployed = {"timeout": 45, "locators": {"nelder_mead": {"enabled": True}}}
        client = MagicMock()
        client.get.return_value = running
        result = self._run(tmp_path, monkeypatch, ["--json", "config", "diff"], deployed, client)
        assert result.exit_code == 1  # drift is gate-able, like `rooms overlaps`
        out = json.loads(result.output)
        assert out["identical"] is False
        assert out["difference_count"] == 2
        paths = {d["path"]: d["kind"] for d in out["differences"]}
        assert paths == {"timeout": "changed", "locators": "added"}

    def test_json_push_without_restart_is_detected_as_added(self, tmp_path, monkeypatch):
        # the exact gotcha: config.yaml gained a room but the companion was
        # never restarted, so its running view still lacks it
        running = {"floors": [{"id": "ground", "rooms": [{"name": "Kitchen"}]}]}
        deployed = {
            "floors": [
                {"id": "ground", "rooms": [{"name": "Kitchen"}, {"name": "Hall"}]},
            ]
        }
        client = MagicMock()
        client.get.return_value = running
        result = self._run(tmp_path, monkeypatch, ["--json", "config", "diff"], deployed, client)
        out = json.loads(result.output)
        assert out["differences"] == [
            {
                "path": "floors[0].rooms[1]",
                "kind": "added",
                "old": None,
                "new": {"name": "Hall"},
            }
        ]

    def test_secrets_are_redacted_in_json_output(self, tmp_path, monkeypatch):
        running = {"mqtt": {"password": "hunter2"}}
        deployed = {"mqtt": {"password": "newpass"}}
        client = MagicMock()
        client.get.return_value = running
        result = self._run(tmp_path, monkeypatch, ["--json", "config", "diff"], deployed, client)
        out = json.loads(result.output)
        diff = out["differences"][0]
        assert diff["path"] == "mqtt.password"
        assert diff["old"] == "***" and diff["new"] == "***"

    def test_human_output_lists_differences(self, tmp_path, monkeypatch):
        client = MagicMock()
        client.get.return_value = {"timeout": 30}
        result = self._run(tmp_path, monkeypatch, ["config", "diff"], {"timeout": 45}, client)
        assert result.exit_code == 1
        assert "left:" in result.output and "right:" in result.output
        assert "~ timeout: 30 -> 45" in result.output
        assert "1 difference(s)" in result.output

    def test_human_output_identical_message(self, tmp_path, monkeypatch):
        parsed = {"timeout": 30}
        client = MagicMock()
        client.get.return_value = parsed
        result = self._run(tmp_path, monkeypatch, ["config", "diff"], parsed, client)
        assert result.exit_code == 0
        assert "no differences" in result.output

    def test_offline_two_file_comparison_needs_no_companion(self, tmp_path, monkeypatch):
        a = tmp_path / "draft.yaml"
        b = tmp_path / "deployed.yaml"
        a.write_text(CONFIG_YAML_A)
        b.write_text(CONFIG_YAML_B)
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        mock_source = MagicMock()
        mock_source.fetch.return_value = ("raw", yaml_io.load(CONFIG_YAML_B))
        mock_source.describe.return_value = f"file://{b}"
        with patch(
            "cli_anything.espresense.espresense_cli.make_config_source",
            return_value=mock_source,
        ):
            result = CliRunner().invoke(
                cli,
                ["--config", str(cfg), "--json", "config", "diff", "--against", str(a)],
            )
        assert result.exit_code == 1
        out = json.loads(result.output)
        assert out["left"] == f"file://{a}"
        paths = {d["path"]: d["kind"] for d in out["differences"]}
        assert paths == {
            "timeout": "changed",
            "floors[0].rooms[1]": "added",
        }

    def test_companion_unreachable_fails_cleanly(self, tmp_path, monkeypatch):
        from cli_anything.espresense.utils.companion_client import CompanionError

        client = MagicMock()
        client.get.side_effect = CompanionError("connection refused")
        result = self._run(tmp_path, monkeypatch, ["config", "diff"], {"timeout": 1}, client)
        assert result.exit_code == 1
        assert "cannot read the companion's running config" in result.output
        assert "Traceback" not in result.output

    def test_help_works(self):
        result = CliRunner().invoke(cli, ["config", "diff", "--help"])
        assert result.exit_code == 0
        assert "--against" in result.output


class TestConfigDiffWorkflow:
    """`config diff` closes the push → verify loop.

    An agent that pushes config.yaml must be able to prove the companion
    picked it up: after a push with --restart the running view matches, and
    after a push WITHOUT --restart it does not. Both stories must come from
    the same command, and the drift report must agree with what `companion
    config-get` shows.
    """

    NEW = {"timeout": 45, "rooms": [{"name": "Kitchen"}]}

    def _invoke(self, tmp_path, monkeypatch, running, deployed, extra=()):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        mock_source = MagicMock()
        mock_source.fetch.return_value = ("raw", deployed)
        mock_source.describe.return_value = "k8s://espresense/companion/config.yaml"
        client = MagicMock()
        client.get.return_value = running
        with (
            patch(
                "cli_anything.espresense.espresense_cli.make_config_source",
                return_value=mock_source,
            ),
            patch("cli_anything.espresense.espresense_cli.make_client", return_value=client),
        ):
            return CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "config", "diff", *extra]
            )

    def test_after_push_with_restart_the_views_match(self, tmp_path, monkeypatch):
        result = self._invoke(tmp_path, monkeypatch, self.NEW, self.NEW)
        assert result.exit_code == 0
        assert json.loads(result.output)["identical"] is True

    def test_after_push_without_restart_drift_is_reported(self, tmp_path, monkeypatch):
        result = self._invoke(tmp_path, monkeypatch, {"timeout": 30}, self.NEW)
        assert result.exit_code == 1
        out = json.loads(result.output)
        assert out["identical"] is False
        assert {d["path"] for d in out["differences"]} == {"timeout", "rooms"}

    def test_companion_config_get_tells_the_same_story_as_the_diff(self, tmp_path, monkeypatch):
        """The diff's left side IS `companion config-get`'s payload."""
        running = {"timeout": 30}
        deployed = {"timeout": 45}
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        client = MagicMock()
        client.get.return_value = running
        mock_source = MagicMock()
        mock_source.fetch.return_value = ("raw", deployed)
        mock_source.describe.return_value = "k8s://espresense/companion/config.yaml"
        with (
            patch("cli_anything.espresense.espresense_cli.make_client", return_value=client),
            patch(
                "cli_anything.espresense.espresense_cli.make_config_source",
                return_value=mock_source,
            ),
        ):
            diff = CliRunner().invoke(cli, ["--config", str(cfg), "--json", "config", "diff"])
            config_get = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "companion", "config-get"]
            )
        assert diff.exit_code == 1
        assert config_get.exit_code == 0
        assert json.loads(config_get.output) == running
        assert json.loads(diff.output)["differences"][0]["old"] == running["timeout"]


# ── node calibrate (v0.10.0) ─────────────────────────────────────────────────


class TestNodeCalibrateE2E:
    def _invoke(self, ctx_node, args):
        runner = CliRunner()
        with ctx_node as mock_node:
            return mock_node, runner.invoke(cli, args)

    def test_json_output_parses_and_hits_the_firmware_endpoint(self, tmp_path):
        from cli_anything.espresense import espresense_cli as cli_mod

        cfg = _cfg(tmp_path)
        mock_node = MagicMock()
        mock_node.calibrate.return_value = {"rssi@1m": -58}
        with patch.object(cli_mod, "_node_client", return_value=mock_node):
            result = CliRunner().invoke(
                cli,
                [
                    "--config",
                    str(cfg),
                    "--json",
                    "node",
                    "calibrate",
                    "10.0.0.5",
                    "apple:1005:9-12",
                    "1.4",
                ],
            )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["host"] == "10.0.0.5"
        assert out["name"] == "apple:1005:9-12"
        assert out["distance"] == 1.4
        assert out["result"] == {"rssi@1m": -58}
        mock_node.calibrate.assert_called_once_with("apple:1005:9-12", 1.4)

    def test_non_positive_distance_aborts_without_touching_the_node(self, tmp_path):
        from cli_anything.espresense import espresense_cli as cli_mod

        cfg = _cfg(tmp_path)
        mock_node = MagicMock()
        with patch.object(cli_mod, "_node_client", return_value=mock_node):
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "node", "calibrate", "10.0.0.5", "phone", "0"]
            )
        assert result.exit_code == 1
        assert "distance must be > 0" in result.output
        mock_node.calibrate.assert_not_called()

    def test_node_error_aborts_with_message_not_traceback(self, tmp_path):
        from cli_anything.espresense import espresense_cli as cli_mod
        from cli_anything.espresense.core.node_direct import NodeError

        cfg = _cfg(tmp_path)
        mock_node = MagicMock()
        mock_node.calibrate.side_effect = NodeError("GET /calibrate -> 500: boom")
        with patch.object(cli_mod, "_node_client", return_value=mock_node):
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "node", "calibrate", "10.0.0.5", "phone", "2.0"]
            )
        assert result.exit_code == 1
        assert "GET /calibrate -> 500" in result.output
        assert not isinstance(result.exception, TypeError)  # clean abort, not a crash

    def test_help_is_available(self, tmp_path):
        ctx = _cfg(tmp_path)
        result = CliRunner().invoke(cli, ["--config", str(ctx), "node", "calibrate", "--help"])
        assert result.exit_code == 0
        assert "DISTANCE" in result.output
        assert "rssi@1m" in result.output


class TestCalibrationComputeE2E:
    def test_json_output_has_the_config_value(self, tmp_path):
        import math

        cfg = _cfg(tmp_path)
        result = CliRunner().invoke(
            cli, ["--config", str(cfg), "--json", "calibration", "compute", "-76.5", "1.4"]
        )
        assert result.exit_code == 0
        out = json.loads(result.output)
        exact = -76.5 + 20 * math.log10(1.4)
        assert out["rssi_measured"] == -76.5
        assert out["distance"] == 1.4
        assert out["absorption"] == 2.0
        assert abs(out["exact"] - round(exact, 2)) < 1e-9
        assert out["rssi_at_1m"] == round(exact)

    def test_negative_rssi_positional_is_accepted(self, tmp_path):
        # the whole calibration surface takes signed numbers as positionals;
        # COORD_SETTINGS must keep click from eating '-76.5' as an option
        cfg = _cfg(tmp_path)
        result = CliRunner().invoke(
            cli, ["--config", str(cfg), "calibration", "compute", "-76.5", "1.4"]
        )
        assert result.exit_code == 0
        assert "rssi_at_1m" in result.output

    def test_custom_absorption_is_visible_in_json(self, tmp_path):
        import math

        cfg = _cfg(tmp_path)
        result = CliRunner().invoke(
            cli,
            [
                "--config",
                str(cfg),
                "--json",
                "calibration",
                "compute",
                "-76.5",
                "1.4",
                "--absorption",
                "2.2",
            ],
        )
        out = json.loads(result.output)
        assert out["absorption"] == 2.2
        assert out["rssi_at_1m"] == round(-76.5 + 22 * math.log10(1.4))

    def test_zero_distance_aborts(self, tmp_path):
        cfg = _cfg(tmp_path)
        result = CliRunner().invoke(
            cli, ["--config", str(cfg), "calibration", "compute", "-76.5", "0"]
        )
        assert result.exit_code == 1
        assert "distance must be > 0" in result.output

    def test_help_is_available(self, tmp_path):
        cfg = _cfg(tmp_path)
        result = CliRunner().invoke(cli, ["--config", str(cfg), "calibration", "compute", "--help"])
        assert result.exit_code == 0
        assert "--absorption" in result.output


class TestCalibrationWorkflow:
    """Measure → calibrate → persist: the three commands must line up.

    `node calibrate` (firmware endpoint) and `calibration compute` (pure
    formula) are two ways to the same number; both feed the same durable
    sink, `node config-set --rssi-at-1m`. The workflow pins that the value
    `compute` emits is exactly what you'd pass to `node config-set`.
    """

    def test_compute_value_feeds_node_config_set(self, tmp_path):
        from cli_anything.espresense import espresense_cli as cli_mod

        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        mock_node = MagicMock()
        mock_node.calibrate.return_value = {"rssi@1m": -73}
        with patch.object(cli_mod, "_node_client", return_value=mock_node):
            cal = CliRunner().invoke(
                cli,
                [
                    "--config",
                    str(cfg),
                    "--json",
                    "node",
                    "calibrate",
                    "10.0.0.5",
                    "apple:1005:9-12",
                    "1.4",
                ],
            )
            assert cal.exit_code == 0
            firmware_value = json.loads(cal.output)["result"]["rssi@1m"]

            computed = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "calibration", "compute", "-76.7", "1.4"]
            )
            assert computed.exit_code == 0
            rssi_at_1m = json.loads(computed.output)["rssi_at_1m"]

            persisted = CliRunner().invoke(
                cli,
                [
                    "--config",
                    str(cfg),
                    "node",
                    "config-set",
                    "10.0.0.5",
                    "apple:1005:9-12",
                    "--rssi-at-1m",
                    str(rssi_at_1m),
                ],
            )
        assert persisted.exit_code == 0
        mock_node.upsert_device_config.assert_called_once_with(
            "apple:1005:9-12", alias=None, name=None, rssi_at_1m=rssi_at_1m
        )
        # identity at 1 m: computing from a -73 reading at exactly 1 m rounds to -73
        one_metre = CliRunner().invoke(
            cli,
            ["--config", str(cfg), "--json", "calibration", "compute", str(firmware_value), "1"],
        )
        assert json.loads(one_metre.output)["rssi_at_1m"] == firmware_value


class TestNodeUpdateE2E:
    """`node update HOST FILE` — the firmware HTTPUpdateServer OTA upload."""

    def _make_fw(self, tmp_path, name="espresense.factory.bin"):
        path = tmp_path / name
        path.write_bytes(b"\xe9" + b"\x00" * 15)
        return str(path)

    def test_json_output_and_the_core_call(self, tmp_path):
        from cli_anything.espresense import espresense_cli as cli_mod

        cfg = _cfg(tmp_path)
        fw = self._make_fw(tmp_path)
        mock_node = MagicMock()
        mock_node.ota_update.return_value = {
            "status": 200,
            "body": "OK",
            "bytes": 16,
            "filename": "espresense.factory.bin",
        }
        with patch.object(cli_mod, "_node_client", return_value=mock_node):
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "node", "update", "10.0.0.5", fw]
            )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["host"] == "10.0.0.5"
        assert out["file"] == "espresense.factory.bin"
        assert out["bytes"] == 16
        assert out["status"] == 200
        assert out["body"] == "OK"
        assert out["update_started"] is True
        mock_node.ota_update.assert_called_once_with(fw, timeout=None)

    def test_human_output_mentions_reboot(self, tmp_path):
        from cli_anything.espresense import espresense_cli as cli_mod

        cfg = _cfg(tmp_path)
        fw = self._make_fw(tmp_path)
        mock_node = MagicMock()
        mock_node.ota_update.return_value = {
            "status": 200,
            "body": "OK",
            "bytes": 16,
            "filename": "f.bin",
        }
        with patch.object(cli_mod, "_node_client", return_value=mock_node):
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "node", "update", "10.0.0.5", fw]
            )
        assert result.exit_code == 0
        assert "reboot" in result.output

    def test_timeout_flag_reaches_the_core_call(self, tmp_path):
        from cli_anything.espresense import espresense_cli as cli_mod

        cfg = _cfg(tmp_path)
        fw = self._make_fw(tmp_path)
        mock_node = MagicMock()
        mock_node.ota_update.return_value = {
            "status": 200,
            "body": "OK",
            "bytes": 16,
            "filename": "f.bin",
        }
        with patch.object(cli_mod, "_node_client", return_value=mock_node):
            result = CliRunner().invoke(
                cli,
                [
                    "--config",
                    str(cfg),
                    "--json",
                    "node",
                    "update",
                    "10.0.0.5",
                    fw,
                    "--timeout",
                    "600",
                ],
            )
        assert result.exit_code == 0
        mock_node.ota_update.assert_called_once_with(fw, timeout=600)

    def test_missing_firmware_file_is_a_usage_error(self, tmp_path):
        from cli_anything.espresense import espresense_cli as cli_mod

        cfg = _cfg(tmp_path)
        mock_node = MagicMock()
        with patch.object(cli_mod, "_node_client", return_value=mock_node):
            result = CliRunner().invoke(
                cli,
                ["--config", str(cfg), "node", "update", "10.0.0.5", str(tmp_path / "no.bin")],
            )
        assert result.exit_code == 2
        mock_node.ota_update.assert_not_called()

    def test_node_error_aborts_with_message_not_traceback(self, tmp_path):
        from cli_anything.espresense import espresense_cli as cli_mod
        from cli_anything.espresense.core.node_direct import NodeError

        cfg = _cfg(tmp_path)
        fw = self._make_fw(tmp_path)
        mock_node = MagicMock()
        mock_node.ota_update.side_effect = NodeError("POST /update -> 500: Not Enough Space")
        with patch.object(cli_mod, "_node_client", return_value=mock_node):
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "node", "update", "10.0.0.5", fw]
            )
        assert result.exit_code == 1
        assert "POST /update -> 500" in result.output
        assert "Not Enough Space" in result.output
        assert not isinstance(result.exception, TypeError)

    def test_help_names_the_ota_flow_and_the_companion_twin(self, tmp_path):
        cfg = _cfg(tmp_path)
        result = CliRunner().invoke(cli, ["--config", str(cfg), "node", "update", "--help"])
        assert result.exit_code == 0
        assert "update" in result.output
        assert "OTA" in result.output
        assert "nodes update-firmware" in result.output


class TestNodeUpdateWorkflow:
    """Push the image → the node comes back running it: the two-step loop.

    The HTTPUpdateServer flashes and reboots on its own; the follow-up is
    `node info`, which reads the version the node now reports. The workflow
    pins that both steps go to the same endpoint set (OTA first, then the
    status read) — you must NOT touch the node between upload and boot.
    """

    def test_update_then_info_reports_the_new_firmware(self, tmp_path):
        from cli_anything.espresense import espresense_cli as cli_mod

        cfg = _cfg(tmp_path)
        fw = str(tmp_path / "espresense.factory.bin")
        with open(fw, "wb") as fh:
            fh.write(b"\xe9" + b"\x00" * 15)
        mock_node = MagicMock()
        mock_node.ota_update.return_value = {
            "status": 200,
            "body": "OK",
            "bytes": 16,
            "filename": "espresense.factory.bin",
        }
        mock_node.info.return_value = {
            "mode": "WiFi",
            "version": "1.2.3",
            "room": "Office",
        }
        with patch.object(cli_mod, "_node_client", return_value=mock_node):
            up = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "node", "update", "10.0.0.5", fw]
            )
            assert up.exit_code == 0
            assert json.loads(up.output)["update_started"] is True

            back = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "node", "info", "10.0.0.5"]
            )
        assert back.exit_code == 0
        assert json.loads(back.output)["version"] == "1.2.3"
        methods = [name for name, _args, _kw in mock_node.mock_calls]
        assert methods[0] == "ota_update"
        assert methods[1] == "info"


# ── mqtt settings / mqtt get (v0.11.0) ──────────────────────────────────────

SETTING_RECORDS = [
    {
        "topic": "espresense/settings/expiration/set",
        "payload": "300",
        "ts": 1.0,
        "retain": True,
    },
    {
        "topic": "espresense/settings/telemetry/set",
        "payload": "true",
        "ts": 1.0,
        "retain": True,
    },
    {
        "topic": "espresense/settings/mqtt_password/set",
        "payload": "hunter2",
        "ts": 1.0,
        "retain": True,
    },
    {
        "topic": "espresense/settings/gps/set",
        "payload": '{"lat": 51.5, "lng": -0.1}',
        "ts": 1.0,
        "retain": True,
    },
    # in-flight: someone just published but it is not the broker's state yet
    {
        "topic": "espresense/settings/expiration/set",
        "payload": "999",
        "ts": 9.0,
        "retain": False,
    },
]


class TestMqttSettingsE2E:
    def test_json_dumps_retained_settings_redacted(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=SETTING_RECORDS) as w:
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "mqtt", "settings", "--duration", "1"]
            )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["prefix"] == "espresense"
        assert out["count"] == 4
        sorted_keys = ["expiration", "gps", "mqtt_password", "telemetry"]
        assert out["keys"] == sorted_keys
        assert out["settings"]["expiration"] == 300
        assert out["settings"]["telemetry"] is True
        assert out["settings"]["gps"] == {"lat": 51.5, "lng": -0.1}
        assert out["settings"]["mqtt_password"] == "***"
        # the subscription is exactly the global-settings family
        assert w.call_args[1]["topic_filter"] == "espresense/settings/+/set"
        assert w.call_args[1]["duration"] == 1

    def test_reveal_shows_secret(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=SETTING_RECORDS):
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "mqtt", "settings", "--reveal"]
            )
        out = json.loads(result.output)
        assert out["settings"]["mqtt_password"] == "hunter2"

    def test_human_output_lists_settings(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=SETTING_RECORDS):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "settings"])
        assert result.exit_code == 0
        assert "expiration: 300" in result.output
        assert "telemetry: true" in result.output
        assert "hunter2" not in result.output

    def test_key_presents_value(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=SETTING_RECORDS):
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "mqtt", "settings", "--key", "expiration"]
            )
        out = json.loads(result.output)
        assert out == {"prefix": "espresense", "key": "expiration", "present": True, "value": 300}

    def test_key_absent_exits_1(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=SETTING_RECORDS):
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "mqtt", "settings", "--key", "nope"]
            )
        assert result.exit_code == 1
        out = json.loads(result.output)
        assert out["present"] is False
        assert out["value"] is None

    def test_key_secret_redacted_by_default(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=SETTING_RECORDS):
            result = CliRunner().invoke(
                cli,
                ["--config", str(cfg), "--json", "mqtt", "settings", "--key", "mqtt_password"],
            )
        out = json.loads(result.output)
        assert out["value"] == "***"

    def test_nothing_retained_is_not_an_error(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=[]):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "settings"])
        assert result.exit_code == 0
        assert "no settings retained" in result.output

    def test_missing_broker_aborts(self, tmp_path):
        cfg = _cfg(tmp_path)
        result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "settings"])
        assert result.exit_code == 1
        assert "no MQTT broker configured" in result.output

    def test_help(self):
        res = CliRunner().invoke(cli, ["mqtt", "settings", "--help"])
        assert res.exit_code == 0
        assert "retained" in res.output


class TestMqttGetE2E:
    RETAINED = [
        {"topic": "espresense/settings/expiration/set", "payload": "300", "ts": 1.0, "retain": True}
    ]
    LIVE_ONLY = [
        {
            "topic": "espresense/settings/expiration/set",
            "payload": "999",
            "ts": 5.0,
            "retain": False,
        }
    ]

    def test_json_readback(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=self.RETAINED):
            result = CliRunner().invoke(
                cli,
                [
                    "--config",
                    str(cfg),
                    "--json",
                    "mqtt",
                    "get",
                    "espresense/settings/expiration/set",
                ],
            )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out == {
            "topic": "espresense/settings/expiration/set",
            "found": True,
            "retained": True,
            "payload_raw": "300",
            "payload": 300,
        }

    def test_human_output_prints_the_value(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=self.RETAINED):
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "mqtt", "get", "espresense/settings/expiration/set"]
            )
        assert result.exit_code == 0
        assert "300" in result.output

    def test_missing_topic_exits_1_with_found_false(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=[]):
            result = CliRunner().invoke(
                cli,
                ["--config", str(cfg), "--json", "mqtt", "get", "espresense/settings/gone/set"],
            )
        assert result.exit_code == 1
        assert json.loads(result.output) == {
            "topic": "espresense/settings/gone/set",
            "found": False,
        }

    def test_live_only_message_warns_not_retained(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=self.LIVE_ONLY):
            result = CliRunner().invoke(
                cli,
                [
                    "--config",
                    str(cfg),
                    "--json",
                    "mqtt",
                    "get",
                    "espresense/settings/expiration/set",
                ],
            )
        assert result.exit_code == 0
        # the not-retained note goes to stderr and click merges it with the
        # JSON body — split it off before parsing
        out = json.loads(result.output.split("\nnote:")[0])
        assert out["found"] is True
        assert out["retained"] is False
        assert out["payload"] == 999
        assert "not retained" in result.output

    def test_other_topics_filtered_out(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        noise = [
            {
                "topic": "espresense/settings/other/set",
                "payload": "x",
                "ts": 1.0,
                "retain": True,
            }
        ]
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=noise):
            result = CliRunner().invoke(
                cli,
                [
                    "--config",
                    str(cfg),
                    "--json",
                    "mqtt",
                    "get",
                    "espresense/settings/expiration/set",
                ],
            )
        assert result.exit_code == 1

    def test_empty_topic_aborts(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "get", "  "])
        assert result.exit_code == 1
        assert "non-empty" in result.output

    def test_help(self):
        res = CliRunner().invoke(cli, ["mqtt", "get", "--help"])
        assert res.exit_code == 0
        assert "retained" in res.output


class TestMqttReadbackWorkflow:
    """set-global → settings/get read-back over an in-memory broker.

    Substitutes a tiny retained-message store for the paho transport so the
    whole write→verify arc runs with no network: `set-global` leaves a
    retained record, the read commands only ever see what the broker would
    serve a fresh subscriber.
    """

    @pytest.fixture()
    def broker(self, monkeypatch):
        store: list[dict] = []

        def fake_publish_global(host, key, value, *, prefix="espresense", retain=True, **_):
            rec = {
                "topic": f"{prefix}/settings/{key}/set",
                "payload": mqtt_core._stringify(value),
                "ts": 1.0,
                "retain": retain,
            }
            store.append(rec)
            return {"topic": rec["topic"], "payload": rec["payload"], "rc": 0}

        def mqtt_match(topic: str, topic_filter: str) -> bool:
            """MQTT wildcard match: `+` one level, trailing `#` the rest."""
            t_parts, f_parts = topic.split("/"), topic_filter.split("/")
            if f_parts and f_parts[-1] == "#":
                return t_parts[: len(f_parts) - 1] == f_parts[:-1]
            if len(t_parts) != len(f_parts):
                return False
            return all(f in ("+", t_p) for f, t_p in zip(f_parts, t_parts, strict=True))

        def fake_watch(topic_filter, *, duration=None, **_):
            return [r for r in store if r["retain"] and mqtt_match(r["topic"], topic_filter)]

        monkeypatch.setattr(
            "cli_anything.espresense.espresense_cli.mqtt_core.publish_global_setting",
            fake_publish_global,
        )
        monkeypatch.setattr("cli_anything.espresense.core.mqtt.watch", fake_watch)
        return store

    def _invoke(self, tmp_path, *args, as_json=True):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        argv = ["--config", str(cfg)] + (["--json"] if as_json else []) + list(args)
        return CliRunner().invoke(cli, argv)

    def test_set_global_is_visible_in_settings(self, tmp_path, broker):
        assert self._invoke(tmp_path, "mqtt", "set-global", "expiration", "300").exit_code == 0
        result = self._invoke(tmp_path, "mqtt", "settings")
        out = json.loads(result.output)
        assert out["settings"]["expiration"] == 300
        assert out["count"] == 1

    def test_set_global_key_and_value_match(self, tmp_path, broker):
        assert self._invoke(tmp_path, "mqtt", "set-global", "telemetry", "true").exit_code == 0
        result = self._invoke(tmp_path, "mqtt", "settings", "--key", "telemetry")
        assert json.loads(result.output) == {
            "prefix": "espresense",
            "key": "telemetry",
            "present": True,
            "value": True,
        }

    def test_json_object_setting_round_trips(self, tmp_path, broker):
        assert (
            self._invoke(
                tmp_path, "mqtt", "set-global", "gps", '{"lat": 51.5, "lng": -0.1}'
            ).exit_code
            == 0
        )
        result = self._invoke(tmp_path, "mqtt", "settings", "--key", "gps")
        assert json.loads(result.output)["value"] == {"lat": 51.5, "lng": -0.1}

    def test_settings_verifies_get_readback(self, tmp_path, broker):
        assert self._invoke(tmp_path, "mqtt", "set-global", "expiration", "300").exit_code == 0
        result = self._invoke(tmp_path, "mqtt", "get", "espresense/settings/expiration/set")
        out = json.loads(result.output)
        assert out["found"] is True
        assert out["retained"] is True
        assert out["payload"] == 300

    def test_no_retain_write_never_becomes_broker_state(self, tmp_path, broker):
        # a retained write first, so the store is not empty...
        assert self._invoke(tmp_path, "mqtt", "set-global", "expiration", "1").exit_code == 0
        assert len(broker) == 1
        # ...then a --no-retain write, which only publishes live traffic
        assert (
            self._invoke(
                tmp_path, "mqtt", "set-global", "expiration", "999", "--no-retain"
            ).exit_code
            == 0
        )
        with_retain = [r for r in broker if r["retain"]]
        assert len(broker) == 2
        assert len(with_retain) == 1
        result = self._invoke(tmp_path, "mqtt", "settings")
        out = json.loads(result.output)
        # read-back sees only retained state: 1 stored key, still value 1
        assert out["count"] == 1
        assert out["settings"]["expiration"] == 1


# ── mqtt devices (v0.12.0) ───────────────────────────────────────────────────

DEVICE_CONFIG_RECORDS = [
    {
        "topic": "espresense/settings/apple:1005:9-12/config",
        "payload": '{"name": "Front Pocket", "rssi@1m": -63}',
        "ts": 1.0,
        "retain": True,
    },
    {
        "topic": "espresense/settings/tags:leash/config",
        "payload": '{"alias": "leash"}',
        "ts": 1.0,
        "retain": True,
    },
    # in-flight: freshly published, not yet the broker's state
    {
        "topic": "espresense/settings/apple:1005:9-12/config",
        "payload": '{"name": "replacing"}',
        "ts": 9.0,
        "retain": False,
    },
]


class TestMqttDevicesE2E:
    def test_json_dumps_retained_device_configs(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch(
            "cli_anything.espresense.core.mqtt.watch", return_value=DEVICE_CONFIG_RECORDS
        ) as w:
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "mqtt", "devices", "--duration", "1"]
            )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["prefix"] == "espresense"
        assert out["count"] == 2
        assert out["ids"] == ["apple:1005:9-12", "tags:leash"]
        assert out["devices"]["apple:1005:9-12"] == {"name": "Front Pocket", "rssi@1m": -63}
        # the subscription is exactly the device-config family
        assert w.call_args[1]["topic_filter"] == "espresense/settings/+/config"
        assert w.call_args[1]["duration"] == 1

    def test_in_flight_payloads_are_not_stored_state(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=DEVICE_CONFIG_RECORDS):
            out = json.loads(
                CliRunner().invoke(cli, ["--config", str(cfg), "--json", "mqtt", "devices"]).output
            )
        assert out["devices"]["apple:1005:9-12"] == {"name": "Front Pocket", "rssi@1m": -63}

    def test_human_output_lists_device_configs(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=DEVICE_CONFIG_RECORDS):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "devices"])
        assert result.exit_code == 0
        assert "apple:1005:9-12: " in result.output
        assert "Front Pocket" in result.output

    def test_device_presents_parsed_config(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=DEVICE_CONFIG_RECORDS):
            result = CliRunner().invoke(
                cli,
                ["--config", str(cfg), "--json", "mqtt", "devices", "--device", "apple:1005:9-12"],
            )
        assert result.exit_code == 0
        assert json.loads(result.output) == {
            "prefix": "espresense",
            "device": "apple:1005:9-12",
            "present": True,
            "config": {"name": "Front Pocket", "rssi@1m": -63},
        }

    def test_device_absent_exits_1(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=DEVICE_CONFIG_RECORDS):
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "mqtt", "devices", "--device", "nope"]
            )
        assert result.exit_code == 1
        assert json.loads(result.output) == {
            "prefix": "espresense",
            "device": "nope",
            "present": False,
            "config": None,
        }

    def test_nothing_retained_is_not_an_error(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=[]):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "devices"])
        assert result.exit_code == 0
        assert "no device configs retained" in result.output

    def test_missing_broker_aborts(self, tmp_path):
        cfg = _cfg(tmp_path)
        result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "devices"])
        assert result.exit_code == 1
        assert "no MQTT broker configured" in result.output

    def test_custom_prefix(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=[]) as w:
            CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "devices", "--prefix", "home2"])
        assert w.call_args[1]["topic_filter"] == "home2/settings/+/config"

    def test_help(self):
        res = CliRunner().invoke(cli, ["mqtt", "devices", "--help"])
        assert res.exit_code == 0
        assert "retained" in res.output


class TestMqttDeviceReadbackWorkflow:
    """set-device → devices read-back over an in-memory broker.

    Same shape as TestMqttReadbackWorkflow: a tiny retained-message store
    stands in for the paho transport, so the whole write→verify arc runs
    with no network. A `--no-retain` write must never become broker state.
    """

    @pytest.fixture()
    def broker(self, monkeypatch):
        store: list[dict] = []

        def fake_publish_device(host, device_id, config, *, prefix="espresense", retain=True, **_):
            rec = {
                "topic": f"{prefix}/settings/{device_id}/config",
                "payload": mqtt_core._stringify(config),
                "ts": 1.0,
                "retain": retain,
            }
            store.append(rec)
            return {"topic": rec["topic"], "payload": rec["payload"], "rc": 0}

        def mqtt_match(topic: str, topic_filter: str) -> bool:
            t_parts, f_parts = topic.split("/"), topic_filter.split("/")
            if f_parts and f_parts[-1] == "#":
                return t_parts[: len(f_parts) - 1] == f_parts[:-1]
            if len(t_parts) != len(f_parts):
                return False
            return all(f in ("+", t_p) for f, t_p in zip(f_parts, t_parts, strict=True))

        def fake_watch(topic_filter, *, duration=None, **_):
            return [r for r in store if r["retain"] and mqtt_match(r["topic"], topic_filter)]

        monkeypatch.setattr(
            "cli_anything.espresense.espresense_cli.mqtt_core.publish_device_config",
            fake_publish_device,
        )
        # the family-isolation test also writes a global setting via the CLI
        monkeypatch.setattr(
            "cli_anything.espresense.espresense_cli.mqtt_core.publish_global_setting",
            lambda host, key, value, *, prefix="espresense", retain=True, **_: (
                store.append(
                    {
                        "topic": f"{prefix}/settings/{key}/set",
                        "payload": mqtt_core._stringify(value),
                        "ts": 1.0,
                        "retain": retain,
                    }
                )
                or {"rc": 0}
            ),
        )
        monkeypatch.setattr("cli_anything.espresense.core.mqtt.watch", fake_watch)
        return store

    def _invoke(self, tmp_path, *args, as_json=True):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        argv = ["--config", str(cfg)] + (["--json"] if as_json else []) + list(args)
        return CliRunner().invoke(cli, argv)

    def test_set_device_is_visible_in_devices(self, tmp_path, broker):
        assert (
            self._invoke(
                tmp_path,
                "mqtt",
                "set-device",
                "apple:1005:9-12",
                '{"name": "Front Pocket", "rssi@1m": -63}',
            ).exit_code
            == 0
        )
        result = self._invoke(tmp_path, "mqtt", "devices")
        out = json.loads(result.output)
        assert out["count"] == 1
        assert out["devices"]["apple:1005:9-12"] == {"name": "Front Pocket", "rssi@1m": -63}

    def test_set_device_single_device_readback(self, tmp_path, broker):
        assert (
            self._invoke(
                tmp_path, "mqtt", "set-device", "tags:leash", '{"alias": "leash"}'
            ).exit_code
            == 0
        )
        result = self._invoke(tmp_path, "mqtt", "devices", "--device", "tags:leash")
        out = json.loads(result.output)
        assert out == {
            "prefix": "espresense",
            "device": "tags:leash",
            "present": True,
            "config": {"alias": "leash"},
        }

    def test_absent_device_after_a_differing_write_exits_1(self, tmp_path, broker):
        assert self._invoke(tmp_path, "mqtt", "set-device", "dev", '{"a": 1}').exit_code == 0
        result = self._invoke(tmp_path, "mqtt", "devices", "--device", "other")
        assert result.exit_code == 1

    def test_config_and_settings_families_do_not_bleed(self, tmp_path, broker):
        # the global-settings write and the device-config write land next to
        # each other under <prefix>/settings/ — neither read-back may pick
        # the other's records up.
        assert self._invoke(tmp_path, "mqtt", "set-global", "expiration", "300").exit_code == 0
        assert (
            self._invoke(tmp_path, "mqtt", "set-device", "dev", '{"name": "watch"}').exit_code == 0
        )
        out = json.loads(self._invoke(tmp_path, "mqtt", "devices").output)
        assert out["count"] == 1
        assert "dev" in out["devices"]
        out = json.loads(self._invoke(tmp_path, "mqtt", "settings").output)
        assert out["count"] == 1
        assert "expiration" in out["settings"]

    def test_no_retain_write_never_becomes_broker_state(self, tmp_path, broker):
        assert self._invoke(tmp_path, "mqtt", "set-device", "dev", '{"name": "old"}').exit_code == 0
        assert len(broker) == 1
        assert (
            self._invoke(
                tmp_path, "mqtt", "set-device", "dev", '{"name": "new"}', "--no-retain"
            ).exit_code
            == 0
        )
        assert len(broker) == 2
        assert len([r for r in broker if r["retain"]]) == 1
        out = json.loads(self._invoke(tmp_path, "mqtt", "devices").output)
        assert out["count"] == 1
        assert out["devices"]["dev"] == {"name": "old"}

    def test_devices_verifies_get_readback(self, tmp_path, broker):
        assert (
            self._invoke(tmp_path, "mqtt", "set-device", "dev", '{"name": "watch"}').exit_code == 0
        )
        result = self._invoke(tmp_path, "mqtt", "get", "espresense/settings/dev/config")
        out = json.loads(result.output)
        assert out["found"] is True
        assert out["retained"] is True
        assert out["payload"] == {"name": "watch"}


# ── mqtt topics (v0.14.0) ────────────────────────────────────────────────────

INVENTORY_RECORDS = [
    {"topic": "espresense/settings/expiration/set", "payload": "300", "ts": 1.0, "retain": True},
    {
        "topic": "espresense/settings/apple:1005:9-12/config",
        "payload": '{"name": "Jon Watch", "rssi@1m": -63}',
        "ts": 1.0,
        "retain": True,
    },
    {"topic": "espresense/rooms/kitchen/status", "payload": "online", "ts": 2.0, "retain": True},
    {"topic": "espresense/rooms/hall/status", "payload": "offline", "ts": 2.0, "retain": True},
    {
        "topic": "espresense/rooms/kitchen/devices/d1",
        "payload": '{"rssi": -61, "distance": 4.9}',
        "ts": 3.0,
        "retain": True,
    },
    # in-flight traffic: not stored state, must not be inventoried
    {
        "topic": "espresense/settings/expiration/set",
        "payload": "999",
        "ts": 9.0,
        "retain": False,
    },
    # secret global setting: redacted by default, revealed on --reveal
    {
        "topic": "espresense/settings/mqtt_password/set",
        "payload": "hunter2",
        "ts": 4.0,
        "retain": True,
    },
]


class TestMqttTopicsE2E:
    def test_json_snapshot_of_retained_tree(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=INVENTORY_RECORDS) as w:
            out = json.loads(
                CliRunner()
                .invoke(cli, ["--config", str(cfg), "--json", "mqtt", "topics", "--duration", "1"])
                .output
            )
        assert out["prefix"] == "espresense"
        assert out["filter"] == "espresense/#"
        assert out["count"] == 6
        assert out["families"] == {
            "device_config": 1,
            "global_setting": 2,
            "node_status": 2,
            "device_sighting": 1,
        }
        # in-flight traffic and non-retained records never become inventory
        assert all(t["retain"] is True for t in out["topics"])
        assert {t["payload"] for t in out["topics"] if t["topic"].endswith("/set")} == {
            300,
            "***",
        }
        assert w.call_args[1]["topic_filter"] == "espresense/#"
        assert w.call_args[1]["duration"] == 1

    def test_rows_carry_parsed_payloads_and_sizes(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=INVENTORY_RECORDS):
            out = json.loads(
                CliRunner()
                .invoke(cli, ["--config", str(cfg), "--json", "mqtt", "topics", "--duration", "1"])
                .output
            )
        by_topic = {t["topic"]: t for t in out["topics"]}
        assert by_topic["espresense/settings/expiration/set"]["payload"] == 300
        assert by_topic["espresense/rooms/kitchen/status"]["payload"] == "online"
        assert by_topic["espresense/rooms/kitchen/devices/d1"]["payload"] == {
            "rssi": -61,
            "distance": 4.9,
        }
        assert by_topic["espresense/rooms/kitchen/status"]["bytes"] == len("online")

    def test_secret_setting_value_redacted_by_default(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=INVENTORY_RECORDS):
            out = json.loads(
                CliRunner()
                .invoke(cli, ["--config", str(cfg), "--json", "mqtt", "topics", "--duration", "1"])
                .output
            )
        by_topic = {t["topic"]: t for t in out["topics"]}
        assert by_topic["espresense/settings/mqtt_password/set"]["payload"] == "***"
        assert by_topic["espresense/settings/mqtt_password/set"]["payload_raw"] == "***"
        # non-setting families keep their payloads
        assert by_topic["espresense/settings/apple:1005:9-12/config"]["payload"] == {
            "name": "Jon Watch",
            "rssi@1m": -63,
        }

    def test_reveal_optout(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=INVENTORY_RECORDS):
            out = json.loads(
                CliRunner()
                .invoke(
                    cli,
                    [
                        "--config",
                        str(cfg),
                        "--json",
                        "mqtt",
                        "topics",
                        "--reveal",
                        "--duration",
                        "1",
                    ],
                )
                .output
            )
        by_topic = {t["topic"]: t for t in out["topics"]}
        assert by_topic["espresense/settings/mqtt_password/set"]["payload"] == "hunter2"

    def test_family_filter(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=INVENTORY_RECORDS):
            out = json.loads(
                CliRunner()
                .invoke(
                    cli,
                    [
                        "--config",
                        str(cfg),
                        "--json",
                        "mqtt",
                        "topics",
                        "--family",
                        "node_status",
                    ],
                )
                .output
            )
        assert out["count"] == 2
        assert out["families"] == {"node_status": 2}
        assert {t["family"] for t in out["topics"]} == {"node_status"}

    def test_custom_prefix_scopes_the_subscription_and_view(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        records = [
            {"topic": "home2/rooms/kitchen/status", "payload": "online", "ts": 1.0, "retain": True},
            {
                "topic": "espresense/rooms/kitchen/status",
                "payload": "online",
                "ts": 1.0,
                "retain": True,
            },
        ]
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=records) as w:
            out = json.loads(
                CliRunner()
                .invoke(
                    cli, ["--config", str(cfg), "--json", "mqtt", "topics", "--prefix", "home2"]
                )
                .output
            )
        assert w.call_args[1]["topic_filter"] == "home2/#"
        assert out["prefix"] == "home2"
        assert out["count"] == 1
        assert out["topics"][0]["topic"] == "home2/rooms/kitchen/status"

    def test_topic_filter_override(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        records = [
            {
                "topic": "espresense/rooms/kitchen/status",
                "payload": "online",
                "ts": 1.0,
                "retain": True,
            },
            {
                "topic": "espresense/rooms/hall/status",
                "payload": "offline",
                "ts": 1.0,
                "retain": True,
            },
            # foreign prefix folded into the same collection: dropped by the view
            {"topic": "home2/settings/gps/set", "payload": "{}", "ts": 2.0, "retain": True},
        ]
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=records) as w:
            out = json.loads(
                CliRunner()
                .invoke(
                    cli,
                    [
                        "--config",
                        str(cfg),
                        "--json",
                        "mqtt",
                        "topics",
                        "--topic",
                        "espresense/rooms/+/status",
                    ],
                )
                .output
            )
        assert w.call_args[1]["topic_filter"] == "espresense/rooms/+/status"
        assert out["filter"] == "espresense/rooms/+/status"
        # the view still scopes to the prefix, whatever filter was subscribed
        assert out["count"] == 2
        assert out["families"] == {"node_status": 2}

    def test_human_output_is_a_topic_table(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=INVENTORY_RECORDS):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "topics"])
        assert result.exit_code == 0
        assert "6 retained topic(s) on espresense/#" in result.output
        assert "espresense/settings/expiration/set" in result.output
        assert "global_setting" in result.output
        # the secret never lands in the human transcript either
        assert "hunter2" not in result.output

    def test_nothing_retained_is_not_an_error(self, tmp_path):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=[]):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "topics"])
        assert result.exit_code == 0
        assert "no retained topics" in result.output

    def test_missing_broker_aborts(self, tmp_path):
        cfg = _cfg(tmp_path)
        result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "topics"])
        assert result.exit_code == 1
        assert "no MQTT broker configured" in result.output

    def test_help(self):
        res = CliRunner().invoke(cli, ["mqtt", "topics", "--help"])
        assert res.exit_code == 0
        assert "retained" in res.output


class TestMqttTopicsWorkflow:
    """set-node / set-global / set-device → one `mqtt topics` inventory.

    Over the same in-memory broker used by the other read-back workflows:
    writes from all three families land on distinct topic families, and a
    single inventory read-back classifies each of them correctly. A
    `--no-retain` write must never show up — it is not stored state.
    """

    @pytest.fixture()
    def broker(self, monkeypatch):
        store: list[dict] = []

        def fake_publish_setting(
            host, node_id, key, value, *, prefix="espresense", retain=True, **_
        ):
            store.append(
                {
                    "topic": f"{prefix}/rooms/{node_id}/{key}/set",
                    "payload": mqtt_core._stringify(value),
                    "ts": 1.0,
                    "retain": retain,
                }
            )
            return {"rc": 0}

        def fake_publish_global(host, key, value, *, prefix="espresense", retain=True, **_):
            store.append(
                {
                    "topic": f"{prefix}/settings/{key}/set",
                    "payload": mqtt_core._stringify(value),
                    "ts": 1.0,
                    "retain": retain,
                }
            )
            return {"rc": 0}

        def fake_publish_device(host, device_id, config, *, prefix="espresense", retain=True, **_):
            store.append(
                {
                    "topic": f"{prefix}/settings/{device_id}/config",
                    "payload": mqtt_core._stringify(config),
                    "ts": 1.0,
                    "retain": retain,
                }
            )
            return {"rc": 0}

        def mqtt_match(topic: str, topic_filter: str) -> bool:
            t_parts, f_parts = topic.split("/"), topic_filter.split("/")
            if f_parts and f_parts[-1] == "#":
                return t_parts[: len(f_parts) - 1] == f_parts[:-1]
            if len(t_parts) != len(f_parts):
                return False
            return all(f in ("+", t_p) for f, t_p in zip(f_parts, t_parts, strict=True))

        def fake_watch(topic_filter, *, duration=None, **_):
            return [r for r in store if r["retain"] and mqtt_match(r["topic"], topic_filter)]

        monkeypatch.setattr(
            "cli_anything.espresense.espresense_cli.mqtt_core.publish_setting",
            fake_publish_setting,
        )
        monkeypatch.setattr(
            "cli_anything.espresense.espresense_cli.mqtt_core.publish_global_setting",
            fake_publish_global,
        )
        monkeypatch.setattr(
            "cli_anything.espresense.espresense_cli.mqtt_core.publish_device_config",
            fake_publish_device,
        )
        monkeypatch.setattr("cli_anything.espresense.core.mqtt.watch", fake_watch)
        return store

    def _invoke(self, tmp_path, *args):
        cfg = tmp_path / "cfg.json"
        cfg.write_text(json.dumps({"mqtt_host": "broker.local"}))
        return CliRunner().invoke(cli, ["--config", str(cfg), "--json", *args])

    def test_three_families_inventory_in_one_call(self, tmp_path, broker):
        self._invoke(tmp_path, "mqtt", "set-node", "kitchen", "absorption", "2.8")
        self._invoke(tmp_path, "mqtt", "set-global", "expiration", "300")
        self._invoke(tmp_path, "mqtt", "set-device", "apple:1005:9-12", '{"name": "Watch"}')
        out = json.loads(self._invoke(tmp_path, "mqtt", "topics").output)
        assert out["families"] == {
            "node_setting": 1,
            "global_setting": 1,
            "device_config": 1,
        }
        by_topic = {t["topic"]: t for t in out["topics"]}
        assert by_topic["espresense/rooms/kitchen/absorption/set"]["payload"] == 2.8
        assert by_topic["espresense/settings/expiration/set"]["payload"] == 300
        assert by_topic["espresense/settings/apple:1005:9-12/config"]["payload"] == {
            "name": "Watch"
        }

    def test_no_retain_write_never_becomes_inventory(self, tmp_path, broker):
        self._invoke(tmp_path, "mqtt", "set-global", "expiration", 300, "--no-retain")
        out = json.loads(self._invoke(tmp_path, "mqtt", "topics").output)
        assert out["count"] == 0

    def test_inventory_composes_with_the_dedicated_readbacks(self, tmp_path, broker):
        self._invoke(tmp_path, "mqtt", "set-global", "expiration", "300")
        self._invoke(tmp_path, "mqtt", "set-device", "apple:1005:9-12", '{"name": "Watch"}')
        inventory = json.loads(self._invoke(tmp_path, "mqtt", "topics").output)
        settings = json.loads(self._invoke(tmp_path, "mqtt", "settings").output)
        devices = json.loads(self._invoke(tmp_path, "mqtt", "devices").output)
        assert inventory["families"]["global_setting"] == settings["count"]
        assert inventory["families"]["device_config"] == devices["count"]
        assert settings["settings"]["expiration"] == 300
        assert devices["devices"]["apple:1005:9-12"] == {"name": "Watch"}


# ── devices in config.yaml: per-device location filters ──────────────────────


DEVICES_FILTER_YAML = """\
devices:
  - id: "irk:aaa"
    name: Phone
    "rssi@1m": -65
  - id: tile-1
"""


class TestDeviceFiltersE2E:
    """`devices ...-config --include/--exclude/--id-prefix-filter/--accuracy/

    --distance/--discovery` against a real config.yaml on disk."""

    DEVICES_YAML = None

    @pytest.fixture()
    def env(self, tmp_path, monkeypatch):
        profile = tmp_path / "profile.json"
        profile.write_text("{}")
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", profile)
        cfg = tmp_path / "config.yaml"
        cfg.write_text(DEVICES_FILTER_YAML, encoding="utf-8")

        def run(*args, json_out=True):
            argv = ["--config", str(profile)]
            if json_out:
                argv.append("--json")
            argv.extend(args)
            argv.extend(["--file", str(cfg)])
            return CliRunner().invoke(cli, argv)

        run.cfg = cfg  # type: ignore[attr-defined]
        return run

    def payload(self, result):
        assert result.exit_code == 0, result.output
        return json.loads(result.output)

    def test_add_device_with_filters(self, env):
        out = self.payload(
            env(
                "devices",
                "add-to-config",
                "beacon-9",
                "--name",
                "Keys",
                "--include",
                "irk:abc,tile:1",
                "--distance",
                "8",
                "--no-discovery",
            )
        )
        assert out["added"] is True
        assert out["include"] == "irk:abc,tile:1"
        assert out["distance"] == 8
        assert out["discovery"] is False
        text = env.cfg.read_text()
        assert "include: irk:abc,tile:1" in text
        assert "distance: 8" in text
        assert "discovery: false" in text

    def test_add_rejects_a_zero_clamp(self, env):
        res = env("devices", "add-to-config", "beacon-9", "--accuracy", "0")
        assert res.exit_code == 1
        assert "must be > 0" in res.output

    def test_add_with_prefix_filter(self, env):
        self.payload(env("devices", "add-to-config", "t1", "--id-prefix-filter", "tile:"))
        rows = {r["id"]: r for r in self.payload(env("devices", "list-in-config"))}
        assert rows["t1"]["id_prefix_filter"] == "tile:"

    def test_update_device_filters(self, env):
        out = self.payload(env("devices", "update-in-config", "tile-1", "--distance", "10.5"))
        assert out["changed"] == ["distance"]
        assert out["after"]["distance"] == 10.5

    def test_update_clears_a_filter(self, env):
        self.payload(env("devices", "update-in-config", "tile-1", "--distance", "10"))
        out = self.payload(env("devices", "update-in-config", "tile-1", "--clear-distance"))
        assert out["changed"] == ["distance"]
        assert "distance" not in env.cfg.read_text()

    def test_update_set_and_clear_conflict(self, env):
        res = env("devices", "update-in-config", "tile-1", "--distance", "10", "--clear-distance")
        assert res.exit_code == 1
        assert "not both" in res.output

    def test_update_nothing_to_change(self, env):
        res = env("devices", "update-in-config", "tile-1")
        assert res.exit_code == 1
        assert "nothing to change" in res.output

    def test_update_discovery_flag(self, env):
        out = self.payload(env("devices", "update-in-config", "tile-1", "--discovery"))
        assert out["changed"] == ["discovery"]
        assert out["after"]["discovery"] is True

    def test_show_in_config_reports_filters(self, env):
        self.payload(env("devices", "update-in-config", "tile-1", "--exclude", "ghost"))
        row = self.payload(env("devices", "show-in-config", "tile-1"))
        assert row["exclude"] == "ghost"

    def test_dry_run_does_not_write_filters(self, env):
        before = env.cfg.read_text()
        out = self.payload(env("devices", "add-to-config", "b9", "--distance", "5", "--dry-run"))
        assert out["dry_run"] is True
        assert env.cfg.read_text() == before

    def test_filter_workflow_add_then_verify(self, env):
        """fetch-free offline loop: add a filtered device, verify it reads
        back with the filters in place, then tune the clamp down."""
        self.payload(
            env("devices", "add-to-config", "watch-1", "--distance", "12", "--accuracy", "3")
        )
        row = {r["id"]: r for r in self.payload(env("devices", "list-in-config"))}["watch-1"]
        assert row["distance"] == 12 and row["accuracy"] == 3
        self.payload(env("devices", "update-in-config", "watch-1", "--distance", "7"))
        row = {r["id"]: r for r in self.payload(env("devices", "list-in-config"))}["watch-1"]
        assert row["distance"] == 7 and row["accuracy"] == 3
        text = env.cfg.read_text()
        assert "distance: 7" in text
        assert "accuracy: 3" in text


# ── devices set: the runtime-side location filters (v0.16.0) ─────────────────


class TestRuntimeDeviceFiltersE2E:
    """`devices set` completes the filter story on the LIVE transport.

    v0.15.0 brought the six location filters to the durable config.yaml side
    (`devices ...-config`); the runtime half — PUT /api/device/<id>, no push,
    no restart — could still only curate identity. These tests run the real
    Click CLI against a mocked companion and pin the flags, the JSON shapes,
    the guard rails, and the live-then-verify workflow.
    """

    def _invoke(self, tmp_path, monkeypatch, client, *args):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch("cli_anything.espresense.espresense_cli.make_client", return_value=client):
            return CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "devices", "set", *args]
            )

    def test_discovery_off(self, tmp_path, monkeypatch):
        client = MagicMock()
        client.put.return_value = {"id": "d1"}
        res = self._invoke(tmp_path, monkeypatch, client, "d1", "--no-discovery")
        assert res.exit_code == 0
        assert json.loads(res.output)["result"] == {"id": "d1"}
        assert client.put.call_args[1]["json"]["discovery"] is False

    def test_filter_flags_reach_the_runtime_put(self, tmp_path, monkeypatch):
        client = MagicMock()
        client.put.return_value = {"ok": True}
        res = self._invoke(
            tmp_path,
            monkeypatch,
            client,
            "tile-1",
            "--include",
            " tile:1, tile:2 ",
            "--id-prefix-filter",
            "tile:",
            "--distance",
            "12",
            "--accuracy",
            "3.5",
        )
        assert res.exit_code == 0
        sent = client.put.call_args[1]["json"]
        assert sent == {
            "include": "tile:1, tile:2",  # outer strip only — config-side parity
            "idPrefixFilter": "tile:",
            "distance": 12,
            "accuracy": 3.5,
        }

    def test_zero_clamp_aborts_with_json(self, tmp_path, monkeypatch):
        client = MagicMock()
        res = self._invoke(tmp_path, monkeypatch, client, "d1", "--distance", "0")
        assert res.exit_code == 1
        assert "must be > 0" in res.output
        client.put.assert_not_called()

    def test_empty_filter_aborts(self, tmp_path, monkeypatch):
        client = MagicMock()
        res = self._invoke(tmp_path, monkeypatch, client, "d1", "--include", "  ")
        assert res.exit_code == 1
        assert "non-empty" in res.output

    def test_no_fields_still_reports_it(self, tmp_path, monkeypatch):
        client = MagicMock()
        res = self._invoke(tmp_path, monkeypatch, client, "d1")
        assert res.exit_code == 0
        assert json.loads(res.output)["result"] == "no fields"
        client.put.assert_not_called()

    def test_identity_fields_still_work(self, tmp_path, monkeypatch):
        client = MagicMock()
        client.put.return_value = {"name": "Renamed"}
        res = self._invoke(tmp_path, monkeypatch, client, "d1", "--name", "Renamed")
        assert res.exit_code == 0
        assert json.loads(res.output)["result"] == {"name": "Renamed"}
        assert client.put.call_args[1]["json"] == {"name": "Renamed"}

    def test_help_names_the_filters(self):
        result = CliRunner().invoke(cli, ["devices", "set", "--help"])
        assert result.exit_code == 0
        for flag in ("--include", "--exclude", "--id-prefix-filter", "--accuracy", "--distance"):
            assert flag in result.output

    def test_help_mentions_no_clear_twins_reason(self):
        result = CliRunner().invoke(cli, ["devices", "set", "--help"])
        assert result.exit_code == 0
        # deliberately asymmetric with the config side: point at the durable twin
        assert "update-in-config" in result.output

    def test_human_output_reports_the_result(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        client = MagicMock()
        client.put.return_value = {"ok": True}
        with patch("cli_anything.espresense.espresense_cli.make_client", return_value=client):
            res = CliRunner().invoke(
                cli, ["--config", str(cfg), "devices", "set", "d1", "--include", "a"]
            )
        assert res.exit_code == 0
        assert "d1" in res.output


class TestDeviceFilterWorkflow:
    """Live tune → verify → durable handoff: the two filter transports compose."""

    def test_runtime_set_then_config_side_clear(self, tmp_path, monkeypatch):
        """Retune a clamp live, verify the PUT, then make it durable: clear on
        the config side (the only surface that can express 'absent'), the way
        the help text prescribes."""
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        client = MagicMock()
        client.put.return_value = {"ok": True}
        with patch("cli_anything.espresense.espresense_cli.make_client", return_value=client):
            live = CliRunner().invoke(
                cli,
                ["--config", str(cfg), "--json", "devices", "set", "d1", "--distance", "15"],
            )
        assert live.exit_code == 0
        sent = client.put.call_args[1]["json"]
        assert sent == {"distance": 15}

        # durable half runs entirely offline against a local yaml FileSource
        plan = tmp_path / "plan.yaml"
        plan.write_text("devices:\n  - id: d1\n    distance: 15\n")
        with patch("cli_anything.espresense.espresense_cli.make_config_source") as src:
            from cli_anything.espresense.core.config_source import FileSource

            src.return_value = FileSource(plan)
            durable = CliRunner().invoke(
                cli,
                [
                    "--config",
                    str(cfg),
                    "--json",
                    "devices",
                    "update-in-config",
                    "d1",
                    "--clear-distance",
                ],
            )
        assert durable.exit_code == 0
        out = json.loads(durable.output)
        assert out["changed"] == ["distance"]
        assert "distance:" not in plan.read_text()


# ── mqtt presence (broker-only "who is where") ──────────────────────────────

PRESENCE_RECORDS = [
    {
        "topic": "espresense/devices/apple:1005:9-12",
        "payload": "Kitchen",
        "ts": 1.0,
        "retain": True,
    },
    {"topic": "espresense/devices/tile:xyz", "payload": "Garage/100", "ts": 2.0, "retain": True},
    {"topic": "espresense/devices/watch:abc", "payload": "away", "ts": 3.0, "retain": True},
    {
        "topic": "espresense/devices/live:only",
        "payload": "Office",
        "ts": 4.0,
        "retain": False,
    },
    # a neighbour-family record that must never count as presence
    {"topic": "espresense/devices/d1/kitchen", "payload": "3.0", "ts": 5.0, "retain": True},
]


class TestMqttPresenceE2E:
    def test_requires_broker(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path)
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "presence"])
        assert result.exit_code == 1
        assert "no MQTT broker" in result.output

    def test_json_snapshot(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.core.mqtt.watch", return_value=PRESENCE_RECORDS
        ) as mock_watch:
            result = CliRunner().invoke(cli, ["--config", str(cfg), "--json", "mqtt", "presence"])
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["topic_filter"] == "espresense/devices/+"
        assert out["prefix"] == "espresense"
        assert out["count"] == 4  # the raw-distance neighbour never counts
        assert out["inside"] == ["apple:1005:9-12", "live:only", "tile:xyz"]
        assert out["away"] == ["watch:abc"]
        assert out["devices"]["tile:xyz"]["room"] == "Garage"  # confidence split off
        assert out["devices"]["live:only"]["retain"] is False
        assert mock_watch.call_args[0][1] == "espresense/devices/+"

    def test_human_output_renders_presence_table(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=PRESENCE_RECORDS):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "presence"])
        assert result.exit_code == 0
        assert "inside:" in result.output
        assert "Kitchen" in result.output
        assert "watch:abc" in result.output
        assert "away" in result.output

    def test_human_output_when_nothing_heard(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=[]):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "presence"])
        assert result.exit_code == 0
        assert "no device presence" in result.output

    def test_device_filter_reports_one_device(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.core.mqtt.watch", return_value=PRESENCE_RECORDS
        ) as mock_watch:
            result = CliRunner().invoke(
                cli,
                ["--config", str(cfg), "--json", "mqtt", "presence", "--device", "tile:xyz"],
            )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["present"] is True
        assert out["room"] == "Garage"
        assert out["away"] is False
        assert mock_watch.call_args[0][1] == "espresense/devices/tile:xyz"

    def test_absent_device_exits_1(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=PRESENCE_RECORDS):
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "mqtt", "presence", "--device", "nope"]
            )
        assert result.exit_code == 1
        out = json.loads(result.output)
        assert out["present"] is False

    def test_missing_broker_error_is_aborted_cleanly(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        from cli_anything.espresense.core.mqtt import MqttError

        with patch("cli_anything.espresense.core.mqtt.watch", side_effect=MqttError("boom")):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "presence"])
        assert result.exit_code == 1
        assert "boom" in result.output

    def test_custom_prefix_flows_through(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=[]):
            result = CliRunner().invoke(
                cli,
                ["--config", str(cfg), "--json", "mqtt", "presence", "--prefix", "home/sensors"],
            )
        assert result.exit_code == 0
        assert json.loads(result.output)["topic_filter"] == "home/sensors/devices/+"

    def test_mqtt_error_from_snapshot_is_aborted(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        from cli_anything.espresense.core.mqtt import MqttError

        with patch("cli_anything.espresense.core.mqtt.watch", side_effect=MqttError("down")):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "mqtt", "presence"])
        assert result.exit_code == 1

    def test_help(self):
        result = CliRunner().invoke(cli, ["mqtt", "presence", "--help"])
        assert result.exit_code == 0
        assert "device_tracker" in result.output


class TestMqttPresenceWorkflow:
    """presence composes with the writer the fleet already has: `mqtt pub`."""

    def test_pub_then_presence_read_back_gates_scripts(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.core.mqtt.watch",
            side_effect=lambda _h, topic_filter, **kw: (
                [
                    # retained pub a fresh subscriber is served first ...
                    {
                        "topic": "espresense/devices/apple:1005:9-12",
                        "payload": "Kitchen",
                        "ts": 1.0,
                        "retain": True,
                    }
                ]
                if topic_filter.endswith("apple:1005:9-12")
                else []
            ),
        ):
            readback = CliRunner().invoke(
                cli,
                [
                    "--config",
                    str(cfg),
                    "--json",
                    "mqtt",
                    "presence",
                    "--device",
                    "apple:1005:9-12",
                ],
            )
            away = CliRunner().invoke(
                cli,
                ["--config", str(cfg), "--json", "mqtt", "presence", "--device", "watch:abc"],
            )
        assert readback.exit_code == 0
        assert json.loads(readback.output)["room"] == "Kitchen"
        assert away.exit_code == 1  # gates like `mqtt get` does

    def test_agrees_with_a_raw_watch_of_the_same_topic(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch(
            "cli_anything.espresense.core.mqtt.watch", return_value=PRESENCE_RECORDS
        ) as mock_watch:
            presence = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "mqtt", "presence", "--duration", "1"]
            )
            firehose = CliRunner().invoke(
                cli,
                [
                    "--config",
                    str(cfg),
                    "--json",
                    "mqtt",
                    "watch",
                    "espresense/devices/+",
                    "--duration",
                    "1",
                ],
            )
        assert presence.exit_code == 0 and firehose.exit_code == 0
        assert mock_watch.call_count == 2
        # presence and the plain firehose see the same evidence
        seen = {r["topic"] for r in json.loads(firehose.output)}
        snap = json.loads(presence.output)
        for device in snap["devices"]:
            assert f"espresense/devices/{device}" in seen

    def test_topics_inventory_classifies_the_presence_family(self, tmp_path, monkeypatch):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        monkeypatch.setattr("cli_anything.espresense.core.project.DEFAULT_CONFIG_PATH", cfg)
        with patch("cli_anything.espresense.core.mqtt.watch", return_value=PRESENCE_RECORDS):
            inventory = CliRunner().invoke(
                cli,
                ["--config", str(cfg), "--json", "mqtt", "presence"],
            )
            topics = CliRunner().invoke(
                cli,
                [
                    "--config",
                    str(cfg),
                    "--json",
                    "mqtt",
                    "topics",
                    "--family",
                    "device_presence",
                ],
            )
        assert inventory.exit_code == 0 and topics.exit_code == 0
        topics_out = json.loads(topics.output)
        assert topics_out["count"] == 3  # live:only was not retained, distance is another family
        assert all(
            r["family"] == "device_presence" and r["topic"].startswith("espresense/devices/")
            for r in topics_out["topics"]
        )


# ── mqtt node-settings (v0.18.0) ─────────────────────────────────────────────

NODE_SETTING_RECORDS = [
    {
        "topic": "espresense/rooms/kitchen/room/set",
        "payload": "Kitchen",
        "ts": 1.0,
        "retain": True,
    },
    {
        "topic": "espresense/rooms/kitchen/absorption/set",
        "payload": "2",
        "ts": 1.0,
        "retain": True,
    },
    {
        "topic": "espresense/rooms/office/device_tracker/set",
        "payload": "true",
        "ts": 1.0,
        "retain": True,
    },
    # in-flight: fresh write, not yet the broker's state
    {
        "topic": "espresense/rooms/kitchen/room/set",
        "payload": "renaming",
        "ts": 9.0,
        "retain": False,
    },
    # neighbour family: must never be attributed to a node setting
    {
        "topic": "espresense/settings/expiration/set",
        "payload": "300",
        "ts": 1.0,
        "retain": True,
    },
    {
        "topic": "espresense/rooms/kitchen/devices/apple:1:2",
        "payload": "1.5",
        "ts": 1.0,
        "retain": True,
    },
]


class TestMqttNodeSettingsE2E:
    def _invoke(self, tmp_path, *args, as_json=True):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        argv = ["--config", str(cfg)] + (["--json"] if as_json else []) + list(args)
        return CliRunner().invoke(cli, argv)

    @pytest.fixture()
    def broker(self, monkeypatch):
        def fake_watch(topic_filter, *, duration=None, **_):
            return [
                r
                for r in NODE_SETTING_RECORDS
                if r["retain"] and r["topic"].startswith("espresense/rooms/")
            ]

        monkeypatch.setattr("cli_anything.espresense.core.mqtt.watch", fake_watch)

    def test_help_documents_the_readback(self, tmp_path):
        res = CliRunner().invoke(cli, ["mqtt", "node-settings", "--help"])
        assert res.exit_code == 0
        assert "retained" in res.output

    def test_missing_broker_aborts(self, tmp_path):
        res = self._invoke(tmp_path, "mqtt", "node-settings")
        assert res.exit_code != 0

    def test_json_folds_all_nodes(self, tmp_path, broker):
        out = json.loads(self._invoke(tmp_path, "mqtt", "node-settings").output)
        assert out["count"] == 2
        assert out["nodes"] == ["kitchen", "office"]
        assert out["node_settings"]["kitchen"] == {"room": "Kitchen", "absorption": 2}
        assert out["node_settings"]["office"] == {"device_tracker": True}

    def test_node_narrowing_and_gate(self, tmp_path, broker):
        out = json.loads(
            self._invoke(tmp_path, "mqtt", "node-settings", "--node", "kitchen").output
        )
        assert out["present"] is True
        assert out["settings"] == {"room": "Kitchen", "absorption": 2}
        missing = self._invoke(tmp_path, "mqtt", "node-settings", "--node", "garage")
        assert missing.exit_code == 1
        assert json.loads(missing.output)["present"] is False

    def test_neighbour_families_excluded(self, tmp_path, broker):
        out = json.loads(self._invoke(tmp_path, "mqtt", "node-settings").output)
        assert "expiration" not in out["node_settings"]
        assert "apple:1:2" not in out["node_settings"]

    def test_human_output_lists_settings_per_node(self, tmp_path, broker):
        res = self._invoke(tmp_path, "mqtt", "node-settings", as_json=False)
        assert res.exit_code == 0
        assert 'kitchen room: "Kitchen"' in res.output
        assert res.output.count("\n") >= 3


class TestMqttNodeReadbackWorkflow:
    """set-node → node-settings/get read-back over an in-memory broker.

    The third retained write family gets the same no-network write→verify
    arc the global and per-device families already had: `set-node` leaves a
    retained record in the store, and the read commands see exactly what a
    fresh subscriber would.
    """

    @pytest.fixture()
    def broker(self, monkeypatch):
        store: list[dict] = []

        def fake_publish_setting(
            host, node_id, key, value, *, prefix="espresense", retain=True, **_
        ):
            rec = {
                "topic": f"{prefix}/rooms/{node_id}/{key}/set",
                "payload": mqtt_core._stringify(value),
                "ts": 1.0,
                "retain": retain,
            }
            store.append(rec)
            return {"topic": rec["topic"], "payload": rec["payload"], "rc": 0}

        def mqtt_match(topic: str, topic_filter: str) -> bool:
            t_parts, f_parts = topic.split("/"), topic_filter.split("/")
            if f_parts and f_parts[-1] == "#":
                return t_parts[: len(f_parts) - 1] == f_parts[:-1]
            if len(t_parts) != len(f_parts):
                return False
            return all(f in ("+", t_p) for f, t_p in zip(f_parts, t_parts, strict=True))

        def fake_publish_global(host, key, value, *, prefix="espresense", retain=True, **_):
            rec = {
                "topic": f"{prefix}/settings/{key}/set",
                "payload": mqtt_core._stringify(value),
                "ts": 1.0,
                "retain": retain,
            }
            store.append(rec)
            return {"topic": rec["topic"], "payload": rec["payload"], "rc": 0}

        def fake_watch(topic_filter, *, duration=None, **_):
            return [r for r in store if r["retain"] and mqtt_match(r["topic"], topic_filter)]

        monkeypatch.setattr(
            "cli_anything.espresense.espresense_cli.mqtt_core.publish_setting",
            fake_publish_setting,
        )
        monkeypatch.setattr(
            "cli_anything.espresense.espresense_cli.mqtt_core.publish_global_setting",
            fake_publish_global,
        )
        monkeypatch.setattr("cli_anything.espresense.core.mqtt.watch", fake_watch)
        return store

    def _invoke(self, tmp_path, *args, as_json=True):
        cfg = _cfg(tmp_path, json.dumps({"mqtt_host": "broker.local"}))
        argv = ["--config", str(cfg)] + (["--json"] if as_json else []) + list(args)
        return CliRunner().invoke(cli, argv)

    def test_set_node_is_visible_in_node_settings(self, tmp_path, broker):
        assert (
            self._invoke(tmp_path, "mqtt", "set-node", "kitchen", "room", "Kitchen").exit_code == 0
        )
        out = json.loads(self._invoke(tmp_path, "mqtt", "node-settings").output)
        assert out["node_settings"]["kitchen"]["room"] == "Kitchen"

    def test_set_node_gate_passes_after_write(self, tmp_path, broker):
        assert (
            self._invoke(tmp_path, "mqtt", "set-node", "kitchen", "absorption", "2").exit_code == 0
        )
        res = self._invoke(tmp_path, "mqtt", "node-settings", "--node", "kitchen")
        assert res.exit_code == 0
        assert json.loads(res.output)["settings"]["absorption"] == 2

    def test_json_object_setting_round_trips(self, tmp_path, broker):
        assert (
            self._invoke(
                tmp_path,
                "mqtt",
                "set-node",
                "kitchen",
                "device_settings",
                '{"apple:1:2": {"rssi@1m": -63}}',
            ).exit_code
            == 0
        )
        out = json.loads(self._invoke(tmp_path, "mqtt", "node-settings").output)
        assert out["node_settings"]["kitchen"]["device_settings"] == {"apple:1:2": {"rssi@1m": -63}}

    def test_get_readback_of_the_same_topic(self, tmp_path, broker):
        assert self._invoke(tmp_path, "mqtt", "set-node", "kitchen", "fix", "true").exit_code == 0
        res = self._invoke(tmp_path, "mqtt", "get", "espresense/rooms/kitchen/fix/set")
        out = json.loads(res.output)
        assert out["found"] is True
        assert out["retained"] is True
        assert out["payload"] is True

    def test_families_do_not_bleed_in_the_store(self, tmp_path, broker):
        assert (
            self._invoke(tmp_path, "mqtt", "set-node", "kitchen", "room", "Kitchen").exit_code == 0
        )
        assert self._invoke(tmp_path, "mqtt", "set-global", "expiration", "300").exit_code == 0
        nodes_out = json.loads(self._invoke(tmp_path, "mqtt", "node-settings").output)
        settings_out = json.loads(self._invoke(tmp_path, "mqtt", "settings").output)
        assert nodes_out["node_settings"] == {"kitchen": {"room": "Kitchen"}}
        assert settings_out["settings"] == {"expiration": 300}

    def test_no_retain_write_never_becomes_broker_state(self, tmp_path, broker):
        assert self._invoke(tmp_path, "mqtt", "set-node", "kitchen", "room", "A").exit_code == 0
        assert (
            self._invoke(
                tmp_path, "mqtt", "set-node", "kitchen", "room", "B", "--no-retain"
            ).exit_code
            == 0
        )
        out = json.loads(self._invoke(tmp_path, "mqtt", "node-settings").output)
        assert out["node_settings"]["kitchen"]["room"] == "A"


# ── external connectors (companion /api/connectors) ─────────────────────────


class TestConnectorsE2E:
    """`connectors list / types / show / set` against a mocked companion."""

    CONFIGURED = [
        {"type": "mqtt", "enabled": True, "description": "MQTT bridge", "rooms": ["kitchen"]},
        {"type": "esphome", "enabled": False, "description": "ESPHome export"},
    ]

    def _client(self):
        client = MagicMock()
        client.get.return_value = self.CONFIGURED
        return client

    def _invoke(self, tmp_path, *args, client=None):
        cfg = _cfg(tmp_path)
        if client is None:
            client = MagicMock()
            client.get.return_value = self.CONFIGURED
        with patch("cli_anything.espresense.espresense_cli.make_client", return_value=client):
            return CliRunner().invoke(cli, ["--config", str(cfg), *args])

    def test_help(self):
        assert CliRunner().invoke(cli, ["connectors", "--help"]).exit_code == 0
        for cmd in ("list", "types", "show", "set"):
            assert CliRunner().invoke(cli, ["connectors", cmd, "--help"]).exit_code == 0

    def test_help_names_the_two_set_shapes(self):
        out = CliRunner().invoke(cli, ["connectors", "set", "--help"]).output
        assert "--enable" in out
        assert "--disable" in out
        assert "--description" in out
        assert "--set" in out
        assert "--dry-run" in out

    def test_list_json_reports_configured_types(self, tmp_path):
        out = json.loads(self._invoke(tmp_path, "--json", "connectors", "list").output)
        assert out == [
            {"type": "mqtt", "enabled": True, "description": "MQTT bridge"},
            {"type": "esphome", "enabled": False, "description": "ESPHome export"},
        ]

    def test_list_human_renders_table(self, tmp_path):
        out = self._invoke(tmp_path, "connectors", "list").output
        assert "mqtt" in out
        assert "MQTT bridge" in out

    def test_list_empty_is_reported_not_tableless(self, tmp_path):
        client = MagicMock()
        client.get.return_value = []
        result = self._invoke(tmp_path, "--json", "connectors", "list", client=client)
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out == {"connectors": 0, "note": "no connectors configured on the companion"}

    def test_types_lists_the_shipped_catalog(self, tmp_path):
        out = json.loads(self._invoke(tmp_path, "--json", "connectors", "types").output)
        assert {"mqtt", "esphome", "espalexa"} <= {entry["type"] for entry in out}

    def test_show_json_returns_full_settings(self, tmp_path):
        out = json.loads(self._invoke(tmp_path, "--json", "connectors", "show", "mqtt").output)
        assert out["rooms"] == ["kitchen"]
        assert out["enabled"] is True

    def test_show_absent_exits_1(self, tmp_path):
        result = self._invoke(tmp_path, "--json", "connectors", "show", "espalexa")
        assert result.exit_code == 1
        assert "is not configured" in result.output

    def test_set_disable_patches_the_current_settings(self, tmp_path):
        client = self._client()
        result = self._invoke(
            tmp_path, "--json", "connectors", "set", "mqtt", "--disable", client=client
        )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["mode"] == "patch"
        assert out["applied"]["enabled"] is False
        # the sub-key the patch never mentions survives the merge
        assert out["applied"]["rooms"] == ["kitchen"]
        client.put.assert_called_once_with("/api/connectors/mqtt", json=out["applied"])

    def test_set_dry_run_puts_nothing_but_reports(self, tmp_path):
        client = self._client()
        result = self._invoke(
            tmp_path, "--json", "connectors", "set", "mqtt", "--disable", "--dry-run", client=client
        )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["dry_run"] is True
        client.put.assert_not_called()

    def test_set_set_pairs_are_coerced_like_settings(self, tmp_path):
        client = self._client()
        result = self._invoke(
            tmp_path, "--json", "connectors", "set", "mqtt", "--set", "interval=30", client=client
        )
        assert result.exit_code == 0
        payload = json.loads(result.output)["applied"]
        assert payload["interval"] == 30

    def test_set_full_json_payload_replaces_without_getting(self, tmp_path):
        client = self._client()
        result = self._invoke(
            tmp_path, "--json", "connectors", "set", "espalexa", '{"enabled": true}', client=client
        )
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["mode"] == "replace"
        assert out["applied"] == {"enabled": True}
        client.get.assert_not_called()
        client.put.assert_called_once_with("/api/connectors/espalexa", json={"enabled": True})

    def test_set_rejects_non_object_payload(self, tmp_path):
        result = self._invoke(tmp_path, "--json", "connectors", "set", "mqtt", "[1,2]")
        assert result.exit_code == 1
        assert "JSON object" in result.output

    def test_set_rejects_broken_json_payload(self, tmp_path):
        result = self._invoke(tmp_path, "--json", "connectors", "set", "mqtt", "{oops")
        assert result.exit_code == 1
        assert "not valid JSON" in result.output

    def test_set_enable_and_disable_are_exclusive(self, tmp_path):
        result = self._invoke(tmp_path, "connectors", "set", "mqtt", "--enable", "--disable")
        assert result.exit_code == 1
        assert "mutually exclusive" in result.output

    def test_set_without_any_change_refuses(self, tmp_path):
        result = self._invoke(tmp_path, "connectors", "set", "mqtt")
        assert result.exit_code == 1
        assert "nothing to apply" in result.output

    def test_set_set_pair_without_equals_refuses(self, tmp_path):
        result = self._invoke(tmp_path, "connectors", "set", "mqtt", "--set", "justakey")
        assert result.exit_code == 1
        assert "KEY=VALUE" in result.output

    def test_set_set_pair_with_empty_key_refuses(self, tmp_path):
        result = self._invoke(tmp_path, "connectors", "set", "mqtt", "--set", "=12")
        assert result.exit_code == 1
        assert "non-empty" in result.output

    def test_patch_into_unconfigured_connector_is_refused(self, tmp_path):
        result = self._invoke(tmp_path, "connectors", "set", "espalexa", "--disable")
        assert result.exit_code == 1
        assert "full JSON payload" in result.output

    def test_companion_unreachable_fails_cleanly(self, tmp_path):
        from cli_anything.espresense.utils.companion_client import CompanionError

        client = MagicMock()
        client.get.side_effect = CompanionError("connection refused")
        result = self._invoke(tmp_path, "connectors", "list", client=client)
        assert result.exit_code == 1
        assert "error:" in result.output
        assert "connection refused" in result.output


class TestConnectorsWorkflow:
    """Audit → tune → verify arc an agent would actually run."""

    def _invoke(self, tmp_path, *args, client):
        cfg = _cfg(tmp_path)
        with patch("cli_anything.espresense.espresense_cli.make_client", return_value=client):
            return CliRunner().invoke(cli, ["--config", str(cfg), *args])

    def test_dry_run_then_apply_then_verify(self, tmp_path):
        client = MagicMock()
        client.get.return_value = [{"type": "mqtt", "enabled": True, "description": "MQTT bridge"}]

        # 1. inspect what is configured
        out = json.loads(
            self._invoke(tmp_path, "--json", "connectors", "list", client=client).output
        )
        assert out[0]["type"] == "mqtt"

        # 2. dry-run the disable, then apply it for real
        dry = self._invoke(
            tmp_path, "--json", "connectors", "set", "mqtt", "--disable", "--dry-run", client=client
        )
        assert dry.exit_code == 0
        client.put.assert_not_called()
        applied = json.loads(dry.output)["applied"]

        real = self._invoke(
            tmp_path, "--json", "connectors", "set", "mqtt", "--disable", client=client
        )
        assert real.exit_code == 0
        assert json.loads(real.output)["applied"] == applied
        client.put.assert_called_once_with("/api/connectors/mqtt", json=applied)

        # 3. the PUT payload is exactly what the connector keeps: patching the
        # returned settings back reproduces the same object (idempotent)
        client.get.return_value = [applied]
        again = self._invoke(
            tmp_path, "--json", "connectors", "set", "mqtt", "--disable", client=client
        )
        assert json.loads(again.output)["applied"] == applied

    def test_set_then_show_reads_back_the_written_state(self, tmp_path):
        """The PUT payload is what a later `connectors show` displays."""
        client = MagicMock()
        client.get.return_value = [
            {"type": "esphome", "enabled": False, "description": "ESPHome export"}
        ]
        put_result = self._invoke(
            tmp_path, "--json", "connectors", "set", "esphome", "--enable", client=client
        )
        payload = json.loads(put_result.output)["applied"]

        client.get.return_value = [payload]
        shown = json.loads(
            self._invoke(tmp_path, "--json", "connectors", "show", "esphome", client=client).output
        )
        assert shown["enabled"] is True

        # and the human table agrees with the JSON
        listing = self._invoke(tmp_path, "connectors", "list", client=client)
        assert "esphome" in listing.output


# ── companion deployment logs (`companion logs`) ─────────────────────────────


class TestCompanionLogsE2E:
    """`companion logs` — kubectl logs against the same target the harness
    already manages (config-push / restart), now a read."""

    LOG_TEXT = (
        "info: Microsoft.Hosting.Lifetime: Now listening on: http://[::]:8267\n"
        "warn: EspHome.MqttClient: MQTT reconnect attempt 3\n"
    )

    def _invoke(self, tmp_path, *args):
        cfg = _cfg(tmp_path)
        with patch(
            "cli_anything.espresense.core.k8s_backend.logs",
            return_value=self.LOG_TEXT,
        ) as mock:
            result = CliRunner().invoke(cli, ["--config", str(cfg), *args])
        return result, mock

    def test_help(self):
        res = CliRunner().invoke(cli, ["companion", "logs", "--help"])
        assert res.exit_code == 0
        assert "--previous" in res.output
        assert "--since" in res.output

    def test_human_output_is_the_raw_log_text(self, tmp_path):
        result, _ = self._invoke(tmp_path, "companion", "logs")
        assert result.exit_code == 0
        assert "listening on" in result.output

    def test_json_snapshot_shape(self, tmp_path):
        result, _ = self._invoke(tmp_path, "--json", "companion", "logs")
        assert result.exit_code == 0
        out = json.loads(result.output)
        assert out["namespace"] == "espresense"
        assert out["deployment"] == "espresense-companion"
        assert out["container"] == "espresense-companion"
        assert out["tail"] == 200
        assert out["since"] is None
        assert out["previous"] is False
        assert out["bytes"] == len(self.LOG_TEXT)
        assert out["lines"] == self.LOG_TEXT.splitlines()

    def test_flags_are_forwarded_to_the_backend(self, tmp_path):
        result, mock = self._invoke(
            tmp_path,
            "--json",
            "companion",
            "logs",
            "--tail",
            "50",
            "--since",
            "1h",
            "--previous",
        )
        assert result.exit_code == 0
        kwargs = mock.call_args[1]
        assert kwargs["tail"] == 50
        assert kwargs["since"] == "1h"
        assert kwargs["previous"] is True

    def test_full_flag_lifts_the_tail_limit(self, tmp_path):
        result, mock = self._invoke(tmp_path, "--json", "companion", "logs", "--full")
        assert result.exit_code == 0
        assert json.loads(result.output)["tail"] is None
        assert mock.call_args[1]["tail"] is None

    def test_backend_error_aborts_cleanly(self, tmp_path):
        cfg = _cfg(tmp_path)
        with patch(
            "cli_anything.espresense.core.k8s_backend.logs",
            side_effect=RuntimeError(
                "kubectl logs deployment/espresense-companion failed (exit 1)"
            ),
        ):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "companion", "logs"])
        assert result.exit_code == 1
        assert "error:" in result.output
        assert "failed" in result.output

    def test_kubectl_missing_aborts_cleanly(self, tmp_path):
        cfg = _cfg(tmp_path)
        with patch(
            "cli_anything.espresense.core.k8s_backend.logs",
            side_effect=RuntimeError("kubectl not found on PATH"),
        ):
            result = CliRunner().invoke(cli, ["--config", str(cfg), "companion", "logs"])
        assert result.exit_code == 1
        assert "kubectl not found" in result.output

    def test_invalid_since_is_a_cli_error_not_a_traceback(self, tmp_path):
        """A core ValueError (bad --since) must abort cleanly, not traceback."""
        cfg = _cfg(tmp_path)
        with patch(
            "cli_anything.espresense.core.k8s_backend.logs",
            side_effect=ValueError("since contains unsafe characters"),
        ):
            result = CliRunner().invoke(
                cli, ["--config", str(cfg), "companion", "logs", "--since", "a b"]
            )
        assert result.exit_code == 1
        assert "error:" in result.output
        assert "unsafe characters" in result.output


class TestCompanionLogsWorkflow:
    """The diagnostics workflow: confirm the target, read its logs, restart."""

    def test_pod_and_logs_target_the_same_deployment(self, tmp_path):
        cfg = _cfg(tmp_path)
        with patch.object(
            cli_mod_k8s.k8s_backend,
            "pod_name",
            return_value="espresense-abc",
        ) as pod:
            res_pod = CliRunner().invoke(cli, ["--config", str(cfg), "--json", "companion", "pod"])
        with patch(
            "cli_anything.espresense.core.k8s_backend.logs",
            return_value="ok\n",
        ) as logs_mock:
            res_logs = CliRunner().invoke(
                cli, ["--config", str(cfg), "--json", "companion", "logs"]
            )
        assert res_pod.exit_code == 0
        assert res_logs.exit_code == 0
        pod_out = json.loads(res_pod.output)
        logs_out = json.loads(res_logs.output)
        # one deployment, from the pod resolution to the log read
        assert pod_out["deployment"] == logs_out["deployment"] == "espresense-companion"
        assert pod_out["namespace"] == logs_out["namespace"] == "espresense"
        assert pod_out["pod"] == "espresense-abc"
        logs_mock.assert_called_once()

    def test_restart_then_logs_reports_the_post_restart_tail(self, tmp_path):
        """Restart is the write side; logs is how you confirm it settled."""
        cfg = _cfg(tmp_path)
        with patch("cli_anything.espresense.core.k8s_backend.restart") as rst:
            with patch(
                "cli_anything.espresense.core.k8s_backend.rollout_status",
                return_value="deployment 'espresense-companion' successfully rolled out",
            ):
                res = CliRunner().invoke(
                    cli, ["--config", str(cfg), "--json", "companion", "restart"]
                )
        assert res.exit_code == 0
        assert json.loads(res.output)["restarted"] is True
        rst.assert_called_once()

        with patch(
            "cli_anything.espresense.core.k8s_backend.logs",
            return_value="info: startup complete\n",
        ) as logs_mock:
            res2 = CliRunner().invoke(cli, ["--config", str(cfg), "--json", "companion", "logs"])
        assert "startup complete" in json.loads(res2.output)["lines"][0]
        logs_mock.assert_called_once()
