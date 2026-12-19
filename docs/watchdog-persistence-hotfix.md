# Watchdog persistence regression hotfix

This schema-3-compatible correction keeps the persisted phase vocabulary shared with the loader. A skipped USB/VBUS guard is recorded as cooldown rather than being overwritten by a network backoff label. Legacy schema-3 backoff records from the former writer are accepted; genuinely unsupported phases still fail closed and preserve original rejected bytes.

Interrupted/uncertain actions retain their action, result, original command evidence, start time and manual-review block across later observations. A later healthy probe or a tick with no attempted action does not invent a completed action or replace interrupted_unknown with not_attempted. The historical last-action record also carries the reconstructed interrupted result. Budgets, locking, command execution and existing unsafe-topology/undervoltage guards are unchanged.

Tests exercise repeated evaluate/save/reload cycles, actual skipped guards, interrupted actions and unsupported-phase byte preservation. These are implementation tests of the persistence boundary; the existing bounded TLA+ models do not constitute Python serialization/refinement proofs.

The source fix does not automatically install anything on a Pi or clear a device's existing manual-review block. If an older deployment has already quarantined state, preserve and inspect its rejected bytes and action/budget evidence before a controlled repair. Do not clear a block merely because a later connection probe succeeds.
