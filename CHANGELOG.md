# Changelog

## [0.22.0] — 2027-01-01

- **New: `companion logs` — read the companion deployment's own kubectl
  logs.** When the companion is unreachable, crash looping, or quietly not
  picking up nodes/MQTT, there was a hole in the harness's diagnostics: the
  push side (`companion config-push`, `companion restart`) and the pod
  resolver (`companion pod`) all worked over kubectl, but actually *reading*
  what the companion had been saying about itself meant hand-running
  `kubectl logs` — `companion pod`'s help text even said so. One command
  closes it:
  - **`companion logs [--tail N] [--since WHEN] [--previous] [--full]`** —
    `kubectl logs deployment/<name>` against the same validated `-n/-c`
    target the push side uses, so one connection profile drives it. A pure
    read: no state changes, hence no `--restart` and no `--file` apply.
    - `--tail N` (default 200) with `--full` lifting the limit;
    - `--since` takes a Go duration (`5m`, `1h`) or an RFC3339 timestamp;
    - `--previous` reads the container instance that *died* during a crash
      loop instead of the fresh empty one;
    - human output is the raw log text (pipe/grep-friendly); `--json`
      emits a structured snapshot (`namespace`, `deployment`, `container`,
      `tail`, `since`, `previous`, `bytes`, `lines`).
- Core: new `core/k8s_backend.logs()` with the backend's hardening rules
  carried over — `--tail` is a validated int (>= 1) and `--since` must
  start with a digit and contain only date/time punctuation
  (`_VALID_SINCE_RE`), so neither flag value can smuggle extra kubectl
  arguments into the argv. A kubectl failure or a missing `kubectl`
  surfaces as a clean `error:` exit 1, and a bad `--tail`/`--since` raises
  `ValueError` before kubectl is ever invoked.
- `companion pod`'s help now points at `companion logs` instead of the old
  hand-rolled `kubectl logs` instructions.
- Tests: `test_core.py::TestK8sLogsBackend` (argv construction, validation,
  stdout-only result, failure surface) and
  `test_full_e2e.py::TestCompanionLogsE2E` / `::TestCompanionLogsWorkflow`
  (JSON shape, flag forwarding, clean aborts, and the pod→logs/restart→logs
  workflows). 1906 → 1937 tests; docs (README ×2, SKILL.md ×2, TEST.md,
  CLAUDE.md) updated.

## [0.21.0] — 2026-12-24

- **New: top-level `--version`.** `cli-anything-espresense --version` prints
  `cli-anything-espresense, version X` and exits. It reads the package
  `__version__` — the same single source `.github/workflows/release.yml`
  checks against `setup.py` before cutting a release — so the CLI can never
  report a version the package does not ship. Eager like every Click version
  flag: it short-circuits before the no-subcommand REPL would start, and it
  shows up in `--help` alongside the other global options.

## [0.20.0] — 2026-12-22

- **New: `node update` — push firmware straight to a node from this
  machine.** The companion side had a firmware story from day one
  (`nodes update-firmware <id> <url>`: hand the companion a URL), but the
  node firmware's OWN update transport — the update tab in every node's web
  UI, the Arduino HTTPUpdateServer answering multipart uploads on
  `POST /update` — was unreachable from the harness. If you keep a built
  `.factory.bin` locally and the companion isn't around (or can't reach the
  URL), there was no way to flash a node at all, short of opening its web
  page in a browser. One command closes it:
  - **`node update <host> <firmware.bin>`** — a multipart OTA upload of a
    local image (`.ino.bin` / `.factory.bin`) to the node's `POST /update`,
    with the file field and MIME type the HTTPUpdateServer expects. On
    success the node flashes the image and reboots ITSELF — it drops off the
    network for ~30–60s and comes back running the new firmware, so the
    command reports `{host, file, bytes, status, body, update_started}` and
    (in human mode) says exactly that; don't schedule anything else against
    the node between upload and reboot, and confirm the new version with
    `node info <host>` when it's back. A failing updater answers with a
    non-200 status whose body carries its own reason ("Not Enough Space",
    wrong-image errors) — surfaced verbatim in the error message, exit 1,
    no traceback. `--timeout N` overrides the upload budget (a flash image
    over a slow LAN needs far more than the default 10s HTTP timeout); the
    file must exist locally, so a typo is a Click usage error and never
    touches the node.
  - Node-local twin of `nodes update-firmware` is now a two-option choice:
    the companion route when the firmware lives at a URL the companion can
    reach, the direct route when the image is on this machine. The
    companion stays untouched either way — no config.yaml push, no restart,
    no registry entry: the node's web server does the flashing itself.
  - Why it matters: firmware rollout was the one node chore that always
    required either the companion or a browser. Now the whole loop — flash
    (`node update`), verify (`node info`), calibrate (`node calibrate` /
    `calibration compute`), persist (`node config-set --rssi-at-1m`) — is
    scriptable end to end against a bare node IP.
  - Under the hood: `NodeClient.ota_update(firmware_path, *, timeout)`
    (new in `core/node_direct.py`, alongside the `/calibrate` flow)
    validates the path before touching the network, streams the file as a
    `multipart/form-data` field named `update` with
    `application/octet-stream`, and tolerates the updater's plain-text
    reply. Unit-tested in `test_core.py` (`TestNodeOtaUpdate`: multipart
    shape with the basename + exact file bytes, success report, timeout
    forwarding and its `None` default, HTTP 500 carrying the updater's
    reason, transport errors and missing/directory/empty paths refused) and
    E2E-tested in `test_full_e2e.py` (`TestNodeUpdateE2E`: JSON and human
    output, the exact core call including `--timeout`, usage error on a
    nonexistent file, clean `NodeError` abort, `--help` naming the OTA flow
    and the companion twin; `TestNodeUpdateWorkflow`: update → `node info`
    reports the new firmware version, OTA first and status read second,
    nothing touched in between). Both SKILL.md copies, both READMEs,
    TEST.md and this changelog document it.

