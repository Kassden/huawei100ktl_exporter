# Exporter explicit operational states

Local implementation on `fix/exporter-state-resilience`. No deployment or field
recovery is established by the local tests. Physical fault cause remains unknown.
Sampling, string fields/tags, SQLite WAL/FULL, cloud readback before deletion and
alarm inbox receipts are preserved.

## Watchdog persisted contract (schema 3)

`recovery` persists phase, action, result, reasons, command outcomes and detail.
Phases: monitoring, migrated, observe, auth_required, action_in_progress, settling,
cooldown, budget_exhausted, blocked. Results: not_attempted, legacy_unknown,
unknown, interrupted_unknown, skipped, failed, command_succeeded. Command success
never means the network or hardware recovered. Probes establish separate evidence.
`physical_cause` is unknown. Exact gating reasons are returned and persisted;
configuration, thresholds, each cooldown, each hourly/daily budget and prerequisite
recovery are separate reasons. USB topology/identity/power guards still run before
any destructive command; their skipped result includes the concrete guard failure.
Action methods return structured result/reason/detail evidence. Display wording
does not select the machine outcome; an invalid action return blocks recovery as
unknown rather than guessing success from a message prefix.

An exclusive file lock serializes evaluation and reloads changed disk evidence.
Action intent is fsynced before commands, budget consumption before recovery side
effects, and outcomes after commands. Atomic replacement also fsyncs the directory.
Interrupted actions and command timeouts remain unknown and block automatic
recovery across restart. Missing initial files initialize normally; corrupt,
invalid or unsupported state fails closed, retains a named block, and cannot
silently replenish budgets. Exact rejected file bytes are retained as base64 in
`rejected_state_bytes_base64` when a block record replaces invalid state. Legacy state retains its counters/history and records
legacy_unknown outcome. Invalid enums, timestamps, clocks and counters are blocked.

Both constructor snapshot reads and evaluation use the same exclusive lock;
snapshot and signature cannot straddle another evaluator's save. Budget history
uses the persisted `budget_clock` elapsed-time axis, not UTC: its anchor's wall
value plus monotonic elapsed duration in the same clock domain. Appends and
hourly/daily expiry use that axis. Uncomparable clock domains conservatively
reanchor all retained entries for full windows. Missing boot identity uses a
process domain, never an assumption that two unknown boots share a clock.
Schema 1/2 budgets migrate conservatively; schema-2 readers reject schema 3 rather
than interpreting elapsed-time budget coordinates as UTC. Pause the timer before
any rollback and retain this state; do not downgrade to a reader that ignores the
schema. The current recovery has no action when none is being performed/settled;
`last_action` holds explicitly historical start/completion times and outcome.

Same-boot settling uses monotonic elapsed time. Wall clock discontinuities block
automatic actions rather than expire budgets incorrectly. At boot change or legacy
migration, recorded action clocks and budget entries without comparable clocks
conservatively restart their full windows; they are never discarded on an RTC jump.
Observe mode never performs recovery commands. Existing thresholds/limits and USB
identity, interface topology and shared-power guards remain in force.

### Human reconciliation of a block

Stop the watchdog timer/service locally on the target through the separately
approved operational procedure before changing its state. Preserve a byte-for-byte
copy of the original state, event log and available command/system journal evidence.
Do not delete or empty the state to clear a block. Determine whether the recorded
action actually ran and whether power-on timers remain armed; absence of evidence
means unknown. Reconcile a schema-3 state retaining all known counters, history and
last-action clocks, with a documented manual-review reason and an allowed result.
For uncertain/missing budget evidence, reserve the full configured hourly/daily
budgets and restart the cooldowns conservatively. Clear `recovery_blocked` only
following that reconciliation, write through atomic replacement with file and
directory fsync, validate in observe mode, and review the readback before enabling
auto again. These are instructions, not operations performed by this change.

## Writer and delivery

Influx `is_initialized()` means local client and synchronous writer resources exist;
initialization needs no successful network ping. All E callers use this name.
Lifecycle: uninitialized, initializing, configuration_missing,
initialization_failed, initialized, closed. Delivery evidence: unknown, writing,
accepted_unverified, verifying, verified, not_visible, readback_error, write_failed.
Acceptance and readback timestamps are separate. Empty batches supply no new
delivery evidence. Ping health identifies its limited probe scope. Historical
verification is retained after failure/close and cannot imply current reachability.
Public cloud health reports verification age/freshness; evidence older than ten
minutes, future/invalid verification, pending errors and accepted-but-unverified
rows cannot claim healthy delivery. Source freshness remains a separate dimension.

## Adjacent inventory

Collector lifecycle, telemetry freshness, per-field collection quality, identity,
clock synchronization, Modbus response evidence, storage pressure and delivery
remain separate dimensions. Readiness lists concrete blockers: stopped/failed
collector, Modbus other than responding (port open alone is insufficient), stale
collection, missing critical fields, unknown/invalid clock, unavailable or
non-writable storage, or no writer when operating without a spool. Public Modbus
`port_open` is transport evidence; status retains responding/degraded/unverified.
Closing Modbus explicitly sets disconnected.

Identity validation exposes not_required/unverified/confirmed/mismatch separately
from metadata completeness. Cached identity cannot authorize a required serial.
A successful serial observation records current-connection provenance and time,
bound to that client and connection generation. Connect/close changes the
generation, invalidating confirmation; required identity is read again before
buffering after reconnection. Serial change clears prior-device cached metadata
before merging fresh fields. Unreadable current serial retains dated/cache
metadata as unverified and blocks readiness when the expected serial is required.

Alarm baseline exposes uninitialized/partial/initialized and fields_known, derived
from the retained per-field last-valid snapshot. It is persisted atomically with
collection/events and reconstructed for legacy snapshots at startup. Missing
registers never become known zero; first active bits retain previous_value null
and initial_active true, without claiming onset time. Missing count evidence cannot
produce severity none. Alarm inbox configuration exposes opted_out/configured/
invalid_configuration; existing verified readback plus configured inbox receipt
requirements before deletion remain intact. Receipt opt-out remains the existing
explicit compatibility policy.

## Local verification

Run `.venv/bin/python -m unittest discover -s tests`,
`.venv/bin/python -m unittest test_alarm_events` (root contracts), and
`.venv/bin/python -m pip check`. The root `test_influxdb.py` is a live write utility,
not an offline test, and is not executed. Adversarial tests exercise malformed and
future state, interruption, timeout, budget migration, wall steps, partial alarm
baselines, offline initialization, delivery freshness and readiness dependencies.
