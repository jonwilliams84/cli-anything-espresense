# cli-anything-espresense

CLI harness for the [ESPresense](https://espresense.com) ecosystem — talks to
both the companion service (REST + WebSocket + MQTT) and individual ESP32
nodes (per-node HTTP web server).

Built for operating a real ESPresense deployment from a terminal or by an AI
agent: read and edit the companion's YAML config, rotate room labels, fix
node `room:` assignments, push the config back to the running pod, restart
ESP devices, and stream live telemetry.

## Install

```bash
pip install -e .
cli-anything-espresense --help
```

Dependencies: `kubectl` (for config push / companion restart against a k8s
deployment), and an MQTT broker the nodes already talk to (for direct
setting publishes).

## First-time config

```bash
cli-anything-espresense config save                       # save defaults
cli-anything-espresense --base-url http://10.32.100.5:8267 config save   # override + save
```

Profile lives at `~/.config/cli-anything-espresense.json`. Every key can
also be passed inline as a `--` flag or set via `CLI_ESPRESENSE_<KEY>` env vars.

## Quick examples

### Health-check the companion

```bash
cli-anything-espresense companion info
cli-anything-espresense companion config-get
```

When it misbehaves, read its logs:

```bash
cli-anything-espresense companion logs --tail 500
cli-anything-espresense companion logs --tail 200 --previous   # the crashed container
```

### List rooms and nodes

```bash
cli-anything-espresense rooms list
cli-anything-espresense rooms list --floor first
cli-anything-espresense nodes list                    # merged config + live
cli-anything-espresense nodes list --no-merge-live    # config-only
```

### Rename one room (and fix all nodes that pointed to it)

```bash
cli-anything-espresense rooms rename "Spare Room" "Office" --restart
```

### Rotate three rooms atomically

This works correctly even when names cycle through each other (handled
internally via temp sentinels):

```bash
cli-anything-espresense rooms rotate \
  --map "Spare Room=Noah Bedroom" \
  --map "Noah Bedroom=Sophie Bedroom" \
  --map "Sophie Bedroom=Spare Room" \
  --restart
```

### Edit one node's `room:` reference

```bash
cli-anything-espresense rooms repoint-node noah-bedroom "Noah Bedroom"
```

### Talk to a single ESP device by IP

```bash
cli-anything-espresense node info 10.32.101.32
cli-anything-espresense node settings 10.32.101.32 --section extras
cli-anything-espresense node set 10.32.101.32 absorption=2.8 --section extras
cli-anything-espresense node rename 10.32.101.32 sophie-bedroom
cli-anything-espresense node restart 10.32.101.32
```

### Push a setting over MQTT (works for any node already on the broker)

```bash
cli-anything-espresense mqtt set-node noah-bedroom absorption 2.8
cli-anything-espresense mqtt set-device apple:1005:9-12 '{"name":"Jon Watch"}'
cli-anything-espresense mqtt watch 'espresense/rooms/+/telemetry' --duration 10
```

### Global settings (outside config.yaml)

Deployment-wide knobs — telemetry cadence, expiration, GPS origin,
include/exclude filters — are not in config.yaml at all. The companion serves
them at `GET/POST /api/settings` and re-applies the retained MQTT topic
`espresense/settings/<key>/set` at startup:

```bash
cli-anything-espresense companion settings-keys              # known keys + kinds
cli-anything-espresense companion settings-get               # secrets redacted
cli-anything-espresense companion settings-set expiration 300
cli-anything-espresense mqtt set-global telemetry true       # broker-side twin

# read back what is actually RETAINED on the broker — what the deployment
# will re-apply at startup, even while the companion REST API is down
cli-anything-espresense mqtt settings                        # all of them, parsed
cli-anything-espresense mqtt settings --key expiration       # one (exits 1 if absent)
```

### Live device-position stream

```bash
cli-anything-espresense companion stream --duration 30 --type deviceChanged
```

### Live presence queries

A presence system's everyday questions, as first-class commands instead of
raw firehoses and history rows:

```bash
# where is this device right now? (room, floor, coordinates, when)
cli-anything-espresense devices whereis apple:1005:9-12

# who is in which room right now? (grouped read of the device list)
cli-anything-espresense devices occupancy
cli-anything-espresense devices occupancy --floor first

# which nodes see which devices, at what distance? (aggregated MQTT snapshot)
cli-anything-espresense mqtt distances --duration 10
cli-anything-espresense mqtt distances --device apple:1005:9-12 --duration 5

# the signal picture behind those distances: rssi / exp_rssi per room per
# device (the JSON sighting topic — evidence for tuning a room's rssi@1m)
cli-anything-espresense mqtt sightings --duration 5
cli-anything-espresense mqtt sightings --device apple:1005:9-12 --json

# which nodes are online? (retained <prefix>/rooms/<node>/status)
cli-anything-espresense mqtt node-status

# node health: uptime, free memory, wifi RSSI, firmware version
cli-anything-espresense mqtt telemetry --duration 5
cli-anything-espresense mqtt telemetry --node kitchen --json

# who is inside and where? (retained <prefix>/devices/<id> presence mirror —
# the device_tracker topic Home Assistant consumes; broker works even when
# the companion REST API does not)
cli-anything-espresense mqtt presence
cli-anything-espresense mqtt presence --device apple:1005:9-12 --json

# which rooms actually get used? (folds every tracked device's history)
cli-anything-espresense history heatmap
cli-anything-espresense history heatmap --device apple:1005:9-12 --limit 500
```

`mqtt distances` subscribes to `<prefix>/devices/+/+` (the firmware's
`<prefix>/devices/<id>/<room>` sightings, narrowed by `--device`/`--node`) for the window and
aggregates: per device and node, the most recent distance plus min/max/sample
count, with the closest node flagged. `mqtt telemetry` subscribes to
`<prefix>/rooms/+/telemetry` and aggregates node health per node: sample
count, worst-case readings over the window (max uptime, min free memory, min
RSSI) and the most recent full payload, with the lowest-memory node flagged in
`lowest_free_mem`. Both are the readable counterparts to `mqtt
watch`, which stays available for the raw feed. `mqtt sightings` listens on
the same `<prefix>/devices/+/+` topics as `mqtt distances`, but instead
of distances alone it keeps the full JSON sighting
(`<prefix>/devices/<id>/<room>`): per device and room, sample count,
min/max rssi, the latest full payload (rssi, distance, exp_rssi) and — per
device — the `strongest` room (best latest rssi) and the `closest` room
(smallest latest distance), so you can see whether a room actually *hears* a
device strongly or merely reports a plausible distance. `devices whereis` exits 1 when
the device has never been seen (but still emits `{"found": false}` JSON), so it
can gate a script like `rooms locate` does.

`mqtt presence` completes the broker-only presence questions: it subscribes
to `<prefix>/devices/+` (narrowed with `--device`, which exits 1 while that
device is absent, like `mqtt get`) and folds the retained device_tracker
mirror into one snapshot — `room`/`away` per device, `inside` and `away`
device lists, with a `room/100` confidence suffix split off and JSON
`{"room": ...}` mirrors accepted. The bulk view is the broker-side twin of
`devices occupancy`; the filtered view twins `devices whereis`. Both work
when the companion is down, which is the point of the transport split.

### Reading retained broker state

`mqtt set-*` publishes settings as *retained* messages — that is how the
companion and nodes re-apply them at startup. Three commands read that
state back, so a settings push can be *verified* without the companion API:

```bash
# the whole global-settings table, parsed (JSON stays an object),
# secrets redacted unless --reveal
cli-anything-espresense mqtt settings

# every retained per-device config fingerprint in one call
cli-anything-espresense mqtt devices
cli-anything-espresense mqtt set-device apple:1005:9-12 '{"name":"Jon Watch"}' && \
  cli-anything-espresense mqtt devices --device apple:1005:9-12

# any single topic, exact
cli-anything-espresense mqtt get espresense/settings/expiration/set

# the WHOLE retained tree under the prefix in one call: one row per topic,
# classified into families (global_setting, device_config, node_setting,
# node_status, node_telemetry, device_sighting, ...), with payload sizes and
# parsed payloads — the audit view of what the deployment has stored
cli-anything-espresense mqtt topics
cli-anything-espresense mqtt topics --family device_config

`mqtt settings --key <k>` reports `{present, value}` and exits 1 when the
key was never retained — the offline twin of `companion settings-get` and
the read-back of `mqtt set-global`. `mqtt devices` is the same gating shape
over the per-device config family (`<prefix>/settings/+/config`), the bulk
twin of `mqtt set-device`; `--device <id>` narrows to one fingerprint and
exits 1 while it is absent. `mqtt get <topic>` works for any topic
(node status, device config fingerprints), reports whether what it saw was
retained, and exits 1 when the topic produced nothing, like `devices
whereis` does. `mqtt topics` completes the
family: one listen on `<prefix>/#`, every retained topic classified
(`--family` narrows to one family; `--topic` overrides the subscription
filter), which answers "what does this deployment actually have stored?" —
including the families only the deployment itself knows about, reachable
before v0.14.0 only by scraping the `mqtt watch` firehose.

### Backup, edit offline, validate, push

Every config-reading/editing command takes `--file`, so the whole edit loop
runs against a local YAML with **no kubectl and no cluster**:

```bash
cli-anything-espresense companion config-fetch -o ./config.yaml   # pull
cli-anything-espresense rooms rename "Spare Room" "Office" --file ./config.yaml
cli-anything-espresense config doctor --file ./config.yaml        # validate
cli-anything-espresense companion config-push ./config.yaml --restart
```

Local writes leave a timestamped `.bak` beside the file, just like in-pod
writes do. `--file` works on **every** config-reading or config-editing
command: all of `rooms`, all of `floors`, the config-side `nodes` and `devices`
commands, all of `settings`, `config doctor` and `config diff`.

### Verify the push landed (`config diff`)

The companion reloads config.yaml only on start, so a push without
`--restart` leaves it silently running the old config — the room you added
never appears. `config diff` compares the companion's running view
(`GET /api/state/config`) with the deployed file and reports every difference
as a dotted path. `--against <file>` swaps the companion side for another
local file, so two drafts can be compared offline. Secrets are redacted, and
it exits 1 when differences exist so it can gate a restart:

```bash
cli-anything-espresense config diff \
  || cli-anything-espresense companion restart
```

### Validate the config

```bash
cli-anything-espresense config doctor --file ./config.yaml
```

Flags two families of problem. *Textual:* dangling node `room:` references,
whitespace-padded room names, duplicate room/node/floor ids, malformed
`point:` values, degenerate polygons, unassigned rooms, node `floors:`
entries naming no declared floor. *Geometric:* a node sitting outside the
room it claims, two rooms overlapping on one floor, a room or node escaping
its floor `bounds:` — configs that are valid, start fine, and localise to the
wrong place. Read-only, and exits 1 on any error (`--strict` also fails on
warnings) so it can gate a push.

### Add rooms and nodes

```bash
cli-anything-espresense rooms add gf "Study" \
  --point 5,0 --point 9,0 --point 9,4 --point 5,4 --file ./config.yaml
cli-anything-espresense nodes add study-node --room "Study" \
  --point 7,2,1.5 --file ./config.yaml
cli-anything-espresense floors list --file ./config.yaml
```

`rooms delete` refuses to orphan a node unless you pass `--force`, and tells
you exactly which nodes to repoint first.

### Measure and reshape the floor plan

```bash
# per-room area / perimeter / centroid / bbox, and which nodes are really inside
cli-anything-espresense rooms geometry --file ./config.yaml

# which room contains this coordinate? (exits 1 if none)
cli-anything-espresense rooms locate 5 1 --file ./config.yaml

# do any two rooms on a floor share area? (exits 1 if so — use it as a gate)
cli-anything-espresense rooms overlaps --file ./config.yaml

# redraw, nudge, resize, recolour
cli-anything-espresense rooms set-points Office \
  --point 0,0 --point 5,0 --point 5,4 --point 0,4 --file ./config.yaml
cli-anything-espresense rooms move Office 1 -2 --file ./config.yaml
cli-anything-espresense rooms scale Office 1.1 --file ./config.yaml
cli-anything-espresense rooms set-color Office '#a3c9f9' --file ./config.yaml

# snap a node to the centre of its room instead of guessing coordinates
cli-anything-espresense nodes place office-node --file ./config.yaml
```

Negative coordinates work as positional arguments (`rooms move Office -1 -2`,
`rooms locate -2 -1.5`, `floors set-bounds gf -5,-5,0 5,5,3`,
`nodes set-point n -1 -2 2.5`).

### Add, retag and retire floors

```bash
cli-anything-espresense floors add bs --name "Basement" \
  --bounds "0,0,0 6,4,2.4" --file ./config.yaml
cli-anything-espresense floors rename bs "Cellar Level" --file ./config.yaml
cli-anything-espresense floors retag bs basement --file ./config.yaml
cli-anything-espresense floors fit-bounds basement --margin 0.25 --file ./config.yaml
cli-anything-espresense floors delete basement --file ./config.yaml
```

`floors retag` rewrites the floor `id` *and* every node `floors:` entry that
referenced it, so the config never passes through a state where nodes point at
a floor that no longer exists. `floors fit-bounds` derives the floor box from
the room polygons on it — run it after any `rooms add/move/scale`.
`floors delete` refuses to strand nodes unless you pass `--force`.

### Tracked devices in config.yaml

The `devices` group now spans both halves of device management. `devices
list / show / set / delete` talk to the companion's **runtime** store;
the `-config` commands edit the **`devices:` block of config.yaml**, which
is what survives a restart:

```bash
cli-anything-espresense devices list-in-config --file ./config.yaml
cli-anything-espresense devices add-to-config 'irk:abc123' \
  --name "Jon Phone" --rssi-at-1m -65 --file ./config.yaml
cli-anything-espresense devices update-in-config 'irk:abc123' \
  --rssi-at-1m -61 --file ./config.yaml
cli-anything-espresense devices remove-from-config 'irk:abc123' --file ./config.yaml
```

Same split as nodes: `devices delete` drops the companion's runtime record,
`devices remove-from-config` drops the config entry — retiring a beacon for
good needs both. Reference RSSI is written as the companion's `rssi@1m:` key
(the CLI spells it `--rssi-at-1m` because `@` is awkward in a shell), and
`config doctor` now flags duplicate device ids, missing ids and non-numeric
`rssi@1m` values as errors, unnamed devices as a warning.

Beyond identity and reference RSSI, the `-config` commands also edit the
companion's **per-device location filters** — the knobs that decide whether
a beacon is tracked at all and what a fix must look like to be accepted:

```bash
cli-anything-espresense devices add-to-config 'tile:abc' \
  --id-prefix-filter 'tile:' --distance 8 --accuracy 2 --no-discovery --file ./config.yaml
cli-anything-espresense devices update-in-config 'irk:abc123' \
  --include 'irk:abc,irk:def' --exclude 'ghost-id' --file ./config.yaml
cli-anything-espresense devices update-in-config 'irk:abc123' \
  --clear-distance --file ./config.yaml   # drop the clamp, back to the global default
```

`include:`/`exclude:`/`id_prefix_filter:` are comma-separated id
lists/prefixes, `accuracy:` and `distance:` are clamps in metres that must be
> 0 (a zero or negative clamp would disable the device, so it is refused),
`discovery:` controls the Home Assistant entity, and every filter has a
`--clear-*` twin so it can be removed entirely rather than only ever
overwritten. `list-in-config` / `show-in-config` promote these fields to
columns/keys in their summaries; unknown future keys still land under `extra`.

The same filters exist on the companion's **runtime** device copy, and since
v0.16.0 `devices set` reaches them too — live, with no config push and no
restart:

```bash
cli-anything-espresense devices set 'tile:abc' \
  --distance 6 --accuracy 2 --no-discovery --include 'tile:1,tile:2'
```

The runtime PUT sends only the fields you pass, uses the same guard rails
(non-empty filter strings, clamps > 0) and the companion's camelCase key
spellings (`idPrefixFilter`, ...) — but deliberately has **no `--clear-*`
twins**: the runtime store cannot express "absent key", so clearing a filter
is a durable change that belongs on `devices update-in-config --clear-*`
followed by a restart. Tune live, make it durable on the config side.

### Tune timeouts, MQTT, locators and optimizers

Everything in config.yaml that is *not* a floor, room, node or device is
reachable by dotted path, so it keeps working as companion releases add keys:

```bash
cli-anything-espresense settings show --file ./config.yaml         # secrets redacted
cli-anything-espresense settings get mqtt.port --file ./config.yaml
cli-anything-espresense settings set away_timeout 300 --file ./config.yaml
cli-anything-espresense settings set locators.nelder_mead.enabled false --file ./config.yaml
cli-anything-espresense settings unset weighting.algorithm --file ./config.yaml

# localisation algorithms + autocalibration optimizers
cli-anything-espresense settings locators --file ./config.yaml
cli-anything-espresense settings locator nadaraya_watson off --file ./config.yaml
cli-anything-espresense settings optimizers --file ./config.yaml
cli-anything-espresense settings optimizer absorption off --file ./config.yaml
```

`settings show` and `settings get` **redact `mqtt.password` and anything else
that looks like a secret** unless you pass `--reveal` — that output tends to
end up in issues and agent transcripts. Values are auto-typed (`false` becomes
a bool, `300` an int, `[1,2]` a list); override with `--type str|int|float|bool|json`.
Structural blocks are deliberately refused: `settings set nodes.0.room X`
errors and points you at the `nodes` commands, which keep cross-references
consistent. Turning off every locator is caught by `config doctor` as
`no_locator_enabled`.

### Per-device config on one ESP node

```bash
cli-anything-espresense node config-list 10.32.101.32
cli-anything-espresense node config-set 10.32.101.32 apple:1005:9-12 \
  --name "Jon Watch" --rssi-at-1m -59
cli-anything-espresense node config-delete 10.32.101.32 apple:1005:9-12
```

### Calibrate one device's rssi@1m

Two routes to the same number, one sink:

```bash
# route 1: the node firmware's own calibration flow — hold the device at a
# known distance from the node and let the node do the maths
cli-anything-espresense node calibrate 10.32.101.32 apple:1005:9-12 1.4

# route 2: measured a reading yourself — compute rssi@1m from it (pure maths,
# no node needed). RSSI is negative, so pass it signed like coordinates.
cli-anything-espresense calibration compute -76.5 1.4 --absorption 2.2

# both feed the same durable homes:
cli-anything-espresense node config-set 10.32.101.32 apple:1005:9-12 --rssi-at-1m -73
cli-anything-espresense devices add-to-config apple:1005:9-12 --rssi-at-1m -73 --file cfg.yaml
```

`node calibrate` reuses the firmware web UI's calibration flow (GET
`/calibrate?name=…&distance=…`): the node recomputes that device's rssi@1m
from its current reading. The result lives in node-state only — persist a
value you trust via `node config-set --rssi-at-1m` or
`devices add-to-config --rssi-at-1m`. `calibration compute` inverts the
firmware's log-distance model (`rssi@1m = rssi + 10·n·log10(d)`, where `n`
is the `absorption` setting) for a reading you took at a known distance.

