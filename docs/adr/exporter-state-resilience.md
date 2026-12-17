# Exporter state resilience

Accepted implementation decisions: additive version 1 health dimensions preserve legacy fields and telemetry tags. Unknown clock synchronization remains unknown; opening a port is not evidence of a valid transaction. Offline cloud delivery does not prevent durable collection.

Identity protection covers 90 days from local first observation and all outstanding references. SQLite WAL/FULL remains mandatory. Cleanup reuses SQLite pages, without routine VACUUM.

Capacity accounting distinguishes allocated file bytes from live database pages plus WAL/SHM. Reusable freelist pages do not permanently block collection after completed data is pruned. The actual filesystem free-space floor remains mandatory. Bounded identity maintenance runs before a collection transaction and at startup, including when there is no drainable backlog; pending and quarantined identities remain protected. Physical files may retain their historic high-water allocation, and diagnostics report both allocated and capacity bytes.

Alarm receipt is optional for compatibility. When enabled, per-device credentials authorize the server mapping; no tenant/site authority is sent in the envelope. Influx verification and durable inbox acknowledgment are independent requirements for deletion. Stable IDs survive retries and restart. Missing observations preserve last-valid baseline; first-active observations do not assert an onset time.

Recovery retains existing budgets and conservative predicates. No sampling or notification cadence changes; compression affects transport only.
