# Stateright Formal Models for `straitjacket`

This crate provides exhaustive [Stateright](https://github.com/stateright/stateright) models and differential conformance trace generators for `straitjacket`'s core concurrency and persistence protocols:

1. **`RouteOrchestratorModel`** (`src/lib.rs`) — `ctx.route/v1` DAG orchestrator, `TaskLedger` fold, budget reservations, steward recovery, and wave worktree merge rollback (`src/ctx/orchestrator.py`, `src/ctx/taskledger.py`, `src/ctx/steward.py`, `src/ctx/worktree_isolation.py`).
2. **`EditTxModel`** (`src/edit_tx.rs`) — `ctx edit` multi-file optimistic CAS (`prepare -> stage -> preflight -> os_replace -> rollback`), anchor relocation & consistent-shift enforcement, external editor faults, and `LinearizabilityTester` over cooperative 2-file transactions (`src/ctx/edit_transactions.py`, `src/ctx/anchors.py`).
3. **`RelayModel`** (`src/relay.rs`) — `ctx relay` `flock`-serialized append-only pub/sub log (`watch`, `signal`, `delivery`), bounded TTL clock, host `exclude`, `*` broadcast, `pending_interrupt` peek, `drain(record=True)`, monotonic `interrupt_watcher` latch, and `gc` (`_compact_locked`) (`src/ctx/relay.py`).

## Modeled Protocols & Verified Properties

### 1. `RouteOrchestratorModel` (`src/lib.rs`)

- **DAG & Ledger**: 3 initial nodes (`A` -> `B`, sibling `C` sharing target `"f1"` with `A`) + dynamic `replan` node `R`, folded via `fold_ledger` (mirroring `ctx.taskledger.task_state`).
- `always`:
  - `budget_reserved_never_overspends_at_claim`
  - `ledger_done_matches_runtime_ok`
  - `no_concurrent_overlapping_mutations_without_worktrees`
  - `bounds_respected` (`attempts <= max_attempts`, `waves_run <= max_waves`, `replans_done <= max_replans`)
  - `replan_nodes_persisted_in_ledger`
- `sometimes`: `can_complete_all_initial_nodes`, `can_recover_from_crash_resume`, `can_execute_prewalk_handoff`, `can_correct_wave_merge_conflict`, `can_trigger_replan`.

### 2. `EditTxModel` (`src/edit_tx.rs`)

- **Transactions & Faults**: 2 files (`a.txt`, `b.txt`), 2 concurrent `ctx edit` transactions (`prepare -> stage -> preflight -> os_replace -> rollback`), and `ExternalEditor` (`prepend_header`, `insert_gap`, `overwrite`).
- `always`:
  - `cooperative_multifile_atomicity`: without external writes, cooperative transactions never leave a partial commit.
  - `rollback_never_clobbers_external_write`: `read_bytes() == after` guard preserves third-party post-commit writes (`rollback_failed`).
  - `zero_temp_file_leaks`: zero staged temp files remain on refusal, rollback, or completion.
  - `no_inconsistent_shift_or_overlap_applied`: inconsistent-shift relocations and overlapping edits are never applied.
- `sometimes`: `can_clean_multifile_commit`, `can_clean_rollback_after_mid_commit_conflict`, `can_preserve_external_write_on_rollback_failed`, `can_relocate_with_consistent_shift`.
- **Linearizability**: `verify_cooperative_linearizability` checks all reachable concurrent invoke/return histories against `EditSeqSpec` using `stateright::semantics::LinearizabilityTester`.

### 3. `RelayModel` (`src/relay.rs`)

- **Pub/Sub & Compaction**: `watch` / `unwatch`, `publish` (with host `exclude` and `*` broadcast), `interrupt`, `pending_interrupt`, `drain(record=True)`, `interrupt_watcher` latch, `gc` (`_compact_locked`), and bounded TTL clock.
- `always`:
  - `gc_never_drops_unexpired_undelivered_signal`
  - `gc_never_drops_active_watch`
  - `at_most_once_delivery_per_signal_subscriber`
  - `pending_interrupt_never_consumes_signal`
  - `interrupt_watcher_latch_is_monotonic`
- `sometimes`: `can_deliver_signal`, `can_expire_signal_by_ttl`, `can_compact_with_gc_safely`, `can_fire_interrupt_latch`.

## Bugs Discovered by Model Checking

1. **`ctx.orchestrator` (`run_one`)**: A 20-step counterexample showed a node crashing while attempt `max_attempts` was open could launch `attempt = max_attempts + 1` on `resume=True`. Fixed in `src/ctx/orchestrator.py`.
2. **`ctx.relay` (`_compact_locked`)**:
   - **Unexpired `*` broadcast drop**: `gc` treated any signal with a `ctx.delivery/v1` row as settled, dropping unexpired `*` broadcast signals before other subscribers could drain them (and dropping delivery receipts for kept signals).
   - **Retired watch resurrection**: `gc` dropped an `unwatch` tombstone (`expires_at = 0.0 <= now`) while keeping an earlier unexpired `ctx.watch/v1` row for the same `watch_id`, resurrecting the unwatched subscription.
   - Both fixed in `src/ctx/relay.py` (`_compact_locked`) with regression tests in `tests/test_stateright_conformance.py`.

## Running

```bash
cd formal/stateright
cargo fmt --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked
cargo run --locked
```

### Differential Conformance Bridge (Rust <-> Python)

Regenerate all JSON/JSONL traces (`traces.json`, `edit_tx_traces.json`, `relay_traces.json`) and run the Python conformance suite:

```bash
cd formal/stateright
cargo run --locked -- --emit-traces traces

cd ../..
python3 -m unittest tests/test_stateright_conformance.py -v
```

### Interactive Explorer UI

```bash
cd formal/stateright
cargo run --locked -- --explore 127.0.0.1:3000            # orchestrator (default)
cargo run --locked -- --explore 127.0.0.1:3000 edit_tx    # edit_tx
cargo run --locked -- --explore 127.0.0.1:3000 relay      # relay
```
