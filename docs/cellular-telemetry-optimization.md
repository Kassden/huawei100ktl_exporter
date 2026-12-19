# Exporter sampling policy 1

Local implementation only; no Pi installation or network writes. Upload interval,
batching, SQLite WAL/FULL, readback-before-delete and alarm receipt gates are unchanged.

## Sampling and configuration

`CONFIGURED_PV_INPUTS` is a comma-separated set of physical inputs 1..20. Unset means
all twenty; blank, duplicates and out-of-range entries are rejected. The agreed
site profile is explicitly `2,4,6,8,10,12,14,16,18,20` (ten even-numbered inputs),
shown commented in `.env.example`. Confirm wiring before enabling it. Device
string capacity and measured zero never establish an unused input. Both voltage
and current of each configured input remain measured, including zero.

The collector's safety polling tick is capped at 60 seconds even if the legacy
collection interval is longer. Shorter existing intervals remain supported but
standby reduction requires COLLECTION_INTERVAL=60. Eleven fields are always read
first: active_power, inverter_state, device_state, alarm_1/2/3,
highest_priority_alarm_code and all four severity counters. Connectivity remains
observable through these real Modbus reads, not a successful TCP connection alone.

`STANDBY_SAMPLING_ENABLED=true` permits reduction only when the current cycle has:
32089/device_state exactly 0xA000, 32000/inverter_state exactly bit 0 alone (1),
absolute active power <=0.1 kW, every alarm bit/code/count known zero, synchronized
clock and current-connection observed serial consistent with cached identity and
any required serial. Unknown bits, unknown enums (including legacy 6), failed
reads, reconnection, clock uncertainty and wake signals select full collection
in the same cycle. No astronomical-night inference is made. Startup always samples
fully. Any incomplete full attempt or expired collection deadline clears the full-sample
timer, including a forced wake attempt following a recent success. Failed enqueue
also clears that timer. Standby cannot intentionally omit a failed field until a
subsequent full attempt completes. Noncritical refresh is scheduled early if the next tick could
exceed NONCRITICAL_INTERVAL (60..300 seconds), so nominal 60-second ticks refresh
at 240 seconds for a 300-second bound. Scheduling/transport outages can still delay
all collection and are exposed as missing/stale evidence, never fabricated samples.