## [0.19.1] — 2026-12-14

- **Fixed: `mqtt watch` test flake — CI collected 1 of 3 messages.**
  The `TestMqttWatch` helper injected messages via a patched `time.sleep` while
  `watch()` still timed its collect loop against the *real* wall clock; on a
  loaded CI runner one slow iteration could burn the whole 10 ms `duration`
  budget before all messages arrived, failing
  `test_watch_collects_multiple_messages` (assert 1 == 3). The helper now also
  drives the loop with a deterministic fake clock, so every injected message is
  collected regardless of machine speed. No production code changed.

## [0.19.0] — 2026-12-13

- **New: `connectors` — the companion's external connectors, finally managed.**
  The companion ships pluggable connectors that bridge ESPresense presence into
  other systems — Espalexa (Alexa), ESPHome, the MQTT bridge — configured in
  the companion's own state at `/api/connectors`, right next to the global
  settings. The harness had three transports, four settings surfaces and a
  read-back twin for every MQTT write family, but NOTHING for this one: the
  root README even claimed the CLI can "manage external converters" with no
  command behind the claim. One group closes it:
  - **`connectors list`** — every configured connector with its `type`,
    `enabled` flag and `description` (camelCase/snake_case spellings both
    handled; an empty deployment is reported as `{"connectors": 0}` rather
    than a tableless silence). **`connectors types`** — a catalog of the
    connector types the companion ships and what each is for (static docs;
    `list` is always the runtime truth). **`connectors show <id>`** — one
    connector's full settings object, **exiting 1 while it is not
    configured**, so it gates scripts exactly like `devices whereis` / `mqtt
    get` / `mqtt presence --device` do (`connectors show mqtt || echo
    missing`). **`connectors set <id>`** — the write half, with two shapes:
    flags (`--enable` / `--disable` / `--description` / repeatable `--set
    KEY=VALUE`, values auto-typed via the same `settings.coerce` as
    `companion settings-set`) deep-merge onto the connector's CURRENT
    settings, so `--disable` flips one flag and nothing else; a full JSON
    payload argument **REPLACES** the settings and is the escape hatch that
    also works for a connector that is not configured yet. `--dry-run`
    reports the exact PUT body without sending it.
  - Connector ids are matched case-insensitively; the deep merge never
    mutates the fetched settings, and the PUT payload equals the dry-run
    report and reads back identical from `connectors show` — the apply→verify
    arc is pinned by a workflow test. The companion applies the PUT
    immediately: no config.yaml push, no restart (the same surface as
    `companion settings-set`, so likewise no `--file` applies).
  - Why it matters: a misbehaving integrator (Espalexa announcing stale
    devices, the MQTT bridge disabled, ESPHome export off) was previously
    invisible and untouchable from the CLI — you had to open the companion's
    web UI. Auditing `connectors list` alongside `companion settings-get` now
    covers the whole companion's non-config.yaml state, and `connectors set
    <id> --disable` is the safe kill-switch an agent can run before touching
    any config.
  - Under the hood: `core/connectors.py` (new module — `list_connectors`,
    `find`, `get_connector`, `rows`, `merge_settings`, `update_connector`,
    `describe_types`, `normalize_id`, `ConnectorError`) treats the
    `/api/connectors` LIST response as the truth so an unknown id is reported
    as "not configured" instead of depending on a 404 body shape, and
    tolerates wrapped containers and id→settings mappings. Unit-tested in
    `test_core.py` (`TestNormalizeConnectorId` … `TestUpdateConnector`) and
    E2E-tested in `test_full_e2e.py` (`TestConnectorsE2E` against the real
    CLI: help surface, JSON/human list, `show` gating, both `set` shapes,
    dry-run, coercion and syntax guards, companion-unreachable abort;
    `TestConnectorsWorkflow`: dry-run → apply → verify with an idempotent
    re-apply, and `set` → `show` read-back agreement). Both SKILL.md copies,
    both READMEs, TEST.md and this changelog document it.

## [0.18.0] — 2026-12-05

- **New: `mqtt node-settings` — the retained read-back twin of `mqtt
  set-node`.** The mqtt group's write commands each had a verify read-back:
  `mqtt set-global` → `mqtt settings`, `mqtt set-device` → `mqtt devices`,
  `mqtt set-node` → … nothing. `mqtt set-node` writes a per-node setting to
  `espresense/rooms/<id>/<key>/set` as a *retained* message — room renames,
  absorption / tx_ref_rssi / BLE tuning, any key the firmware's MQTT settings
  handler accepts — and that retained message is exactly what a node
  re-applies from the broker at startup. One command closes the loop:
  - **`mqtt node-settings`** subscribes to `<prefix>/rooms/+/+/set` for
    `--duration` seconds and folds every retained per-node setting into
    `{node: {key: value}}`, payloads parsed (JSON blobs stay objects, scalars
    coerce) via the same `parse_payload` as everywhere else. **`--node <id>`**
    narrows the view and exits 1 while that node has no retained settings, so
    it gates scripts exactly like `mqtt settings --key` / `mqtt devices
    --device` do (`mqtt set-node kitchen room Kitchen && mqtt node-settings
    --node kitchen`). `--prefix` and the `--reveal` redaction twin of
    `mqtt settings` (secret-tasting keys masked; nested JSON blobs pass
    through `settings.redact`) behave like the neighbouring commands.
  - The fold is `core/mqtt.node_settings_view` and matches the literal
    `<...>/rooms/<node>/<key>/set` shape, so a `settings/<key>/set` global
    record, a `settings/<id>/config` device record, status/telemetry, and the
    sighting / distance / presence families can never misattribute a node or
    a key — whatever collection they are folded with. The three writing
    families now coexist under one prefix each with a disjoint read-back,
    and the pairing test pins that they never bleed.
  - As with `mqtt settings` / `mqtt devices`, only **retained** messages
    count: a live `mqtt set-node --no-retain` write is in-flight traffic,
    not stored state, and never shows up in the read-back.
  - Why it matters: the MQTT route exists so a degraded companion does not
    blind you, and the per-node write family — the family whose readers are
    the *nodes*, the only transport participants that can go offline for
    hours on a firmware restart — was the one part of that story you could
    write but not verify. Now every write half in the harness has its
    broker-only read-back.
  - Under the hood: `core/mqtt.py` grows `node_settings_view` alongside the
    existing read-side folds. Unit-tested in `test_core.py`
    (`TestNodeSettingsView`, including the three-family no-bleed pairing) and
    E2E-tested in `test_full_e2e.py` (`TestMqttNodeSettingsE2E` against the
    real CLI: `--help`, missing-broker abort, JSON fold, `--node` narrowing
    and exit-1 gating, neighbour-family exclusion, human lines;
    `TestMqttNodeReadbackWorkflow`: the same in-memory-broker write→verify
    arc the global and per-device workflows already had — `set-node` →
    `node-settings` / `mqtt get` verify, JSON round-trip, `--no-retain`
    never becomes stored state, set-node vs set-global never bleed).

## [0.17.0] — 2026-11-25

- **New: `mqtt presence` — "who is inside, and in which room", with the broker
  alone.** The mqtt read-back family could verify every piece of retained
  deployment state — `mqtt settings` (global settings), `mqtt devices`
  (per-device fingerprints), `mqtt get` (any single topic), `mqtt topics`
  (the whole tree), `mqtt distances` / `sightings` (signal), `mqtt
  node-status` (nodes) — but the one question agents actually need when the
  companion REST API is down, *where is everyone*, was still unreachable
  without REST: `devices occupancy` and `devices whereis` both go through
  the companion. ESPresense meanwhile mirrors each tracked device's presence
  onto the broker at `<prefix>/devices/<device>` — the retained device_tracker
  topic Home Assistant consumes (room name while seen, bare `away` when not).
  One command closes it:
  - **`mqtt presence`** subscribes to `<prefix>/devices/+` (like the other
    mqtt views it needs only the broker the nodes already talk to) and folds
    it into a snapshot: per device `{room, away, retain, ts}` plus sorted
    `inside` / `away` device lists. **`--device <id>`** narrows the
    subscription to that device and exits 1 while it is absent, so it gates
    scripts exactly like `mqtt get` / `mqtt devices --device` do (`mqtt
    presence --device apple:1005:9-12 || echo away`). `--prefix` and
    `--duration` behave like the neighbouring commands.
  - Payload spellings are normalised, never guessed: a plain room name is a
    room, the `room/100` confidence suffix some producers append is split
    off, `away` is recognised case-insensitively, and a JSON mirror
    (`{"room": ...}` / `{"state": ...}`) is accepted; anything else comes
    back as no-presence rather than a fabricated room. `classify_topic`
    learns the shape as the **`device_presence`** family (one segment after
    `devices`), so `mqtt topics` inventories it and it can never be confused
    with the two-segment `raw_device_distance` shape one level deeper.
  - Unlike the settings folds, `presence_view` counts live messages too —
    presence is *current* state, not restart-surviving state — but a retained
    value still read-beats a newer live one via the existing
    `latest_by_topic`, and rows carry `retain` so stored vs. in-flight is
    always visible.
  - Why it matters: the transport split (companion REST / node HTTP / MQTT)
    exists so a degraded companion does not blind you; this closes the last
    presence gap in that story — broker-only occupancy, and the bulk twin of
    `whereis`/`occupancy` for fleets that script against `--json`.
  - Under the hood: `core/mqtt.py` grows `presence_view`, `presence_rows`,
    `presence_snapshot` and `parse_presence_payload` alongside the existing
    read-side folds. Unit-tested in `test_core.py`
    (`TestDevicePresenceClassification`, `TestParsePresencePayload`,
    `TestPresenceDeviceId`, `TestPresenceView`, `TestPresenceRowsAndSnapshot`)
    and E2E-tested in `test_full_e2e.py` (`TestMqttPresenceE2E` against the
    real CLI: missing-broker abort, JSON snapshot, human table, exit-1
    gating, `--prefix` pass-through; `TestMqttPresenceWorkflow`: composes
    with `mqtt pub`, agrees with a raw `mqtt watch` of the same filter, and
    shows up classified under `mqtt topics --family device_presence`).


## [0.16.0] — 2026-11-18

- **New: `devices set` edits the live per-device location filters.** v0.15.0
  brought the companion's per-device *location filters* — `include` /
  `exclude` (comma-separated id lists), `id_prefix_filter` (only ids starting
  with one of the prefixes are tracked), the `accuracy` / `distance` clamps
  and the `discovery` (Home Assistant entity) flag — to the durable
  config.yaml side (`devices add-to-config` / `update-in-config`). But that
  left the two transports asymmetric: the companion also keeps a **runtime**
  device copy (`PUT /api/device/<id>`, applied immediately — no config push
  and no restart needed) and the harness could still only curate its identity
  fields. Until now, retuning a noisy beacon live meant hand-crafting the
  PUT. One command closes that:
  - **`devices set`** gains `--include`, `--exclude`, `--id-prefix-filter`,
    `--accuracy`, `--distance` and `--discovery/--no-discovery`, alongside
    the existing `--name` / `--ref-rssi` / `--anchor-*`. Only the fields you
    pass are sent (the runtime copy keeps everything else), clamps must be
    > 0 (a zero or negative clamp would disable the device, so it is
    refused), filter strings must be non-empty, and integral clamps stay
    integral in the JSON rather than shipping `7.0`.
  - **Deliberately no `--clear-*` twins.** The runtime store cannot express
    "absent key" — clearing a filter is a *durable* change, and the only
    surface that can express it is config.yaml. Clearing stays with
    `devices update-in-config --clear-*` + restart, and `devices set --help`
    says so. Tune live, make it durable on the config side.
  - Under the hood: `core/devices.py` grows `RUNTIME_FILTER_KEYS` (the
    camelCase spellings the companion's device object exposes,
    `idPrefixFilter` et al.), a `DeviceSettingsError` guard rail and
    `_coerce_filter` applying the same rules the config side applies, while
    `update_device` learns the six fields. The module docstring records the
    asymmetry so a future `--clear-*` on the runtime side is a decision, not
    an accident.
  - Unit-tested in `test_core.py` (`TestRuntimeDeviceFilters`: every flag on
    the wire, camelCase spellings pinned, integral/fractional clamps, guard
    rails refusing bad values without a PUT, mixed with identity fields) and
    E2E-tested in `test_full_e2e.py` (`TestRuntimeDeviceFiltersE2E`: flags
    through the real CLI against a mocked companion, exit-1 aborts, no-fields
    reporting unchanged, help surface; `TestDeviceFilterWorkflow`: live tune →
    verify the PUT → durable clear on the config side, the workflow the help
    prescribes).

## [0.15.0] — 2026-11-10

- **New: the companion's per-device location filters are editable.** Until now
  `devices ...-config` could only curate a device's identity — `id`, `name`
  and `rssi@1m`. But the companion's per-device settings are the *filters*:
  `discovery` (create a Home Assistant entity), `include` / `exclude`
  (comma-separated id lists), `id_prefix_filter` (only ids starting with one
  of the prefixes are tracked) and the clamp pair `accuracy` / `distance`
  (max accepted accuracy / distance in metres). Those decide whether a noisy
  beacon is located, tracked or exported at all, and they live durably in
  config.yaml — so until v0.15.0 tuning one still meant hand-editing YAML.
  Commands changed:
  - **`devices add-to-config`** gains `--include`, `--exclude`,
    `--id-prefix-filter`, `--accuracy`, `--distance` and
    `--discovery/--no-discovery`. `--accuracy` / `--distance` must be > 0 (a
    zero or negative clamp would disable the device, so the command refuses
    it); unset fields are left out of the entry entirely.
  - **`devices update-in-config`** gains the same setters plus a `--clear-*`
    twin per filter (`--clear-include`, `--clear-exclude`,
    `--clear-id-prefix-filter`, `--clear-accuracy`, `--clear-distance`), so a
    mistuned clamp can be dropped back to the global default rather than only
    ever overwritten — the same `--clear-*` protocol `--name` / `--rssi-at-1m`
    already follow. Passing both a setter and its clear twin is an error.
  - **`devices list-in-config` / `show-in-config`** promote the filter fields
    to summary columns/keys; keys the harness does not know are still
    preserved on disk and reported under `extra`, so an unknown future field
    is never lost.
  - Everything else is unchanged: `--file`, `--dry-run`, timestamped `.bak`
    backups, `--json` output and duplicate-id refusal all behave as before.
  - Under the hood: `core/config_devices.py` grows `FILTER_FIELDS` (the
    on-disk spellings and their kinds) and `_coerce_filter` (strings are
    stripped and must be non-empty; the numeric pair must be positive and
    integral where it can be), while `add` / `update` / the summary rows
    learn the six fields. The module docstring records that this closes the
    identity-only gap in the config-side device commands.
  - Unit-tested in `test_core.py` (`TestConfigDeviceFilters`: add via every
    filter field, on-disk spelling, integral clamps, absent keys for unset
    fields, guard rails, promoted rows with `extra` intact, set/clear/
    unchanged update semantics, and a full add → tune → clear → remove cycle
    returning the original document); CLI behaviour pinned in
    `test_full_e2e.py` (`TestDeviceFiltersE2E`: add with filters against a
    real yaml via `--file`, zero-clamp exit 1, prefix-filter read-back,
    update + `--clear-*`, setter/clear conflict, nothing-to-change exit 1,
    `--discovery` flag, `show-in-config` reporting, `--dry-run` writing
    nothing, and an add → verify → tune-down workflow).

## [0.14.1] — 2026-11-04

- **Fix: `mqtt distances` and `mqtt sightings` saw nothing on real nodes.**
  Both listened on `<prefix>/rooms/+/devices/+`, but ESPresense firmware
  publishes sightings to `<prefix>/devices/<id>/<room>`, so against a live
  v4.0.8 deployment both returned 0 messages. They now subscribe to
  `<prefix>/devices/+/+`, narrowed to `<prefix>/devices/<id>/<room>` when
  `--device`/`--node`/`--room` is given, and the topic parser still accepts
  the old shape. Regression tests use a real captured tile payload.

## [0.14.0] — 2026-11-01

- The retained read-back family is complete. v0.11.0 read back the global
  settings table, v0.12.0 the per-device config fingerprints, and `mqtt get`
  reads any single topic — but a deployment retains MORE than those two
  families: node online/offline LWTs, telemetry, per-room device sightings,
  companion-computed distances. Until v0.14.0 those were reachable only by
  scraping the `mqtt watch` firehose, and there was no one-call answer to
  "what does this deployment actually have stored on the broker?" One
  command closes that:
  - **`mqtt topics`** — subscribes to `<prefix>/#` for `--duration` seconds
    and inventories every retained topic: one row per topic with its
    **topic family** (classified by suffix shape, prefix-agnostic:
    `global_setting`, `device_config`, `node_setting`, `node_status`,
    `node_telemetry`, `device_sighting`, `raw_device_distance`,
    `companion_location`, `other` — a family only the deployment itself
    knows about still appears, as `other`, so the inventory never silently
    hides state), **payload size** (`bytes` — a size-of-state number you
    can diff between brokers), and the **parsed payload** (JSON where it
    parses, raw string otherwise, never raises). Retained state only —
    in-flight traffic on the same topics is not stored state and is never
    inventoried, exactly like `mqtt settings` / `mqtt devices`. Secret
    setting values are redacted by default (`--reveal` opts out, matching
    `mqtt settings`); `--family` narrows to one family; `--topic` overrides
    the subscription filter (the view still scopes to the prefix, so a
    foreign-prefix record can never pollute the inventory). Nothing
    retained is a human hint + exit 0, following `mqtt devices`.
  - Under the hood: two pure helpers in `core/mqtt.py`. `classify_topic`
    matches the family by *marker segments* (`settings`, `rooms`,
    `devices`, `companion`) searched from the right, so any topic prefix
    classifies identically — the harness only ever assumes a topic prefix
    for constructing, never for reading; the writing shapes
    (`/set`, `/config`) are decided first, so a bare status/telemetry
    suffix can never shadow a write. `topics_view(records, prefix=...)`
    folds `retained()` + `latest_by_topic` semantics into sorted
    `{count, families, topics}` rows and tells the same story as the
    dedicated read-backs: for any record collection, `topics_view`'s rows
    for the settings families equal `settings_view`/`device_configs_view`
    (pinned by a pairing test).
  - Unit-tested in `test_core.py` (`TestClassifyTopic`,
    `TestTopicsView` incl. agreement with the family views); CLI behaviour
    pinned in `test_full_e2e.py` (`TestMqttTopicsE2E`: JSON snapshot,
    parsed payloads + sizes, secret redaction / `--reveal`, `--family` and
    `--topic` filters, `--prefix` scoping, human table, nothing-retained,
    missing-broker abort, `--help`; `TestMqttTopicsWorkflow`:
    `set-node` + `set-global` + `set-device` all verified in one inventory
    call over an in-memory broker, `--no-retain` write never inventoried,
    inventory agrees with the dedicated read-backs).
