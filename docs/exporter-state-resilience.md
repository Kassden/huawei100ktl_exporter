# Exporter resilience: local release preparation

Scope: exporter source only on fix/exporter-state-resilience, based on b5e731e. No push, deployment, Pi access, production mail or field fault drill was performed. Preserve existing untracked manuals, contracts and .mega artifacts.

## Alarm contract and cutover

Exporter variables: ALARM_INGEST_URL and ALARM_INGEST_TOKEN, both unset by default. Both unset preserves legacy Influx-only deletion. Any partial configuration retains alarm rows rather than silently falling back. Enabling inbox delivery requires the durable spool. URL must be HTTPS; redirects are refused. Token is a provisioned per-device Bearer credential, never the global dispatch secret.

Cloud counterpart reported by parent: ALARM_INBOX_ENABLED feature flag and ALARM_INGEST_CREDENTIALS_JSON credential mapping. Cloud owns tenant/site/device assignment, 90-day retention, exclusive cutover, deduplication, catch-up evaluation and terminal completion guards. Verify those cloud changes independently before enabling exporter delivery.

POST /api/solar/alarm-ingest uses:

```json
{"schemaVersion":1,"events":[{"eventId":"<64-character spool payload SHA256>","sourceTime":"<original UTC source time>","eventType":"alarm_transition","sourceField":"alarm_1","sourceBit":0,"previousValue":0,"currentValue":1,"alarmCode":2001,"severity":"major","initialActive":false}]}
```

Events are capped at 100 per call; optional fields are omitted when absent. State transitions use eventType=state_transition. initialActive=true means active at first valid observation, with no invented previous value or onset. Neither site nor device nor tenant is supplied as authorization. Only HTTP 200 with a valid acceptedEventIds string array acknowledges the listed IDs; unknown IDs are ignored. Connect/read timeouts are 5/10 seconds. Every retry uses the same stored payload hash. Existing retained alarm rows automatically use that same identity without rewriting source data. Already deleted historical events cannot be recovered here.

Influx must verify every required field before deletion. Verified alarms additionally require inbox acknowledgment when enabled. Receipt state is durably recorded in collector_state under alarm_receipt:<hash>; final deletion and receipt cleanup share a transaction. A crash before deletion causes an idempotent retry. Failed receipt leaves acknowledged rows, with a 60-second retry delay; reopening SQLite resumes them. Influx verification may be repeated after restart; no inference of success from HTTP acceptance.

## Health and storage

Local health remains additive. components.data_collector.dimensions schemaVersion=1 includes collector, modbus, identity, telemetry (no_data/live/stale), clock, sourceTime and missingCriticalFields. field_observations records current presence/source time; last_valid_alarm_observations preserves dated last-valid registers across missing reads and restart. Critical fields: active_power, inverter_state, device_state, alarm_1/2/3. Missing optional fields remain independent.

Clock synchronization is synchronized only with the systemd timesync synchronized marker; otherwise unknown. A wall/monotonic discrepancy over 120 seconds latches clock_invalid until a new systemd synchronization marker is observed; jumping back does not clear it. This does not independently validate a host whose clock was already wrong at process start, nor prove alternative NTP daemons synchronized it.

exporter_health measurement uses existing site_id/device_id tags and source observation timestamp. Fields include schema_version, collector/modbus/clock/identity, missing_critical JSON, last_collection_at (actual source time or no_data), and spool counts/bytes/free space/rejections. Emit on dimension changes or every 300 seconds; health rows share spool capacity accounting. Historical heartbeat replay is historical evidence; cloud readers must use its source time and last_collection_at. Local diagnostics remain readable if enqueue fails. /health reads cached delivery state and makes no new cloud probe.

pending, acknowledged and quarantined counts remain independent. Quarantine or accepted-unverified backlog prevents a false healthy cloud-delivery status, with distinct repair/readback reasons. Without a verified upload, fresh pending data reports buffering and an empty queue reports unknown. Storage state is writable/high_water/rejecting, with measured bytes/free space and persisted rejected count. WAL/FULL remains required. No committed outstanding rows are evicted.

Identity cleanup deletes at most 500 unreferenced point identities per drain (hard cap 1000), only 90 days after first local observation. All pending/acknowledged/quarantined references are protected. SQLite pages are reused; database files need not shrink. Under capacity pressure, a TRUNCATE WAL checkpoint runs outside collection transactions before capacity guards. Busy reader-pinned WAL remains counted; reusable WAL no longer permanently blocks an empty queue. Disk-free guards and FULL remain unchanged. No routine VACUUM. No replay/conflict protection is promised outside the 90-day unreferenced horizon. Schema stays version 1: only additive collector_state keys, no destructive migration.

## Delivery, bus and lifecycle

Typed write outcomes distinguish accepted, auth, retryable, split and invalid. Only explicit point diagnostics on HTTP 400/422 permit bounded bisection/quarantine. 413 splits; isolated oversized rows remain retryable. 401/403 never quarantine. Retry-After numeric seconds are bounded to 5–3600 seconds. Each isolation pass has a 15-request budget. Valid sub-batches become acknowledged and verify on the next drain even if a neighbor fails. Payload/reason of isolated invalid points remain repairable in quarantine.