### Install firmware on one node

```bash
cli-anything-espresense node update 10.32.101.32 espresense.factory.bin
cli-anything-espresense node update 10.32.101.32 fw.bin --timeout 600
cli-anything-espresense node info 10.32.101.32   # new version, once it's back
```

`node update` pushes a local binary image straight to the firmware's OTA
endpoint (`POST /update`, the HTTPUpdateServer behind the node web UI's
update tab). The node flashes and reboots **itself** (~30–60s offline) —
don't touch the node between upload and reboot. The companion-side twin,
`nodes update-firmware <id> <url>`, hands the companion a URL instead.

## Commands

| Group | Purpose |
|---|---|
| `companion api / info / config-get / config-fetch / config-push / restart / stream / locator / firmware-types / pod / logs / settings-keys / settings-get / settings-set` | Talk to the companion service — and read its own kubectl-side logs (`--tail`, `--since`, `--previous`, `--full`) when it is unreachable or crash looping |
| `rooms list / add / delete / rename / rotate / repoint-node` | Edit room polygons + node room references |
| `rooms geometry / locate / overlaps / set-points / move / scale / set-color` | Measure and reshape room polygons |
| `floors list / show / add / rename / retag / set-bounds / fit-bounds / delete` | Full floor CRUD in config.yaml |
| `nodes list / show / add / place / remove-from-config / rename-in-config / set-point / restart / delete / update-firmware / put-settings` | Manage nodes from the companion side |
| `node info / restart / reboot / settings / set / rename / scan-wifi / devices / config-list / config-set / config-delete / calibrate / update` | Direct HTTP to one ESP node, incl. device distance calibration and local OTA firmware upload (`POST /update`) |
| `devices list / show / set / delete` | Tracked devices, companion runtime view (phones, tags, beacons); `set` also tunes the runtime location filters live (`--include`/`--exclude`/`--id-prefix-filter`, `--accuracy`/`--distance`, `--discovery`) |
| `devices whereis / occupancy` | Live presence queries: last known position of one device; who is in which room right now |
| `devices list-in-config / show-in-config / add-to-config / update-in-config / remove-from-config` | The durable `devices:` block of config.yaml, incl. the per-device location filters (`--include`/`--exclude`/`--id-prefix-filter`, `--accuracy`/`--distance` clamps, `--discovery`, each with a `--clear-*` twin) |
| `settings show / get / set / unset / locators / locator / optimizers / optimizer` | Tuning half of config.yaml: timeouts, mqtt, gps, locators, optimizers |
| `companion settings-keys / settings-get / settings-set` + `mqtt set-global` | Global settings *outside* config.yaml (`/api/settings`, mirrored on MQTT) |
| `calibration get / summary / reset / auto-optimize / compute` | Calibration matrix + autocalibration; `compute` turns a measured reading + known distance into an rssi@1m config value (pure maths, no transport) |
| `history get / trail` | Per-device position history; `trail` folds it into a movement summary (consecutive room segments per visit, first/last seen, rooms visited in order) |
| `history heatmap` | Fleet-level room usage: folds every tracked device's history into one table per room — points, visits (re-entries count), dwell seconds (visit spans, a lower bound) and the devices that visited, sorted most-used first. `--device` narrows to specific devices |
| `mqtt set-node / set-device / set-global / pub / watch` | Raw MQTT pub/sub |
| `mqtt get / settings / devices / topics` | Read-back of retained broker state: any single topic (`get`), the whole global-settings table parsed + redacted (`settings`), every retained per-device config fingerprint at once (`devices`, gate with `--device <id>`), and the full retained-topic inventory with families + payload sizes (`topics`) |
| `mqtt distances / sightings / node-status / telemetry` | Aggregated live snapshots: node→device distances, per-room device sighting detail (rssi / exp_rssi, strongest + closest room), node online/offline status, node health (uptime / free memory / RSSI / version) |
| `config show / save / doctor / diff` | Local connection profile + config.yaml validation; `diff` compares the companion's running config against the deployed file and reports the drift as dotted paths (exits 1 on differences) |
| `connectors list / types / show / set` | The companion's external connectors (Espalexa, ESPHome, MQTT, ...): inspect what is configured and why, flip `--enable`/`--disable`, patch settings (`--set KEY=VALUE`, `--description`) or replace them with a full JSON payload — applied immediately, no config.yaml push and no restart; `show` exits 1 while the connector is not configured |
| `repl` | Interactive shell (default if no subcommand) |