- Docs updated: both READMEs, both SKILL.md copies (kept byte-identical),
  TEST.md, CLAUDE.md.

## [0.13.0] — 2026-10-25

- The MQTT presence family gains its signal half: **`mqtt sightings`**.
  `mqtt distances` listens on `<prefix>/rooms/+/devices/+` and answers "at
  what *distance* does each room see this device?" — but ESPresense also
  publishes a full JSON sighting per room per device on
  `<prefix>/rooms/<room>/devices/<id>` (rssi, distance, expected rssi),
  and until now those fields were only reachable by scraping the
  `mqtt watch` firehose. That rssi/exp_rssi half is the evidence an
  operator needs when tuning a room's `rssi@1m` calibration: a room can
  report a plausible distance while barely hearing the device at all.
  - `mqtt sightings [--device <id>] [--room <id>] [--duration N] [--prefix P]`
    listens on the **same topic filter** as `mqtt distances` and aggregates
    the JSON sightings: per (device, room) — sample count, min/max rssi,
    min/max distance, the latest full payload and `last_ts`; per device —
    `strongest` (the room whose latest rssi is best, which is *not* always
    the closest room) and `closest` (smallest latest distance). The rows
    view is ordered closest-first with both facts flagged, so "is the
    kitchen hearing me or guessing me?" is one command away.
  - Parsing follows the house rules: `_parse_sighting_topic` matches only
    the exact bare 4-segment shape, so `.../distance`, `.../distance_raw`,
    telemetry, status and settings topics folded into the same collection
    can never become sightings (a bare-number distance payload is
    deliberately not a sighting); `parse_sighting_payload` normalises
    firmware spelling drift (`expRssi`→`exp_rssi`, `adjRssi`→`adj_rssi` à la
    `parse_telemetry_payload`), coerces numeric strings, passes unknown
    keys through so a newer firmware's extra fields stay visible, and
    rejects anything that is not a JSON object.
  - Unit-tested in `test_core.py` (`TestParseSightingPayload`,
    `TestSightingTopicParsing`, `TestAggregateSightings` incl.
    strongest≠closest and rssi-less/distance-less devices,
    `TestSightingsRows`, `TestSightingsSnapshot`); CLI behaviour pinned in
    `test_full_e2e.py` (`TestMqttSightingsE2E`: missing-broker abort, JSON
    snapshot, `--device`/`--room`/`--prefix` filters, human signal table,
    nothing-heard line, `--help`; `TestSightingsWorkflow`: sightings and
    distances agree on which devices were seen in which rooms, and the
    human table covers every device the JSON snapshot reports).