Manufacturer reference: Huawei Digital Power, SUN2000MA Modbus Interface
Definitions, Issue 08 (2024-07-04), inverter registers 32000 and 32089, PDF pages 17 and 22:
[Huawei-authored document, mirrored PDF](https://kopmannebro.se/fibaro/Solar-Inverter-Modbus-Interface-Definitions.pdf).
The model/firmware support table and actual target register behavior still require
commissioning qualification. This conservative profile does not establish support
for every SUN2000 model/firmware. No library for astronomical calculations is used.

## Health contract shared with dashboard D

Existing exporter_health schema_version stays 1. Additive fields:

| Field | Influx field type | Meaning |
| --- | --- | --- |
| sampling_policy_version | integer | 1 |
| configured_pv_inputs | string containing JSON array of integers | Explicit effective configured inputs; all twenty by default |
| intentionally_omitted_fields | string containing JSON array of field names | Only configured noncritical fields deliberately not sampled this cycle |
| sampling_mode | string | full or standby_no_irradiation |

Never include safety fields or unconfigured PV fields in intentionally_omitted_fields.
Local health dimensions expose corresponding native arrays and field_observations
has status measured/missing/not_configured/intentionally_omitted, plus present and
actual sourceTime (null for absent values). Intentional omissions are not read
failures and are excluded from the local complete/partial denominator. Existing
collection quality still reports partial for requested fields that failed. Health
emits on policy/dimension changes and on the existing 300-second heartbeat.
Dashboard D owns freshness qualification, tenant-profile comparison and historical
quality display. Historical health does not authorize suppressing a newer missing
reading. No exporter migration joins a current serial onto historical points.

## Metadata transaction and migration

DEVICE_METADATA_MODE defaults to separate when a durable spool is open. Legacy
mode explicitly retains repeated device_* tags; without a spool legacy mode is
always used. New separate telemetry points carry site_id/device_id and metadata_fingerprint tags.
The hash is attached only when _metadata_payload returns a current-connection
validated payload; cached/unobserved serials, old connection provenance, missing
observation time or serial/payload mismatch produce no version tag and no legacy
identity-tag fallback. The sample and transaction use the same payload instance.
A delayed metadata upload leaves an exact reference, never a substitute current
version. The 64-character version hash replaces repeated identity tags and links only to
the exact device_info version within the same site/device. Unknown/unavailable
versions must remain unknown; never join metadata by current device alone.
Existing stored telemetry/alarm lines are never rewritten. Device metadata reads
retain the startup read and existing bounded hourly refresh while incomplete; no
new periodic complete-identity refresh is introduced. Metadata changes emit when
observed; a new timestamp alone does not create a new version. A failed serial observation cannot
establish fresh metadata. Serial replacement clears old device metadata first.

Additive measurement `device_info`:

- Tags: site_id, device_id, metadata_fingerprint (SHA256 of canonical full fields
  and stable tags). The fingerprint tag distinguishes changes in the same second.
- Fields: the full available device metadata dictionary using original DEVICE_MAP
  names, with numeric values canonicalized as floats and text retained as text.
  Missing metadata is not invented; later enrichment emits a new full payload.
- Timestamp: original UTC metadata observation time, serialized at existing second
  precision, never the retry/upload time. Retained line protocol is immutable.

Metadata row, telemetry, alarm rows/baseline and collector_state fingerprint commit
in one enqueue_collection transaction. State key device_info_emitted:<scope SHA256>
retains fingerprint, original source_ts, full fields/tags and serialized line after
the queue row drains. Rollback advances none of these. Reopening the database and
retrying an unchanged payload emits no duplicate; a changed payload emits a new
record. State is scoped by stable site/device. Old identity-cache state is not an
emission receipt. SQLite user_version remains 1 with additive state keys only.
The existing generic field-by-field source-time readback applies to device_info;
alarm receipt gating remains exclusively on existing alarm rows.

## Reproducible fixture evidence

Run `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B tests/measure_sampling_fixture.py`
from repository root. Canonical output is `docs/sampling-fixture-report.json`, with
SHA256 hashes for implementation and fixture inputs. No network client is called.
Six fixed synthetic samples cover 0..300 seconds inclusive. Independent poll and
serializer cases report register calls, requested registers, and UTF-8 line bytes.
Delivery cases additionally run the real collector enqueue/health serializer into
a disposable SQLite spool and count every queued measurement. They include health
overhead and the initial metadata row; no transport, gzip, TLS or cellular saving
is inferred. Sparse even-input reads use more individual Modbus transactions than
the all-input contiguous block, despite fewer requested registers. Health omission
JSON and mode changes also add bytes; use the inclusive delivery comparison when
assessing the fixture, rather than telemetry-only savings.

Validation: offline unittest discovery, root test_alarm_events, diff whitespace,
and pip check. The local Homebrew Python needs
`DYLD_LIBRARY_PATH=/opt/homebrew/opt/expat/lib .venv/bin/python -m pip check`
to avoid its system Expat loader mismatch; this environment override changes no
installed dependencies. test_influxdb.py is a live-write utility and is excluded.

### Verified local result

Offline discovery: 112 tests passed; root alarm contracts: 11 passed. Dependency
check with the documented loader override passed, as did git diff --check.
The report's source hashes were read back against current files.

| Six-sample fixture | Poll calls | Registers requested | Telemetry + metadata bytes |
| --- | ---: | ---: | ---: |
| Full/all20/legacy baseline | 234 | 570 | 13,896 |
| Full/even10/separate | 288 | 450 | 9,126 |
| Qualified standby/even10/separate | 140 | 198 | 5,066 |

The inclusive real-enqueue delivery fixture counts 15,466 total line bytes for
full/all20/legacy, versus 10,181 for qualified standby/even10/separate. These include
respectively two versus four health rows; the optimized case includes one 806-byte
metadata record. The baseline runs the current implementation with standby disabled
and legacy metadata, including the additive health contract. It is not a byte-for-byte
capture of pre-change production. All figures exclude newline and transport overhead.
No live cellular reduction, model/firmware qualification or deployed behavior is proven.