`nodes delete` clears the companion's runtime settings for a node;
`nodes remove-from-config` removes it from `config.yaml`. Use both to fully
retire a node. `devices delete` vs `devices remove-from-config` is the same
distinction for beacons.

Pass `--json` for machine-readable output on every command.

## Architecture

```
cli_anything/espresense/
├── espresense_cli.py        # Click CLI entry-point + REPL
├── core/
│   ├── companion_api.py     # REST endpoints
│   ├── config_source.py     # config.yaml location: pod (kubectl) or local --file
│   ├── geometry.py          # pure polygon / bounds maths (no I/O)
│   ├── floors.py            # floor CRUD, retag, bounds fitting
│   ├── validate.py          # config.yaml consistency checks (`config doctor`)
│   ├── config_yaml.py       # fetch / push YAML via kubectl; diff_configs (pure semantic diff)
│   ├── rooms.py             # polygon rename / rotate / geometry (with node fix-up)
│   ├── nodes.py             # node config edits, placement + live-state merge
│   ├── node_direct.py       # per-ESP HTTP client (firmware web server)
│   ├── devices.py           # tracked-device wrappers (companion runtime)
│   ├── config_devices.py    # the `devices:` block of config.yaml
│   ├── settings.py          # dotted-path tuning edits (timeouts, mqtt, locators)
│   ├── global_settings.py   # deployment-wide settings: /api/settings + MQTT mirror
│   ├── telemetry.py         # live queries: whereis, distance/sighting/status/telemetry snapshots, occupancy
│   ├── calibration.py
│   ├── history.py
│   ├── stream.py            # /ws WebSocket consumer
│   ├── mqtt.py              # direct MQTT pub/sub
│   ├── k8s_backend.py       # kubectl exec helpers
│   └── project.py           # local connection profile
└── utils/
    ├── companion_client.py  # requests Session wrapper
    ├── yaml_io.py           # ruamel.yaml round-trip
    └── repl_skin.py         # shared REPL UI
```

The companion REST API can read the YAML but cannot write it — so the
write path is `kubectl exec ... cat > config.yaml` against the running
pod, with a timestamped `.bak` left behind. The companion auto-reloads
the file on start, hence the `--restart` flag on every mutating
command.

`core/config_source.py` puts that write path behind an interface with a
second implementation backed by a plain local file, which is what `--file`
selects. Both honour the same `.bak` and summary contract; the local one
reports `restart_skipped` rather than pretending a `--restart` took effect.