- Docs updated: both READMEs, both SKILL.md copies (kept byte-identical),
  TEST.md, CLAUDE.md.

## [0.12.0] — 2026-10-19

- The retained read-back family is complete. v0.11.0 gave `mqtt set-*` its
  verify twin for global settings (`mqtt settings`) and one-off topics
  (`mqtt get`), but the per-device fingerprints — `mqtt set-device`'s
  retained `espresense/settings/<id>/config` messages, which nodes and the
  companion re-apply at startup — still needed one `mqtt get` call per
  device to verify a push. One command closes that loop:
  - `mqtt devices` — reads every retained `<prefix>/settings/+/config`
    off the broker in a single listen and returns the fleet's device
    config table: `{prefix, count, ids, devices}` with payloads parsed
    (JSON comes back an object via the same `parse_payload` as everywhere
    else; a raw string stays a string, never raised on). `--device <id>`
    narrows to one fingerprint and **exits 1 while it was never retained**
    — the `mqtt settings --key` gating shape — so it gates a push:
    `mqtt set-device apple:1005:9-12 '{"name":"Jon Watch"}' && \
    mqtt devices --device apple:1005:9-12`. Nothing retained is a human
    hint plus exit 0 (they may all have been sent `--no-retain`).
- Under the hood: one new pure helper in `core/mqtt.py` —
  `device_configs_view(records)` folds `watch()` records by the `*`
  segment with the same literal topic-shape match as `settings_view`
  (`<...>/settings/<id>/config` only), so a global
  `<prefix>/settings/<key>/set` record and a per-node
  `<prefix>/rooms/<id>/<key>/set` record can never misattribute a device,
  even folded into the same collection. Callers filter with the existing
  `retained()` first — a live in-flight write is not stored state — and the
  read-back composes with `latest_by_topic` for same-topic updates.