Bus locks are shared by endpoint/serial port within the event loop, including separate API and collector client instances. Transaction timeout includes lock wait, connect and response; writes are never automatically repeated after uncertainty. Collection has a 45-second budget, identity refresh a separate 20-second hourly budget while incomplete. Only the documented contiguous PV register range is batched; block failures fall back to individual reads under the collection budget. Other registers retain individual isolation. Explicit monotonic checks before/after every read (including block fallback) propagate timeout even when PyModbus translates cancellation into an ordinary exception. Shutdown pauses scheduling, waits for tracked active jobs, then closes dependencies; failed/stopping lifecycle takes precedence over the running boolean; durable pending/alarm-only work stays for restart. Legacy memory writes and health ping are offloaded from the event loop.

Requirements: Python 3.11+ (asyncio.timeout); pymodbus>=3.10.0,<4 for device_id. Local installed/tested version: 3.13.0; influxdb-client 1.50.0. Driver deployment versions were not inspected. PyModbus documents application serialization at https://pymodbus.readthedocs.io/en/latest/source/client.html. Tailscale CLI reference: https://tailscale.com/docs/reference/tailscale-cli. Unsupported/malformed evidence fails closed; target Tailscale version remains a commissioning check.

Watchdog checks exporter JSON status plus a source timestamp no older than 180 seconds, Running/Self.Online tunnel predicates and actual netcheck fields. Curl body limit is 64 KiB and probes have deadlines. Healthy netcheck evidence is reused for at most 300 seconds while the tunnel remains online; it does not suppress local tunnel checks. NeedsLogin is auth_required. Expose monitoring/backoff/settling phases, settling_until and budget reason; consume action budgets before side effects. The displayed settling_until is current UTC plus remaining monotonic duration on the same boot, so wall-clock steps cannot leave a past deadline during settling. Same-boot cooldown uses monotonic duration plus persisted boot identity; cross-boot reconciliation uses conservative UTC age. Existing physical recovery settings/caps remain unchanged; no hardware topology was qualified here.

Gzip is enabled on the Influx client. Sampling/upload cadence, WAL/FULL and field verification remain unchanged. No measured cellular saving is claimed.

## Read-only traffic measurement

On a separately authorized replica/target, run `python scripts/traffic_snapshot.py eth1 > before.json` and later `python scripts/traffic_snapshot.py eth1 --before before.json > after.json`. Measure bounded healthy, outage and replay intervals separately. Snapshot tailscale0 too; interface totals include background traffic and are not per-process attribution. Counter reset or boot/interface change invalidates the comparison. Never claim the supplied 99% savings without measured results. Script reads sysfs only; it does not modify interfaces or counters.

## Backup, install and rollback preparation only

Local tested backup tool: `.venv/bin/python scripts/spool_backup.py EXISTING_DATABASE NEW_BACKUP_PATH`. It opens the source read-only, uses SQLite online backup while an exporter owns the spool, refuses an existing destination, creates mode 0600, and returns a separately read-back integrity/schema/row/state-count manifest. It does not install code, stop a service or restore any database.

Rollback compatibility rule: when dual-destination alarm delivery is enabled, never revert to a version that can delete alarm rows after Influx verification alone. Roll back only to a tested version supporting inbox receipts, or retain durable collection and pause drain while preparing a forward fix. A database backup is recovery evidence, not permission to overwrite newer collected data.

1. Before any authorized target work, capture exact exporter/Tailscale/Python/PyModbus versions, effective systemd unit/drop-ins, config variable names (redact secrets), source timestamps, health and SQLite integrity/schema/row counts. Record the management recovery route and rollback timer. No such target work is authorized by this local change.
2. Take an online SQLite backup with the existing TelemetrySpool.backup API, using the current owner's open connection; verify backup integrity, schema, pending/acknowledged/quarantined counts, alarm baseline and receipts. Do not open a competing spool owner or copy only the DB while WAL is active. A stopped-owner SQLite backup is an alternative in an approved service window.
3. Install cloud additive reader/inbox first, verify per-device scope and deduplication with internal fixtures, then prepare exporter code/venv/config. Keep ingest variables disabled until cloud receipt tests pass. Record current code/config for rollback. Do not overwrite the database during installation.
4. On separately authorized installation, use a bounded rollback timer and read back the effective unit, code hash, health dimensions and oldest/verified source times. Validate observer/auto recovery explicitly; no physical disconnect of the sole management link.
5. Roll back compatible code/config only; retain the newer database, WAL, receipts and baselines. Never restore a historical database over newer committed observations. Validate day/night and controlled outage replay on a replica before commissioning.

## Local evidence and remaining verification

Run `.venv/bin/python -m unittest discover -s tests -v`. Tests cover malformed/stale/NeedsLogin evidence, durable queue rollback, 90-day referenced identity retention, rejection restart, invalid-point isolation/auth protection, initial-active/missing-register alarms, two-destination receipt restart, shared bus access, stalled writes, PV block fallback, bounded heartbeat, shutdown ordering and gzip configuration.

Local SIGKILL integration uses a temporary database and a separate local Python process. It commits sample/baseline/acknowledgment/receipt in WAL/FULL, kills without close/checkpoint, reopens and checks retained rows/state plus integrity. This proves process-crash persistence on the local filesystem; it does not simulate hardware power loss, filesystem/controller cache loss or Pi storage behavior.

Remaining external gates: parent independent review; cloud credential/feature-flag/exclusive-cutover tests; real HTTPS inbox and gzip compatibility; target versions/topology/time-sync verification; measured interface traffic; migration backup/readback on target; replica hardware power interruption and safe operational day/night observation. No production readiness or deployed parity is claimed.
