"""Tests for Priority 6: batched investigation observations and parallel plan waves."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from ctx import plan_ops
from ctx.controllers import investigation as ctl
from ctx.controllers.investigation_contract import DECISION_SCHEMA, InvestigationError, decision
from ctx.evidence_access import EvidenceAccess
from ctx.plan_exec import execute_plan
from ctx.plan_ops import payload, register_op
from ctx.semantic.contract import SemanticError
from ctx.semantic.worker import WorkerResult
from ctx.store import Store
from ctx.task_runtime import ExecutionLimits, ExecutionPaused, TaskRuntime
from ctx.workspace import resolve_workspace


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


def _make_git_ws(tmp_path: Path, files: dict[str, str]):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    ws = resolve_workspace(repo)
    store = Store(ws.workspace_id, state_root=tmp_path / "state", workspace_root=ws.root)
    return ws, store


def _controller_spec() -> dict:
    return {
        "schema": "ctx.investigation.request/v1",
        "question": "Why does verify.py fail?",
        "scopes": ["src"],
        "targets": ["src/a.py"],
        "witnesses": ["verify.py"],
        "checks": [{"kind": "behavior", "argv": [sys.executable, "-B", "verify.py"]}],
        "worker": {"identity": "fake-worker", "model": "fake-model", "settings": {}},
    }


def _wrap_decision(inner: dict) -> bytes:
    return json.dumps(
        {"schema": "ctx.investigation.decision/v1", "decision": inner}
    ).encode("utf-8")


def _extract_run_id(text: str) -> str:
    first = text.splitlines()[0]
    assert "run:" in first, text
    return first.split("run:", 1)[1].split(None, 1)[0].rstrip("]")


def test_decision_contract_batch_bounds_and_validation() -> None:
    op = {"op": "evidence.read", "args": {"ref": "repo:a.py", "start": 1, "end": 5}}

    one = decision({"schema": "ctx.investigation.decision/v1", "decision": {"action": "batch", "operations": [op]}})
    assert one["action"] == "batch"
    assert len(one["operations"]) == 1

    eight = decision({"schema": "ctx.investigation.decision/v1", "decision": {"action": "batch", "operations": [op] * 8}})
    assert len(eight["operations"]) == 8

    for bad in (
        {"action": "batch", "operations": []},
        {"action": "batch", "operations": [op] * 9},
        {"action": "batch", "operations": [{"op": "evidence.read"}]},
        {"action": "batch", "operations": [{"op": "evidence.read", "args": {}, "extra": 1}]},
        {"action": "batch", "items": [op]},
    ):
        with pytest.raises((InvestigationError, SemanticError)):
            decision({"schema": "ctx.investigation.decision/v1", "decision": bad})

    # Verify JSON schema advertises the batch variant too.
    one_of = DECISION_SCHEMA["properties"]["decision"]["oneOf"]
    assert any(
        variant.get("properties", {}).get("action", {}).get("const") == "batch"
        for variant in one_of
    )


def test_investigation_batch_runs_concurrently_reduces_rounds_and_replays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, store = _make_git_ws(
        tmp_path,
        {
            "src/a.py": "def val():\n    return 1\n",
            "src/b.py": "B = 10\n",
            "src/c.py": "C = 20\n",
            "verify.py": (
                "import sys; sys.dont_write_bytecode = True; sys.path.insert(0, 'src')\n"
                "import a, b, c\n"
                "assert a.val() == 2 and b.B == 10 and c.C == 20\n"
            ),
        },
    )
    try:
        barrier = threading.Barrier(3, timeout=2.0)
        orig_read = EvidenceAccess.read
        read_order: list[str] = []
        order_lock = threading.Lock()

        def concurrent_read(self, r_ws, r_store, ref, start, end):
            with order_lock:
                read_order.append(ref)
            barrier.wait()
            return orig_read(self, r_ws, r_store, ref, start, end)

        monkeypatch.setattr(EvidenceAccess, "read", concurrent_read)

        task_id = ctl.prepare(ws, store, _controller_spec())
        decision_rounds: list[dict] = []
        saved_row: list[dict] = []

        def fake_worker(data: bytes, **_kw) -> WorkerResult:
            ctx_doc = json.loads(data.decode("utf-8"))
            if ctx_doc.get("schema") == "ctx.semantic.request/v1":
                part = ctx_doc["evidence"]
                return WorkerResult(
                    stdout=json.dumps(
                        {
                            "schema": "ctx.semantic.response/v1",
                            "findings": [
                                {
                                    "summary": "src/a.py returns 1 instead of 2",
                                    "support": [
                                        {
                                            "ref": part["ref"],
                                            "lines": [part["start"], part["end"]],
                                        }
                                    ],
                                    "counterevidence": [],
                                }
                            ],
                            "unresolved": [],
                        }
                    ).encode("utf-8"),
                    returncode=0,
                )

            decision_rounds.append(ctx_doc)
            if ctx_doc["round"] == 0:
                return WorkerResult(
                    stdout=_wrap_decision(
                        {
                            "action": "batch",
                            "operations": [
                                {"op": "evidence.read", "args": {"ref": "repo:src/a.py", "start": 1, "end": 2}},
                                {"op": "evidence.read", "args": {"ref": "repo:src/b.py", "start": 1, "end": 1}},
                                {"op": "evidence.read", "args": {"ref": "repo:src/c.py", "start": 1, "end": 1}},
                            ],
                        }
                    ),
                    returncode=0,
                )
            if ctx_doc["round"] == 1:
                read_rows = [
                    obs["rows"][0]
                    for obs in ctx_doc["observations"]
                    if obs["op"] == "evidence.read"
                ]
                saved_row.append(next(r for r in read_rows if r["path"] == "src/a.py"))
                return WorkerResult(
                    stdout=_wrap_decision(
                        {
                            "action": "operation",
                            "op": "semantic.map",
                            "args": {
                                "question": "What is wrong?",
                                "sources": ["repo:src/a.py"],
                            },
                        }
                    ),
                    returncode=0,
                )
            target_row = saved_row[0]
            return WorkerResult(
                stdout=_wrap_decision(
                    {
                        "action": "repair",
                        "diagnosis": "src/a.py returns 1 instead of 2",
                        "support": [{"ref": target_row["ref"], "lines": [1, 2]}],
                        "counterevidence": [],
                        "edits": [
                            {
                                "path": "src/a.py",
                                "span": target_row["span"],
                                "snapshot": target_row["snapshot"],
                                "replacement": "def val():\n    return 2\n",
                            }
                        ],
                    }
                ),
                returncode=0,
            )

        _, report = ctl.run(ws, store, task_id, worker=fake_worker)
        assert report["status"] == "verified", report
        assert len(decision_rounds) == 3
        assert len(read_order) == 3

        # Round 1 saw all three reads recorded in exact submission order.
        round1_reads = [
            obs["rows"][0]["path"]
            for obs in decision_rounds[1]["observations"]
            if obs["op"] == "evidence.read"
        ]
        assert round1_reads == ["src/a.py", "src/b.py", "src/c.py"]

        # Verify durable ledger recorded all 3 batch steps.
        batch_ops = [op for op in report["operations"] if "/batch/" in op["key"]]
        assert len(batch_ops) == 3
        assert all(op["status"] == "done" for op in batch_ops)

        # Replay must not invoke the model again.
        _, replayed = ctl.run(
            ws,
            store,
            task_id,
            worker=lambda *_a, **_k: pytest.fail("model invoked on completed replay"),
        )
        assert replayed["status"] == "verified"
    finally:
        store.close()


def test_investigation_batch_rejects_non_batchable_and_invalid_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, store = _make_git_ws(
        tmp_path,
        {
            "src/a.py": "x = 1\n",
            "verify.py": "assert False\n",
        },
    )
    try:
        read_calls = [0]
        orig_read = EvidenceAccess.read

        def spy_read(self, r_ws, r_store, ref, start, end):
            read_calls[0] += 1
            return orig_read(self, r_ws, r_store, ref, start, end)

        monkeypatch.setattr(EvidenceAccess, "read", spy_read)

        task_id = ctl.prepare(ws, store, _controller_spec())
        rounds_seen: list[dict] = []

        def fake_worker(data: bytes, **_kw) -> WorkerResult:
            ctx_doc = json.loads(data.decode("utf-8"))
            rounds_seen.append(ctx_doc)
            if ctx_doc["round"] == 0:
                return WorkerResult(
                    stdout=_wrap_decision(
                        {
                            "action": "batch",
                            "operations": [
                                {"op": "evidence.read", "args": {"ref": "repo:src/a.py", "start": 1, "end": 1}},
                                {"op": "semantic.map", "args": {"sources": ["repo:src/a.py"], "question": "q"}},
                            ],
                        }
                    ),
                    returncode=0,
                )
            if ctx_doc["round"] == 1:
                return WorkerResult(
                    stdout=_wrap_decision(
                        {
                            "action": "batch",
                            "operations": [
                                {"op": "evidence.read", "args": {"ref": "repo:src/a.py", "start": 1, "end": 1}},
                                {"op": "evidence.read", "args": {"ref": "repo:src/a.py"}},
                            ],
                        }
                    ),
                    returncode=0,
                )
            return WorkerResult(
                stdout=_wrap_decision({"action": "stop", "reason": "done checking refusals"}),
                returncode=0,
            )

        _, report = ctl.run(ws, store, task_id, worker=fake_worker)
        assert report["status"] == "inconclusive"
        assert read_calls[0] == 0
        refused = [obs for obs in rounds_seen[2]["observations"] if obs["op"] == "action.refused"]
        assert len(refused) == 2
    finally:
        store.close()


def test_task_runtime_perform_batch_replay_budget_duplicates_and_failure(tmp_path: Path) -> None:
    ws, store = _make_git_ws(tmp_path, {"src/a.py": "x = 1\n"})
    try:
        rt = TaskRuntime.create(
            ws,
            store,
            goal="batch unit",
            limits=ExecutionLimits(max_steps=4, wall_seconds=30.0, call_seconds=5.0),
            binding={"k": "v"},
        )
        with rt.active():
            calls: list[str] = []
            items = [
                {"key": "b/0", "op": "evidence.read", "request": {"i": 0}, "fn": lambda _t: (calls.append("0"), {"v": 0})[1]},
                {"key": "b/1", "op": "evidence.read", "request": {"i": 1}, "fn": lambda _t: (calls.append("1"), {"v": 1})[1]},
            ]
            out1 = rt.perform_batch(items, max_workers=2)
            assert out1 == [{"v": 0}, {"v": 1}]
            assert sorted(calls) == ["0", "1"]

            # Identical batch replays without re-running workers.
            calls.clear()
            out2 = rt.perform_batch(items, max_workers=2)
            assert out2 == [{"v": 0}, {"v": 1}]
            assert calls == []

            # Duplicate key inside one batch is rejected upfront.
            with pytest.raises(ValueError, match="duplicate"):
                rt.perform_batch(
                    [
                        {"key": "dup", "op": "evidence.read", "request": {"i": 0}, "fn": lambda _t: {"v": 0}},
                        {"key": "dup", "op": "evidence.read", "request": {"i": 1}, "fn": lambda _t: {"v": 1}},
                    ]
                )

            # Atomic step_budget pause before executing any item when batch exceeds remaining steps.
            over_calls: list[str] = []
            with pytest.raises(ExecutionPaused, match="step_budget"):
                rt.perform_batch(
                    [
                        {"key": "over/0", "op": "evidence.read", "request": {"i": 0}, "fn": lambda _t: over_calls.append("0") or {"v": 0}},
                        {"key": "over/1", "op": "evidence.read", "request": {"i": 1}, "fn": lambda _t: over_calls.append("1") or {"v": 1}},
                        {"key": "over/2", "op": "evidence.read", "request": {"i": 2}, "fn": lambda _t: over_calls.append("2") or {"v": 2}},
                    ]
                )
            assert over_calls == []

            # Failure in one item still commits sibling's done row before propagating.
            def _boom(_t):
                raise RuntimeError("worker failed")

            with pytest.raises(RuntimeError, match="worker failed"):
                rt.perform_batch(
                    [
                        {"key": "mix/0", "op": "evidence.read", "request": {"i": 0}, "fn": lambda _t: {"ok": True}},
                        {"key": "mix/1", "op": "evidence.read", "request": {"i": 1}, "fn": _boom},
                    ]
                )
            ops_by_key = {op["key"]: op for op in rt.state().operations.values()}
            assert ops_by_key["root/mix/0"]["status"] == "done"
            assert ops_by_key["root/mix/1"]["status"] == "failed"
            assert ops_by_key["root/mix/1"]["error"] == "RuntimeError"
    finally:
        store.close()


def test_plan_exec_parallel_observe_waves_guards_and_plan_halted(tmp_path: Path) -> None:
    ws, store = _make_git_ws(tmp_path, {"src/a.py": "x = 1\n"})
    wave_barrier = threading.Barrier(3, timeout=2.0)
    exec_order: list[str] = []
    exec_lock = threading.Lock()

    def test_wave_op(pc, args, inp):
        mode = args.get("mode", "wave")
        label = str(args["label"])
        if mode == "wave":
            wave_barrier.wait()
        elif mode == "fail":
            with exec_lock:
                exec_order.append(label)
            raise RuntimeError("boom-halt")
        with exec_lock:
            exec_order.append(label)
        return payload("text", [{"label": label}], meta={"engine": "test-wave"})

    op_name = "test.wave_obs"
    try:
        register_op(
            op_name,
            test_wave_op,
            input_kinds=(),
            output_kind="text",
            klass="observe",
            doc="test observe op",
            check_args=lambda a: None if "label" in a else "label required",
        )
        plan_doc = {
            "version": "ctx.plan/v1",
            "objective": {"kind": "diagnose", "question": "wave test"},
            "budget": {"wall_seconds": 30},
            "steps": [
                {"id": "w1", "op": op_name, "args": {"label": "w1", "mode": "wave"}},
                {"id": "w2", "op": op_name, "args": {"label": "w2", "mode": "wave"}},
                {"id": "w3", "op": op_name, "args": {"label": "w3", "mode": "wave"}},
                {
                    "id": "w4",
                    "op": op_name,
                    "args": {"label": "w4", "mode": "seq"},
                    "when": "w1.count > 0",
                },
                {
                    "id": "w5",
                    "op": op_name,
                    "args": {"label": "w5", "mode": "fail"},
                    "after": ["w4"],
                    "on_error": "fail",
                },
                {
                    "id": "w6",
                    "op": op_name,
                    "args": {"label": "w6", "mode": "seq"},
                },
            ],
        }
        text, rc = execute_plan(ws, store, plan_doc)
        assert rc == 3, text
        inv_id = _extract_run_id(text)
        manifest = store.get_manifest(inv_id)
        nodes = manifest["nodes"]
        assert list(nodes.keys()) == ["w1", "w2", "w3", "w4", "w5", "w6"]
        assert all(nodes[k]["status"] == "ok" for k in ("w1", "w2", "w3", "w4"))
        assert nodes["w5"]["status"] == "error"
        assert nodes["w5"]["reason"] == "RuntimeError"
        assert nodes["w6"]["status"] == "skipped"
        assert nodes["w6"]["reason"] == "plan_halted"
        assert exec_order.index("w4") >= 3
        assert "w6" not in exec_order
    finally:
        plan_ops.OPS.pop(op_name, None)
        store.close()


def test_plan_exec_parallel_observe_foreach_preserves_order(tmp_path: Path) -> None:
    ws, store = _make_git_ws(tmp_path, {"src/a.py": "x = 1\n"})
    foreach_barrier = threading.Barrier(3, timeout=2.0)

    def seed_op(_pc, _args, _inp):
        return payload("records", [{"item": "x"}, {"item": "y"}, {"item": "z"}], meta={"engine": "seed"})

    def foreach_op(_pc, args, _inp):
        foreach_barrier.wait()
        item = str(args["item"])
        return payload(
            "text",
            [{"val": item}],
            omitted=1,
            meta={"engine": f"e-{item}"},
            artifacts={item: f"blob:{item}"},
        )

    seed_name = "test.seed_obs"
    fe_name = "test.foreach_obs"
    try:
        register_op(seed_name, seed_op, input_kinds=(), output_kind="records", klass="observe")
        register_op(
            fe_name,
            foreach_op,
            input_kinds=("records",),
            output_kind="text",
            klass="observe",
            check_args=lambda a: None,
        )
        plan_doc = {
            "version": "ctx.plan/v1",
            "objective": {"kind": "diagnose", "question": "foreach parallel"},
            "budget": {"wall_seconds": 30},
            "steps": [
                {"id": "seed", "op": seed_name, "args": {}},
                {"id": "fan", "op": fe_name, "input": "seed", "foreach": "item", "cap": 8, "args": {"tag": "{item}"}},
            ],
        }
        text, rc = execute_plan(ws, store, plan_doc)
        assert rc == 0, text
        inv_id = _extract_run_id(text)
        manifest = store.get_manifest(inv_id)
        fan_blob = manifest["nodes"]["fan"]["blob"]
        doc = json.loads(store.get_blob(fan_blob).decode("utf-8"))
        assert [row["val"] for row in doc["rows"]] == ["x", "y", "z"]
        assert doc["omitted"] == 3
        assert doc["meta"]["foreach"] == 3
        assert doc["artifacts"] == {"x": "blob:x", "y": "blob:y", "z": "blob:z"}
    finally:
        plan_ops.OPS.pop(seed_name, None)
        plan_ops.OPS.pop(fe_name, None)
        store.close()