- Unit-tested in `test_core.py` (`TestDeviceConfigsView`: shape matching,
  neighbour-family isolation, malformed/empty topics, retained-only
  composition, `latest_by_topic` composition); CLI behaviour pinned in
  `test_full_e2e.py` (`TestMqttDevicesE2E`: parsed dump, in-flight
  exclusion, human lines, `--device` present/absent + exit 1,
  nothing-retained, missing-broker abort, custom prefix, `--help`; and
  `TestMqttDeviceReadbackWorkflow`, which runs
  `mqtt set-device` → `mqtt devices` / `mqtt get` against the same
  in-memory retained store as the v0.11.0 workflow — proving the settings
  and device-config families never bleed into each other's read-back and
  a `--no-retain` write never becomes stored state).
- Docs updated: both READMEs, both SKILL.md copies (kept byte-identical),
  TEST.md, CLAUDE.md.

## [0.11.0] — 2026-10-12

- The MQTT write half finally has its read-back twin. `mqtt set-*` publishes
  settings as **retained** messages — that is how the companion and the nodes
  re-apply them at startup — but until now the only ways back to those values
  were the companion REST API (`companion settings-get`, unreachable in
  exactly the degraded scenario the MQTT route exists for) or eyeballing the
  `mqtt watch` firehose. Two commands close that write→verify loop:
  - `mqtt settings` — reads every retained `espresense/settings/<key>/set`
    straight off the broker and reports the deployment's durable knob
    settings, parsed (`gps` comes back an object, `expiration` an int,
    `telemetry` a bool — same parse as everywhere else) with secrets
    (`mqtt.password`, tokens — anything matching `settings.SECRET_HINTS`)
    redacted unless `--reveal`. `--key <k>` narrows to one key and exits 1
    when that key was never retained, so it gates a sequence:
    `mqtt set-global expiration 300 && mqtt settings --key expiration`.
    This is the broker-side twin of `companion settings-get`: one is the
    companion's in-memory view, the other what a restart re-applies.
  - `mqtt get <topic>` — reads back any single topic, not just the settings
    family: retained node status, device config fingerprints, whatever the
    deployment stores. Reports `retained: true/false` (with a warning when
    the newest message wasn't retained — it would not survive a restart)
    and exits 1 when the topic produced nothing, the `devices whereis`
    gating shape.
- Under the hood: `mqtt.watch()` records now carry `retain` (True for
  broker-reserved messages delivered at subscribe time); new pure helpers in
  `core/mqtt.py` do the aggregation with no I/O — `parse_payload` (JSON where
  it parses, raw string otherwise, never raises on firmware weirdness),
  `retained` (drops in-flight traffic: a live message must never be mistaken
  for stored state), `latest_by_topic` (a retained value beats a newer live
  one on the same topic) and `settings_view` (matches the literal
  `<...>/settings/<key>/set` shape, so a per-node `rooms/<id>/<key>/set`
  record can never misattribute a key).
- Unit-tested in `test_core.py` (`TestParseMqttPayload`,
  `TestRetainedFilter`, `TestLatestByTopic`, `TestMqttSettingsView`,
  `TestWatchCarriesRetainFlag`); CLI behaviour pinned in `test_full_e2e.py`
  (`TestMqttSettingsE2E`, `TestMqttGetE2E`) and the
  publish → read-back arc in `TestMqttReadbackWorkflow`, which runs
  `mqtt set-global → mqtt settings / mqtt get` against an in-memory retained
  store with real MQTT `+`-wildcard matching and asserts a `--no-retain`
  write never becomes stored state.
- Docs updated: both READMEs, both SKILL.md copies (kept byte-identical),
  TEST.md, CLAUDE.md.

## [0.10.1] — 2026-10-05

- CI: the Security Scan "Ruff Lint" job no longer fails on a transient
  runner-network error. The step installed ruff with a single `pip install`,
  so one flaky `IncompleteRead` mid-download (run 37198709221) aborted the
  whole job. The install now retries up to three times with a 60 s read
  timeout and linear backoff before giving up. No lint findings changed,
  no code changed.

## [0.10.0] — 2026-10-04

- Device distance calibration, end to end. Wrong `rssi@1m` values are the
  #1 cause of "everything is 2 rooms over" in an ESPresense deployment, and
  the harness could describe the calibration matrix (`calibration get /
  summary`) but not produce or apply a corrected value. Two routes to the
  same number now close that loop, feeding one durable sink:
  - `node calibrate <ip> <device> <metres>` — the firmware web UI's
    calibration button, finally at the shell. With the device held at a
    known distance, it calls the firmware's own
    `GET /calibrate?name=<device>&distance=<m>`; the node recomputes that
    device's `rssi@1m` from its *current* reading. The result lives in node
    state only, so the command output says so and points at the durable
    sink.
  - `calibration compute <rssi> <metres> [--absorption N]` — measured a
    reading yourself (or from a pasted node report)? This pure-maths command
    (no node, companion, or broker needed) inverts the firmware's
    log-distance model: `rssi@1m = rssi + 10·n·log10(d)`, where `n` is the
    `absorption` setting (default 2.0). RSSI is negative, so it takes signed
    positionals under the same `COORD_SETTINGS` handling as `rooms move` —
    `calibration compute -76.5 1.4` works.
  - The durable sink both feed: `node config-set --rssi-at-1m` (per-node
    device config) and `devices add-to-config --rssi-at-1m` (config.yaml).
  - New pure `core/calibration.compute_rssi_at_1m(rssi, distance,
    absorption)`; new `core/node_direct.NodeClient.calibrate`, parsing the
    firmware's response defensively (JSON or raw text) exactly like
    `info()` does, since firmware versions answer differently.
- Unit-tested in `test_core.py` (`TestComputeRssiAt1m`: identity at 1 m,
  formula inversion against `10·n·log10(d)`, absorption scaling, sub-metre
  readings imply a *lower* rssi@1m, ValueError guards, string inputs;
  `TestNodeCalibrate`: request params, HTTP error → `NodeError`, bad-JSON
  fallback, guards); CLI behaviour pinned in `test_full_e2e.py`
  (`TestNodeCalibrateE2E`, `TestCalibrationComputeE2E`) and the measure →
  calibrate → persist arc in `TestCalibrationWorkflow`, which asserts the
  value `compute` emits is exactly what `node config-set --rssi-at-1m`
  receives and that a 1 m reading round-trips untouched.
- Docs updated: both READMEs, both SKILL.md copies (kept byte-identical),
  TEST.md, CLAUDE.md.

## [0.9.0] — 2026-09-28

- `config diff` — proof that the companion is actually running the deployed
  config.yaml. The harness's #1 gotcha has always been that the companion
  reloads config.yaml only on start, so `companion config-push` without
  `--restart` silently leaves it running the old config — and until now the
  only way to notice was devices behaving oddly. `config diff` compares the
  companion's running view (`GET /api/state/config`) with the deployed file
  — from the pod via kubectl, or from a local file with `--file` — and
  reports every difference as a dotted path (`mqtt.timeout`, `rooms[0].points[1]`,
  ...). `+` lines are the smoking gun for a push the companion never picked
  up: present on disk, absent from the running view. `--against <file>`
  swaps the companion side for another local file, so two drafts can be
  compared offline with no companion, no kubectl, no cluster. Secret leaves
  (`mqtt.password`, tokens — anything matching `settings.SECRET_HINTS`) are
  redacted on both sides, because this output lands in transcripts. Exits 1
  when differences exist, so it gates a restart:
  `cli-anything-espresense config diff || cli-anything-espresense companion restart`.
- New pure `core/config_yaml.diff_configs(a, b, redact_secrets=True)`: dicts
  recurse by key, lists recurse positionally (`[i]` paths) so a reordered
  list reports per-element changes — honest, and documented as slightly
  noisy. `a` is the running/against side, `b` the on-disk side, so
  "pushed but not picked up" reads as `kind: added`. It works on plain
  dicts and on ruamel's CommentedMap/CommentedSeq alike, and is pure —
  the CLI command owns all transport.
- `config doctor` validates ONE config structurally; `config diff` compares
  TWO configs against each other. They compose: `doctor --file` gates a
  push, `diff` then verifies the push landed.
- Unit-tested in `test_core.py` (`TestConfigDiff`: empty/identical docs,
  scalar and nested changes, added/removed keys, list element and length
  changes, container-type changes, secret redaction including list-index
  paths, `redact_secrets=False`, ruamel documents); CLI behaviour pinned in
  `test_full_e2e.py` (`TestConfigDiffE2E`: identical JSON, drift + exit 1,
  push-without-restart detected as `added`, redaction in JSON, human
  output lines, offline `--against` file-vs-file, companion-unreachable
  abort without traceback, `--help`) and a cross-command workflow in
  `TestConfigDiffWorkflow` asserting that a push with `--restart` yields an
  identical report, a push without one reports drift, and `config diff`'s
  left side is exactly what `companion config-get` returns.
- Docs updated: both READMEs, both SKILL.md copies (kept byte-identical),
  TEST.md, CLAUDE.md.

## [0.8.0] — 2026-09-19

- `history heatmap` — fleet-level room-usage analytics. `history trail`
  (v0.6.0) answers "where has *this one device* been?"; the question that was
  still a hand-rolled script is "which rooms actually get used, by how many
  devices, for how long?" — the question you need answered when validating
  sensor placement or arguing about which rooms justify their node. The new
  command fetches history for every tracked device (or just the
  `--device <id>` ids you pass, repeatable) and folds all of it into one
  usage table per room: point count, visits (a room re-entered counts once
  per visit), dwell `seconds` (sum of each visit's first→last-seen span — a
  documented lower bound, since it only spans sampled points) and the
  devices that visited, sorted most-used first. `--start/--end/--limit`
  match `history trail` (`--limit` applies per device); `--json` emits the
  full snapshot; human output is a summary line plus the room table. Rows
  without a room attribution stay in a `room: null` bucket that sorts last
  and never counts as a visit or a device, so point counts stay honest.
- New pure `core/history.heatmap(history_by_device)` aggregator: it folds
  each device's rows through the existing `trail()` segment rules and merges
  the segments, so the per-device and fleet views agree by construction.
  Non-numeric timestamps contribute 0 seconds instead of corrupting the
  total; the only transport is the history fetch the CLI command performs.
- Unit-tested in `test_core.py` (`TestHistoryHeatmap`: empty input, visit
  counting across re-entries, multi-device merging with both row spellings,
  sort order, unattributed bucket, non-numeric timestamps); CLI behaviour
  pinned in `test_full_e2e.py` (`TestHistoryHeatmapE2E`: device discovery
  via `/api/state/devices`, `--device` skipping the discovery call, per-device
  `--limit`, empty-history message, human table) and a cross-command workflow
  in `TestRoomUsageWorkflow` asserting `history trail` and `history heatmap`
  attribute the same rooms and visit counts to the same device.
- Docs updated: both READMEs, both SKILL.md copies (kept byte-identical),
  TEST.md, CLAUDE.md.

## [0.7.0] — 2026-09-12

- `mqtt telemetry [--node <id>] [--duration S] [--prefix P]` — node health
  snapshot. Every ESPresense node publishes a JSON health report (uptime,
  free memory, wifi RSSI, IP, firmware version) on
  `<prefix>/rooms/<node>/telemetry`; until now the only way to see it was
  scraping the raw `mqtt watch` firehose by eye. This listens for the window
  and aggregates per node: sample count, worst-case readings over the window
  (max `uptime`, min `free_mem`, min `rssi` — the values that matter when a
  node is reboot-looping or leaking memory) and the most recent full payload
  under `latest`, with the tightest node flagged in `lowest_free_mem`.
  `--json` emits the full snapshot; human output is a per-node health table.
- New pure `core/telemetry.py` functions: `parse_telemetry_payload`
  (normalises firmware key spellings `freeMem`→`free_mem`, `ver`→`version`;
  passes unknown keys through so a newer firmware's extra fields stay
  visible; rejects anything that is not a JSON object or has a non-numeric
  string in a numeric field so one malformed publisher cannot corrupt a
  snapshot), `aggregate_node_telemetry`, `telemetry_rows` and
  `telemetry_snapshot`. All aggregation is pure over collected `mqtt.watch`
  records — only the `watch` call touches the broker — so it is
  unit-testable without a broker, like `distances`/`node-status`.
- Unit-tested in `test_core.py` (`TestParseTelemetryPayload`,
  `TestAggregateNodeTelemetry`, `TestTelemetryRows`, `TestTelemetrySnapshot`);
  CLI behaviour pinned in `test_full_e2e.py` (`TestMqttTelemetryE2E`) and a
  cross-command workflow in `TestNodeHealthWorkflow` asserting `mqtt
  telemetry` and `mqtt node-status` tell the same story about which nodes
  exist.

## [0.6.0] — 2026-09-06

- `history trail DEVICE_ID` — movement summary for one device, built from the
  same `/api/history/<id>` rows as `history get` (which stays the raw
  firehose). Folds the rows into consecutive room segments — one per visit,
  not one per room — each with first/last-seen timestamps and a point count,
  plus the overall first/last seen and the list of rooms visited in order.
  `--start/--end/--limit` match `history get`; `--json` emits the full
  summary. Accepts both row spellings the companion has shipped
  (`roomName`/`room`, `unixTs`/`ts`/`timestamp`); rows without a room
  attribution stay as `room: null` segments so point counts stay honest but
  don't count as visits.
- New pure `core/history.trail(rows)` aggregator, unit-tested without a
  companion in `test_core.py::TestHistoryTrail`; CLI behaviour pinned in
  `test_full_e2e.py::TestHistoryTrailE2E` and a
  get/trail-consistency workflow in `TestHistoryWorkflow`.

## [0.5.0] — 2026-09-06

- Updated `claude.md`, `test.md`. (2 files changed, 5 insertions(+), 4 deletions(-))

## [0.4.0] — 2026-09-06

- Updated `claude.md`, `test.md`. (2 files changed, 5 insertions(+), 4 deletions(-))

## v0.3.0 — live presence queries

The harness could configure an ESPresense deployment end to end but could
barely *query* it: the everyday operational questions of a presence system
were only reachable by hand-rolling `mqtt watch` and scraping raw history
rows. v0.3.0 makes them first-class commands (all `--json`-capable):

- `devices whereis DEVICE_ID` — last known position of one tracked device
  (room, floor, coordinates, when) from the companion's history API; exits 1
  with `{"found": false}` when the device has never been seen, so it gates a
  script the way `rooms locate` does.
- `devices occupancy [--floor F] [--show-all]` — which tracked devices are
  currently in which room, grouped from the companion's live device list,
  with unplaceable devices surfaced separately.
- `mqtt distances [--device ID] [--node ID] [--duration S]` — subscribes to
  `<prefix>/rooms/+/devices/+` for a bounded window and aggregates it: per
  device and node, the most recent distance plus min/max/sample count, with
  the closest node flagged. The readable counterpart to `mqtt watch`.
- `mqtt node-status [--duration S]` — which nodes report online/offline on
  the retained `<prefix>/rooms/<node>/status` topic.

Core:

- new `core/telemetry.py`: `whereis`, `distance_snapshot` /
  `aggregate_distances` / `nearest` / `distance_rows`,
  `status_snapshot` / `aggregate_status`, `occupancy`, and
  `parse_distance_payload` (accepts both the bare-number and
  `{"distance": ...}` payload shapes nodes have shipped). All aggregation
  is pure over collected records, so it is unit-testable without a broker;
  only the `mqtt.watch` calls touch the network.

Also fixed in passing: `mqtt watch` was documented everywhere but its
`@mqtt.command("watch")` registration had been lost, making the documented
command unreachable — restored (and now pinned by a workflow test).

## v0.2.0 — global settings, both transports

The companion's deployment-wide settings were the last major surface the
harness could not touch. They are *not* config.yaml — the companion keeps
them in its own state (telemetry cadence, device expiration, availability
timeout, the GPS origin, include/exclude filters) and serves them at
`GET/POST /api/settings`, mirrored on the retained MQTT topic
`espresense/settings/<key>/set`. Neither transport was reachable before.

New commands (all `--json`-capable):

- `companion settings-keys` — the known global setting keys with the value
  kind each wants, so an agent can discover spellings before writing.
- `companion settings-get [--section KEY] [--reveal]` — read the full
  mapping or one key; secrets redacted by default.
- `companion settings-set KEY VALUE [--type …]` — coerce and POST one key;
  applied immediately by the companion (no `--restart`, and no `--file` —
  these settings have no YAML home).
- `mqtt set-global KEY VALUE [--retain/--no-retain] [--prefix]` — the
  broker-side twin; the retained message is re-applied at startup.

Core:

- new `core/global_settings.py`: `fetch` (redacted read), `update` (coerce
  via the same coercion `settings set` uses, with the key's declared kind as
  the default), `describe`, and `KNOWN_SETTINGS`.
- `core/mqtt.py` gained `publish_global_setting()`; the payload
  stringification the publish helpers share was factored into `_stringify`.

Docs, tests: unit tests for the new module and the MQTT helper, E2E tests
for all four commands, README/SKILL.md/CLAUDE.md updated. Version 0.1.0 →
0.2.0 (MINOR: new commands).
