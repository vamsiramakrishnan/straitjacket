"""Differential conformance tests between the Stateright formal model
(`formal/stateright/`) and `ctx.taskledger` / `ctx.orchestrator`.

Compatible with both `pytest` and `python3 -m unittest`.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from ctx import anchors, edit_transactions, hosts, relay  # noqa: E402
from ctx import taskledger as L  # noqa: E402
from ctx.orchestrator import build_route_plan, run_route  # noqa: E402
from ctx.store import Store  # noqa: E402
from ctx.workspace import resolve_workspace  # noqa: E402

_TRACES_JSON = _REPO_ROOT / "formal" / "stateright" / "traces" / "traces.json"
_EDIT_TX_TRACES_JSON = (
    _REPO_ROOT / "formal" / "stateright" / "traces" / "edit_tx_traces.json"
)
_RELAY_TRACES_JSON = (
    _REPO_ROOT / "formal" / "stateright" / "traces" / "relay_traces.json"
)


def _detected_hosts(*names: str):
    return [
        d
        for d in hosts.detect_all(
            which=lambda b: f"/usr/bin/{b}" if b in names else None
        )
        if d.installed and d.harnessable
    ]


class TestStaterightConformance(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._prev_state_home = os.environ.get("CTX_STATE_HOME")
        self._prev_private = os.environ.get("CTX_PRIVATE_LEDGERS_ALL")
        os.environ["CTX_STATE_HOME"] = self._tmp.name
        os.environ["CTX_PRIVATE_LEDGERS_ALL"] = "1"
        self.root = Path(self._tmp.name) / "repo"
        self.root.mkdir()
        (self.root / ".git").mkdir()
        self.ws = resolve_workspace(str(self.root))

    def tearDown(self) -> None:
        if self._prev_state_home is None:
            os.environ.pop("CTX_STATE_HOME", None)
        else:
            os.environ["CTX_STATE_HOME"] = self._prev_state_home
        if self._prev_private is None:
            os.environ.pop("CTX_PRIVATE_LEDGERS_ALL", None)
        else:
            os.environ["CTX_PRIVATE_LEDGERS_ALL"] = self._prev_private
        self._tmp.cleanup()

    def test_stateright_traces_match_task_state_fold(self) -> None:
        """Every JSONL ledger trace emitted by Stateright folds identically in `ctx.taskledger.task_state`."""
        self.assertTrue(_TRACES_JSON.exists(), f"missing {_TRACES_JSON}")
        traces = json.loads(_TRACES_JSON.read_text(encoding="utf-8"))
        self.assertEqual(len(traces), 5)

        for trace in traces:
            with self.subTest(trace=trace["name"]):
                rows = trace["ledger_rows"]
                st = L.task_state(rows)
                self.assertEqual(st.task_id, trace["task_id"])
                self.assertAlmostEqual(st.budget_usd, trace["budget_usd"], places=6)
                self.assertAlmostEqual(
                    st.spent_usd, trace["expected_spent_usd"], places=6
                )
                self.assertAlmostEqual(
                    st.reserved_usd, trace["expected_reserved_usd"], places=6
                )
                self.assertAlmostEqual(
                    st.remaining_usd, trace["expected_remaining_usd"], places=6
                )
                actual_statuses = {
                    nid: node.status for nid, node in st.nodes.items()
                }
                self.assertEqual(actual_statuses, trace["expected_node_statuses"])

                # Also verify persistence round-trip through taskledger.append/load
                for row in rows:
                    L.append(self.ws.root, row)
                reloaded = L.task_state(L.load(self.ws.root, trace["task_id"]))
                self.assertAlmostEqual(
                    reloaded.spent_usd, trace["expected_spent_usd"], places=6
                )
                self.assertEqual(
                    {nid: n.status for nid, n in reloaded.nodes.items()},
                    trace["expected_node_statuses"],
                )

    def test_max_attempts_not_exceeded_across_crash_and_resume(self) -> None:
        """Regression test for the Stateright-discovered counterexample:
        crashing on attempt == max_attempts must not launch attempt max_attempts + 1 on resume.
        """
        raw = {
            "nodes": [
                {"id": "C", "goal": "do c", "min_tier": "economy", "deps": []},
            ]
        }
        plan = build_route_plan(
            "tight", raw, _detected_hosts("claude", "codex"), self.ws.config.orchestrate
        )
        cfg = replace(self.ws.config.orchestrate, max_attempts=2, budget_usd=1.0)

        class SimulatedCrash(RuntimeError):
            pass

        calls = []

        def launch_crash_on_2(host, root, prompt, exe, *, timeout, model=""):
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                return (
                    1,
                    "",
                    "boom",
                    {"input_tokens": 10, "output_tokens": 5, "cost_usd": 0.10, "turns": 1},
                )
            raise SimulatedCrash("killed mid-attempt 2")

        with self.assertRaises(SimulatedCrash):
            run_route(self.ws, plan, cfg, launch=launch_crash_on_2)

        tid = L.list_tasks(self.ws.root)[0]
        st_mid = L.task_state(L.load(self.ws.root, tid))
        self.assertEqual(st_mid.nodes["C"].attempts, 2)
        self.assertIsNotNone(st_mid.nodes["C"].open_claim)

        resumed_calls = []

        def launch_should_not_run(host, root, prompt, exe, *, timeout, model=""):
            resumed_calls.append(model)
            return (
                0,
                "ok",
                "",
                {"input_tokens": 10, "output_tokens": 5, "cost_usd": 0.10, "turns": 1},
            )

        res = run_route(
            self.ws, plan, cfg, launch=launch_should_not_run, task_id=tid, resume=True
        )
        self.assertEqual(resumed_calls, [])
        self.assertEqual(res.outcomes[0].status, "failed")
        self.assertEqual(res.outcomes[0].attempts, 2)
        self.assertEqual(res.outcomes[0].steward_action, "stop_blocked")

        st_after = L.task_state(L.load(self.ws.root, tid))
        self.assertEqual(st_after.nodes["C"].attempts, 2)

    def test_overlapping_mutations_serialize_on_shared_workspace(self) -> None:
        """Matches Stateright `no_concurrent_overlapping_mutations_without_worktrees`."""
        raw = {
            "nodes": [
                {
                    "id": "A",
                    "goal": "edit f1",
                    "role": "implement",
                    "min_tier": "economy",
                    "deps": [],
                    "targets": ["f1.py"],
                },
                {
                    "id": "B",
                    "goal": "edit f2",
                    "role": "implement",
                    "min_tier": "economy",
                    "deps": ["A"],
                    "targets": ["f2.py"],
                },
                {
                    "id": "C",
                    "goal": "edit f1 too",
                    "role": "implement",
                    "min_tier": "economy",
                    "deps": [],
                    "targets": ["f1.py"],
                },
                {
                    "id": "V",
                    "goal": "verify all",
                    "role": "verify",
                    "min_tier": "economy",
                    "deps": ["A", "B", "C"],
                },
            ]
        }
        plan = build_route_plan(
            "overlap", raw, _detected_hosts("claude"), self.ws.config.orchestrate
        )
        cfg = replace(
            self.ws.config.orchestrate,
            isolated_worktrees=False,
            max_waves=4,
            budget_usd=1.0,
        )

        def ok_launch(host, root, prompt, exe, *, timeout, model=""):
            return (
                0,
                "done",
                "",
                {"input_tokens": 10, "output_tokens": 5, "cost_usd": 0.10, "turns": 1},
            )

        res = run_route(self.ws, plan, cfg, launch=ok_launch)
        self.assertTrue(all(o.status == "ok" for o in res.outcomes))
        self.assertTrue(
            any("mutation_serial/serial_workspace" in wp for wp in res.wave_policies),
            f"expected serial_workspace policy, got {res.wave_policies}",
        )

    def test_stateright_edit_tx_traces_match_edit_transactions(self) -> None:
        """Replay Stateright `EditTxModel` traces against real `ctx.edit_transactions`."""
        self.assertTrue(_EDIT_TX_TRACES_JSON.exists(), f"missing {_EDIT_TX_TRACES_JSON}")
        traces = json.loads(_EDIT_TX_TRACES_JSON.read_text(encoding="utf-8"))
        self.assertEqual(len(traces), 4)

        for trace in traces:
            with self.subTest(trace=trace["name"]):
                work = self.root / trace["name"]
                work.mkdir()
                (work / ".git").mkdir()
                for fname, lines in trace["initial_files"].items():
                    (work / fname).write_text(
                        "".join(f"{ln}\n" for ln in lines), encoding="utf-8"
                    )
                ws = resolve_workspace(str(work))
                store = Store(ws.workspace_id, workspace_root=ws.root)
                try:
                    a_lines = trace["initial_files"]["a.txt"]
                    b_lines = trace["initial_files"]["b.txt"]
                    plan0 = edit_transactions.create_edit_plan(
                        ws,
                        store,
                        {
                            "schema": edit_transactions.REQUEST_SCHEMA,
                            "edits": [
                                {
                                    "path": "a.txt",
                                    "span": anchors.format_span(
                                        1, 1, anchors.anchor([a_lines[0]])
                                    ),
                                    "replacement": "tx0\n",
                                },
                                {
                                    "path": "a.txt",
                                    "span": anchors.format_span(
                                        2, 2, anchors.anchor([a_lines[1]])
                                    ),
                                    "replacement": "tx0\n",
                                },
                                {
                                    "path": "b.txt",
                                    "span": anchors.format_span(
                                        1, 1, anchors.anchor([b_lines[0]])
                                    ),
                                    "replacement": "tx0\n",
                                },
                            ],
                        },
                    )
                    plan1 = edit_transactions.create_edit_plan(
                        ws,
                        store,
                        {
                            "schema": edit_transactions.REQUEST_SCHEMA,
                            "edits": [
                                {
                                    "path": "b.txt",
                                    "span": anchors.format_span(
                                        1, 1, anchors.anchor([b_lines[0]])
                                    ),
                                    "replacement": "tx1\n",
                                }
                            ],
                        },
                    )
                finally:
                    store.close()

                tx_state = {
                    "tx0": {
                        "plan": plan0,
                        "prepared": [],
                        "staged": {},
                        "commit_idx": 0,
                        "committed": [],
                        "pending_rb": [],
                        "rb_failed": [],
                        "outcome": "in_progress",
                    },
                    "tx1": {
                        "plan": plan1,
                        "prepared": [],
                        "staged": {},
                        "commit_idx": 0,
                        "committed": [],
                        "pending_rb": [],
                        "rb_failed": [],
                        "outcome": "in_progress",
                    },
                }

                for step in trace["steps"]:
                    actor = step["actor"]
                    act = step["action"]
                    detail = step["detail"]
                    if actor == "ext":
                        p = work / detail
                        lines = p.read_text(encoding="utf-8").splitlines()
                        if act == "prepend_header":
                            lines.insert(0, "hdr")
                        elif act == "insert_gap":
                            idx = lines.index("b0") if "b0" in lines else len(lines)
                            lines.insert(idx, "gap")
                        elif act == "overwrite":
                            if lines:
                                lines[0] = "ext"
                            else:
                                lines.append("ext")
                        p.write_text(
                            "".join(f"{ln}\n" for ln in lines), encoding="utf-8"
                        )
                        continue

                    st = tx_state[actor]
                    if act == "prepare":
                        try:
                            st["prepared"] = edit_transactions._prepare(
                                ws, st["plan"], "apply"
                            )
                        except edit_transactions.EditTransactionError:
                            st["outcome"] = "refused"
                    elif act == "stage":
                        for item in st["prepared"]:
                            st["staged"][item.rel] = edit_transactions._stage(
                                item.path, item.after, item.mode
                            )
                    elif act == "preflight":
                        ok = all(
                            item.path.read_bytes() == item.before
                            for item in st["prepared"]
                        )
                        if not ok:
                            for temp in st["staged"].values():
                                temp.unlink(missing_ok=True)
                            st["staged"].clear()
                            st["outcome"] = "refused"
                    elif act == "os_replace":
                        idx = st["commit_idx"]
                        item = st["prepared"][idx]
                        if item.path.read_bytes() != item.before:
                            st["pending_rb"] = list(st["committed"])
                        else:
                            os.replace(st["staged"][item.rel], item.path)
                            del st["staged"][item.rel]
                            st["committed"].append(item)
                            st["commit_idx"] += 1
                            if st["commit_idx"] == len(st["prepared"]):
                                st["outcome"] = "applied"
                    elif act == "rollback":
                        if not st["pending_rb"]:
                            for temp in st["staged"].values():
                                temp.unlink(missing_ok=True)
                            st["staged"].clear()
                            if st["rb_failed"]:
                                st["outcome"] = "rollback_failed:" + ",".join(
                                    st["rb_failed"]
                                )
                            else:
                                st["outcome"] = "refused"
                        else:
                            item = st["pending_rb"].pop()
                            if item.path.read_bytes() == item.after:
                                restore = edit_transactions._stage(
                                    item.path, item.before, item.mode
                                )
                                os.replace(restore, item.path)
                            else:
                                st["rb_failed"].append(item.rel)

                for fname, expected_lines in trace["expected_files"].items():
                    actual_lines = (
                        (work / fname).read_text(encoding="utf-8").splitlines()
                    )
                    self.assertEqual(actual_lines, expected_lines, f"{trace['name']} {fname}")
                self.assertEqual(tx_state["tx0"]["outcome"], trace["expected_tx0_outcome"])
                self.assertEqual(tx_state["tx1"]["outcome"], trace["expected_tx1_outcome"])
                self.assertEqual(list(work.glob(".ctx-edit-*")), [])

    def test_stateright_relay_traces_match_relay(self) -> None:
        """Replay Stateright `RelayModel` traces against real `ctx.relay`."""
        self.assertTrue(_RELAY_TRACES_JSON.exists(), f"missing {_RELAY_TRACES_JSON}")
        traces = json.loads(_RELAY_TRACES_JSON.read_text(encoding="utf-8"))
        self.assertEqual(len(traces), 4)

        for trace in traces:
            with self.subTest(trace=trace["name"]):
                work = self.root / f"relay_{trace['name']}"
                work.mkdir()
                (work / ".git").mkdir()

                base_t = 1_700_000_000.0
                current_now = [0]
                seq_ns = [1]

                def fake_time() -> float:
                    return base_t + current_now[0] * 100.0

                def fake_time_ns() -> int:
                    seq_ns[0] += 1
                    return seq_ns[0]

                watchers = {
                    "claude:s1": relay.interrupt_watcher(
                        work, "claude:s1", poll_seconds=0.0
                    ),
                    "codex": relay.interrupt_watcher(
                        work, "codex", poll_seconds=0.0
                    ),
                }
                latches = {"claude:s1": False, "codex": False}
                watch_ids: dict[int, str] = {}
                next_wid = 1

                with (
                    mock.patch("ctx.relay.time.time", side_effect=fake_time),
                    mock.patch("ctx.relay.time.time_ns", side_effect=fake_time_ns),
                ):
                    for step in trace["steps"]:
                        current_now[0] = int(step["now"])
                        act = step["action"]
                        if act == "watch":
                            row = relay.watch(
                                work,
                                subscriber=step["subscriber"],
                                topic=step["topic"],
                                action=step["kind"],
                                ttl_seconds=60.0,
                            )
                            watch_ids[next_wid] = row["watch_id"]
                            next_wid += 1
                        elif act == "unwatch":
                            real_wid = watch_ids[int(step["watch_id"])]
                            relay.unwatch(work, real_wid)
                        elif act == "publish":
                            exclude = (
                                step["origin"] if step.get("exclude_origin_host") else None
                            )
                            to = "*" if step.get("broadcast") else None
                            relay.publish(
                                work,
                                topic=step["topic"],
                                ref="repo:a.py",
                                origin=step["origin"],
                                ttl_seconds=60.0,
                                to=to,
                                exclude=exclude,
                            )
                        elif act == "interrupt":
                            relay.interrupt(
                                work,
                                to=step["subscriber"],
                                ref="repo:a.py",
                                origin=step["origin"],
                                ttl_seconds=60.0,
                            )
                        elif act == "pending_interrupt":
                            relay.pending_interrupt(work, step["subscriber"])
                        elif act == "drain":
                            relay.drain(
                                work,
                                step["subscriber"],
                                stage=step["stage"],
                                record=True,
                            )
                        elif act == "poll_watcher":
                            sub = step["subscriber"]
                            latches[sub] = watchers[sub]()
                        elif act == "gc":
                            relay.gc(work, keep_seconds=float(step["keep_seconds"]))
                        elif act == "tick":
                            pass

                    current_now[0] = int(trace["final_now"])
                    self.assertEqual(
                        len(relay.pending(work, "claude:s1")),
                        len(trace["expected_pending_claude_s1"]),
                    )
                    self.assertEqual(
                        len(relay.pending(work, "codex")),
                        len(trace["expected_pending_codex"]),
                    )
                    self.assertEqual(
                        len(relay.active_watches(work)),
                        trace["expected_active_watches"],
                    )
                    self.assertEqual(
                        latches["claude:s1"], trace["expected_latch_claude_s1"]
                    )
                    self.assertEqual(
                        latches["codex"], trace["expected_latch_codex"]
                    )

    def test_gc_preserves_unexpired_broadcast_for_other_subscribers(self) -> None:
        """Stateright-caught bug: gc must not drop an unexpired `*` broadcast signal
        merely because one subscriber already drained it.
        """
        base_t = 1_700_000_000.0
        now_box = [base_t]
        with mock.patch("ctx.relay.time.time", side_effect=lambda: now_box[0]):
            relay.publish(
                self.ws.root,
                topic="peer",
                ref="repo:a.py",
                origin="hermes",
                to="*",
                ttl_seconds=3600.0,
            )
            _, claude_sigs = relay.drain(
                self.ws.root, "claude", stage="post-tool-use", record=True
            )
            self.assertEqual(len(claude_sigs), 1)

            # Advance time past keep_seconds, but well before expires_at.
            now_box[0] = base_t + 100.0
            relay.gc(self.ws.root, keep_seconds=10.0)

            # codex must still see the unexpired broadcast; claude must not see it twice.
            self.assertEqual(len(relay.pending(self.ws.root, "codex")), 1)
            self.assertEqual(len(relay.pending(self.ws.root, "claude")), 0)

    def test_gc_does_not_resurrect_unwatched_subscription(self) -> None:
        """Stateright-caught bug: gc must not drop an unwatch tombstone while keeping
        an earlier unexpired watch row for the same watch_id.
        """
        base_t = 1_700_000_000.0
        now_box = [base_t]
        with mock.patch("ctx.relay.time.time", side_effect=lambda: now_box[0]):
            w = relay.watch(
                self.ws.root,
                subscriber="claude",
                topic="job",
                ttl_seconds=3600.0,
            )
            self.assertTrue(relay.unwatch(self.ws.root, w["watch_id"]))
            self.assertEqual(relay.active_watches(self.ws.root), [])

            now_box[0] = base_t + 100.0
            relay.gc(self.ws.root, keep_seconds=10.0)
            self.assertEqual(relay.active_watches(self.ws.root), [])


if __name__ == "__main__":
    unittest.main()
