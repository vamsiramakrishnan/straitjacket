"""Async tool boundary for any embedding harness; no provider SDK dependency.

Every worker owns its Store connection. Process cancellation is cooperative
at capture, shielded until the owned process group is stopped and partial
evidence has been published. No process-global cwd or environment mutation.
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, replace
import hashlib
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
import uuid

from ctx.execution import run_capture
from ctx.refgrammar import ALL_RUNS
from ctx.store import Store, canonical_json
from ctx.toolresult import CommandResult, render_command_result
from ctx.tooltelemetry import record_tool_call
from ctx.workspace import _git_common_repo_root, resolve_workspace

__all__ = ["READ_OPS", "ToolSession", "CommandResult"]

READ_OPS: frozenset[str] = frozenset({
    "get", "search", "stats", "map", "def", "refs", "diag",
    "callers", "callees", "impact", "diff", "q", "pack", "repo", "investigate",
})


#: Operations that execute something: counted as calls, never as retrievals.
_CALL_OPS: frozenset[str] = frozenset({"run", "eval", "repair"})


def _timeout(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or value <= 0:
        raise ValueError("timeout must be a positive finite number")
    return float(value)


def _str_seq(value: Sequence[str] | None, name: str) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, (str, bytes, bytearray)):
        raise ValueError(f"{name} must be a sequence of strings, not {type(value).__name__}")
    items = list(value)
    if not all(isinstance(item, str) for item in items):
        raise ValueError(f"{name} must contain only strings")
    return items


def _format_range(value: str | tuple[int, int] | list[int] | None, name: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        if not value.strip():
            raise ValueError(f"{name} must be a non-empty range string")
        return value.strip()
    if isinstance(value, (tuple, list)) and len(value) == 2:
        a, b = value
        if type(a) is not int or type(b) is not int or a < 0 or b < a:
            raise ValueError(f"{name} tuple must be (start, end) integers")
        return f"{a}:{b}"
    raise ValueError(f"{name} must be 'start:end' or a (start, end) tuple")


class ToolSession:
    """A workspace-scoped tool session sharing the CLI's capture and retrieval.

    Commands retain the caller's OS authority. Workspace scope constrains cwd
    and retrieval, not what an executable can do. env is an explicit child-only
    overlay; values are never written to manifests or telemetry.
    """

    def __init__(
        self,
        workspace: str | os.PathLike[str],
        *,
        timeout: float = 600,
        max_tokens: int | None = None,
        env: Mapping[str, str] | None = None,
        producer: str = "sdk",
        durable: bool = False,
        task_id: str | None = None,
        limits: Any = None,
        context_epoch: str | None = None,
        retry_failed: bool = False,
    ) -> None:
        self.root: Path = resolve_workspace(str(workspace)).root
        self.timeout: float = _timeout(timeout)
        if max_tokens is not None and (type(max_tokens) is not int or not 64 <= max_tokens <= 4000):
            raise ValueError("max_tokens must be an integer in 64..4000")
        self.max_tokens: int | None = max_tokens
        self.env: dict[str, str] = dict(env or {})
        self.producer: str = producer
        self._refs: set[str] = set()
        self._lock = threading.Lock()
        self._metrics: dict[str, int] = {"custom_tool_calls": 0, "delivered_bytes": 0, "retrieval_calls": 0}
        self._execution_lock = threading.RLock()
        self._delivery: dict[str, Any] = {}
        self.context_epoch: str = ""
        self.set_context_epoch(uuid.uuid4().hex if context_epoch is None else context_epoch)
        # Hosts that cannot signal context loss must receive full reads.
        self.reuse: bool = context_epoch is not None
        self.task_id: str | None = None
        self._call_seconds: float | None = None
        self.retry_failed: bool = retry_failed
        if durable or task_id is not None or limits is not None:
            from ctx.task_runtime import TaskRuntime
            from ctx import taskledger
            ws = self._workspace()
            store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
            try:
                task_id = taskledger.new_task_id() if task_id is None else task_id
                taskledger._check_task_id(task_id)
                if taskledger.ledger_path(ws.root, task_id).exists():
                    runtime = TaskRuntime(ws, store, task_id)
                    if limits is not None and runtime.limits != limits:
                        raise ValueError("execution limits are immutable on resume")
                else:
                    runtime = TaskRuntime.create(ws, store, task_id=task_id,
                        goal="ToolSession evidence and repair", limits=limits)
                self.task_id = runtime.task_id
                # Limits are immutable for the task's life (checked above on
                # resume), so the per-call cap can be read once.
                self._call_seconds = runtime.limits.call_seconds
                state = runtime.checkpoint_value("tools.session", {})
                self._admit(" ".join(state.get("handles", [])))
                if state.get("epoch") == self.context_epoch:
                    self._delivery = state.get("files", {})
            finally:
                store.close()

    def set_context_epoch(self, epoch: str) -> None:
        """Call after context loss/compaction; reuse never crosses this boundary."""
        if not isinstance(epoch, str) or not epoch or len(epoch) > 200:
            raise ValueError("context_epoch needs 1..200 characters")
        with self._execution_lock:
            if epoch != getattr(self, "context_epoch", None):
                self._delivery = {}
            self.context_epoch = epoch
            self.reuse = True

    @property
    def call_timeout(self) -> float:
        """The longest one call can run: ``timeout``, capped by a durable task's
        ``call_seconds``. A larger ``timeout_seconds`` is accepted up to
        ``timeout`` but stopped here (typed ``timed_out``); the task's
        remaining wall budget can stop a call sooner."""
        if self._call_seconds is None:
            return self.timeout
        return min(self.timeout, self._call_seconds)

    @property
    def workspace_id(self) -> str:
        """Stable workspace id shared across all linked git worktrees of this repo."""
        return self._workspace().workspace_id

    @property
    def commondir(self) -> Path:
        """Shared git repository root (via commondir for linked worktrees), or workspace root."""
        common = _git_common_repo_root(self.root)
        return common.resolve() if common is not None else self.root.resolve()

    def window_state(self) -> dict[str, Any]:
        """Fail-open live window telemetry from ``CTX_WINDOW_FILE`` or local proxy."""
        from ctx.proxywindow import read_window_doc

        return read_window_doc(self.root)

    @contextmanager
    def _scope(self, ws: Any, store: Store, stop: threading.Event, *, serialize: bool = False):
        from ctx.task_runtime import TaskRuntime, ExecutionPaused
        locked = self.task_id is not None or serialize
        if locked:
            while not self._execution_lock.acquire(timeout=.05):
                if stop.is_set():
                    raise ExecutionPaused("cancelled")
        try:
            if self.task_id is None:
                try:
                    yield None
                finally:
                    if stop.is_set():
                        self._delivery = {}
                return
            runtime = TaskRuntime(ws, store, self.task_id, retry_failed=self.retry_failed)
            with runtime.active():
                state = runtime.checkpoint_value("tools.session", {})
                self._admit(" ".join(state.get("handles", [])))
                self._delivery = state.get("files", {}) if state.get("epoch") == self.context_epoch else {}
                try:
                    if stop.is_set():
                        raise ExecutionPaused("cancelled")
                    yield runtime
                finally:
                    if stop.is_set():
                        self._delivery = {}
                    runtime.checkpoint("tools.session", {"epoch": self.context_epoch,
                        "files": self._delivery, "handles": list(self.handles)}, evidence=self.handles)
        finally:
            if locked:
                self._execution_lock.release()

    def _perform(
        self,
        runtime: Any,
        key: str | None,
        op: str,
        request: dict[str, Any],
        function: Any,
        *,
        kind: str = "observe",
        timeout: float | None = None,
    ) -> Any:
        if key is not None and (not isinstance(key, str) or not key or len(key) > 200):
            raise ValueError("operation_key needs 1..200 characters")
        if runtime is None:
            return function(self.timeout if timeout is None else timeout)
        if kind == "mutate" and any(r["kind"] == "mutate" and r["status"] == "uncertain"
                                    for r in runtime.state().operations.values()):
            runtime.pause("uncertain_mutation")
        key = key or f"tool-{len(runtime.state().operations):06d}"
        if not isinstance(key, str) or not key or len(key) > 200:
            raise ValueError("operation_key needs 1..200 characters")
        return runtime.perform(key, op, request, function, kind=kind,
                               timeout=min(self.timeout if timeout is None else timeout, runtime.limits.call_seconds))

    @property
    def handles(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._refs))

    @property
    def metrics(self) -> dict[str, int]:
        with self._lock:
            return dict(self._metrics)

    def _record(self, store: Store, **row: Any) -> None:
        with self._lock:
            self._metrics["custom_tool_calls"] += 1
            self._metrics["delivered_bytes"] += row["delivered_bytes"]
            self._metrics["retrieval_calls"] += row["op"] not in _CALL_OPS
        record_tool_call(store, **row)

    def _admit(self, text: str) -> None:
        with self._lock:
            self._refs.update(
                m.group(0)
                for m in re.finditer(r"\b(?:run|blob|snapshot|checkpoint):[0-9a-f]{6,64}\b", text)
            )

    def _workspace(self) -> Any:
        # Refresh gitHead and committed policy after edits/commits. Keep budgets
        # on a per-call copy; parallel tools cannot loosen one another's policy.
        ws = resolve_workspace(str(self.root))
        # The embedding API promises one root even when the interactive CLI's
        # committed policy permits outside reads. Tighten the existing path
        # mechanism rather than translating an outside cwd back into the root.
        ws = replace(ws, config=replace(ws.config,
            workspace=replace(ws.config.workspace, allow_outside_root=False)))
        if self.max_tokens is not None:
            b = ws.config.budgets
            ws = replace(ws, config=replace(ws.config, budgets=replace(b,
                result_tokens=min(b.result_tokens, self.max_tokens),
                digest_tokens=min(b.digest_tokens, self.max_tokens))))
        return ws

    async def _worker(self, function: Any, *args: Any) -> Any:
        stop = threading.Event()
        task = asyncio.create_task(asyncio.to_thread(function, stop, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            stop.set()
            # Repeated caller cancellation must not detach the cleanup worker.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if task.done() and not task.cancelled():
                task.exception()  # consume a cleanup error; cancellation wins
            raise

    async def run(
        self,
        command: str | Sequence[str],
        *,
        working_directory: str = "",
        timeout_seconds: float | None = None,
        focus: str | None = None,
        delivery: str = "auto",
        operation_key: str | None = None,
    ) -> CommandResult:
        """Execute argv, or an explicit Bash command string, with typed status."""
        return await self._command(command, working_directory, timeout_seconds, focus, delivery, operation_key, False)

    async def run_model(
        self,
        command: str | Sequence[str],
        *,
        working_directory: str = "",
        timeout_seconds: float | None = None,
        focus: str | None = None,
        delivery: str = "auto",
        operation_key: str | None = None,
    ) -> str:
        """Execute with compact model delivery and measure the actual view bytes."""
        return await self._command(command, working_directory, timeout_seconds, focus, delivery, operation_key, True)

    async def _command(
        self,
        command: str | Sequence[str],
        working_directory: str,
        timeout_seconds: float | None,
        focus: str | None,
        delivery: str,
        operation_key: str | None,
        model_view: bool,
    ) -> Any:
        timeout = self._launch_timeout(timeout_seconds, delivery)
        if isinstance(command, str) and not command.strip():
            raise ValueError("command must not be empty")
        argv = ["bash", "-lc", command] if isinstance(command, str) else list(command)
        if not argv or not all(isinstance(a, str) for a in argv) or not argv[0] or "\x00" in "".join(argv):
            raise ValueError("command needs nonempty argv or a shell string")
        return await self._worker(self._run, ("run", argv), working_directory, timeout, focus, delivery, operation_key, model_view)

    def _launch_timeout(self, timeout_seconds: float | None, delivery: str) -> float:
        timeout = self.timeout if timeout_seconds is None else _timeout(timeout_seconds)
        if timeout > self.timeout:
            raise ValueError("command timeout exceeds the session timeout")
        if delivery not in {"auto", "digest"}:
            raise ValueError("delivery must be auto or digest")
        return timeout

    async def eval(
        self,
        script: str,
        *,
        working_directory: str = "",
        timeout_seconds: float | None = None,
        focus: str | None = None,
        delivery: str = "auto",
        operation_key: str | None = None,
    ) -> CommandResult:
        """Run a Python script in a fresh ``python -I`` child, with typed status.

        The script is fed on stdin and stored as a blob; the manifest records
        ``python3 -I -`` and an ``eval`` section. The script finds ``ws``
        (``files``, ``read``, ``search`` over the files ctx exposes) in its
        globals. Credential-like environment variables are not passed, so a
        script does not print one by accident; that is not a security
        boundary (the child can read this process's environment). The
        session's ``env`` overlay is passed. See :mod:`ctx.codeeval`.
        """
        return await self._script(script, working_directory, timeout_seconds, focus, delivery, operation_key, False)

    async def eval_model(
        self,
        script: str,
        *,
        working_directory: str = "",
        timeout_seconds: float | None = None,
        focus: str | None = None,
        delivery: str = "auto",
        operation_key: str | None = None,
    ) -> str:
        """Run a script with compact model delivery and measure the actual view bytes."""
        return await self._script(script, working_directory, timeout_seconds, focus, delivery, operation_key, True)

    async def _script(
        self,
        script: str,
        working_directory: str,
        timeout_seconds: float | None,
        focus: str | None,
        delivery: str,
        operation_key: str | None,
        model_view: bool,
    ) -> Any:
        timeout = self._launch_timeout(timeout_seconds, delivery)
        if not isinstance(script, str) or not script.strip():
            raise ValueError("script must be a non-empty string")
        return await self._worker(self._run, ("eval", script), working_directory, timeout, focus, delivery, operation_key, model_view)

    def _run(
        self,
        stop: threading.Event,
        launch: tuple[str, Any],
        cwd: str,
        timeout: float,
        focus: str | None,
        delivery: str,
        operation_key: str | None,
        model_view: bool,
    ) -> Any:
        """One captured child process: ``("run", argv)`` or ``("eval", script)``.

        Both share confinement, cancellation, the durable operation journal,
        rendering, handle admission and telemetry; an eval differs only in
        what is launched (:func:`ctx.codeeval.prepare`) and its environment.
        """
        from ctx.retrieval import record_telemetry
        op, payload = launch
        started = time.monotonic()
        if stop.is_set():
            from ctx.execution import ExecutionError
            raise ExecutionError("command cancelled before launch")
        ws = self._workspace()
        workdir = ws.confine(cwd or ".", must_exist=True)
        if not workdir.is_dir():
            raise ValueError("working_directory must be a directory")
        store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
        try:
            with ExitStack() as stack, self._scope(ws, store, stop) as runtime:
                if op == "eval":
                    from ctx import codeeval
                    spec = stack.enter_context(codeeval.prepare(ws, store, payload))
                    argv, stdin, record_argv = spec.argv, spec.stdin, spec.record_argv
                    extra: dict[str, Any] = {"eval": spec.eval_section}
                    identity: dict[str, Any] = spec.identity
                    env = codeeval.child_environment(os.environ, self.env)
                else:
                    argv, stdin, record_argv, extra = payload, None, None, {}
                    identity = {"argv": payload}
                    env = {**os.environ, **self.env}
                def capture_command(allowance):
                    from ctx.task_runtime import OperationResult
                    capture = run_capture(ws, argv, cwd=ws.relativize(workdir) or ".", timeout=allowance,
                        store=store, cancelled=lambda: stop.is_set() or bool(runtime and runtime.cancelled()), env=env,
                        output_bytes=runtime.limits.capture_bytes if runtime else None,
                        stdin_bytes=stdin, record_argv=record_argv)
                    # Provenance rides in the final manifest, as `ctx py` does it.
                    capture.manifest.update(extra)
                    result = render_command_result(ws, store, capture, focus=focus, delivery=delivery,
                                                   reflex_arc=op == "run")
                    self._admit(result.ref)
                    value = {"result": result.as_dict(), "raw_bytes": sum(s["bytes"] for s in capture.manifest["streams"].values())}
                    return OperationResult(value, succeeded=not (result.timed_out or result.cancelled or result.output_limited)) if runtime else value
                value = self._perform(runtime, operation_key, "tool." + op, {**identity,
                    "cwd": ws.relativize(workdir) or ".", "focus": focus, "delivery": delivery,
                    "environmentHash": hashlib.sha256(canonical_json(env)).hexdigest(),
                    "budget": ws.config.budgets.result_tokens}, capture_command, kind="mutate", timeout=timeout)
                result = CommandResult.from_dict(value["result"])
                self._admit(result.ref)
            text = result.to_model(max_bytes=ws.config.budgets.result_tokens * 4) if model_view else result.to_json()
            delivered = 0 if stop.is_set() else len(text.encode())
            raw = value["raw_bytes"]
            record_telemetry(store, op, raw, delivered)
            self._record(store, op=op, delivered_bytes=delivered,
                elapsed_seconds=time.monotonic()-started, captured_bytes=raw, result=result,
                producer=self.producer)
            return text if model_view else result
        except Exception as exc:
            self._record(store, op=op, delivered_bytes=0, elapsed_seconds=time.monotonic()-started,
                error=type(exc).__name__, producer=self.producer)
            raise
        finally:
            store.close()

    async def retrieve(
        self,
        op: str,
        *,
        ref: str | None = None,
        patterns: Sequence[str] | None = None,
        selector: Mapping[str, Any] | None = None,
        options: Mapping[str, Any] | None = None,
        operation_key: str | None = None,
    ) -> str:
        """Typed observe-only retrieval; shares the MCP's bounded dispatch."""
        if op not in READ_OPS:
            raise ValueError("operation is not a read operation")
        from ctx.refs import parse_ref
        if ref is not None and not (op == "search" and ref == ALL_RUNS) and parse_ref(ref).workspace_alias:
            raise ValueError("cross-workspace retrieval is outside this session")
        if options and "workspace" in options:
            raise ValueError("workspace overrides are outside this session")
        for key in ("refA", "refB", "target"):
            if options and isinstance(options.get(key), str) and options[key].startswith("ws:"):
                raise ValueError("cross-workspace retrieval is outside this session")
        if patterns is not None and (not isinstance(patterns, (list, tuple)) or not 1 <= len(patterns) <= 16 or not all(isinstance(p, str) for p in patterns)):
            raise ValueError("patterns must contain 1..16 strings")
        return await self._worker(self._retrieve, {"op": op, "ref": ref,
            "patterns": list(patterns or []), "selector": dict(selector or {}), "options": dict(options or {})}, operation_key)

    def _retrieve(self, stop: threading.Event, args: dict[str, Any], operation_key: str | None) -> str:
        from ctx.mcp import dispatch_bounded
        started = time.monotonic()
        ws = self._workspace()
        store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
        try:
            if stop.is_set():
                return ""
            # No workspace override, task/send or execute operations admitted.
            with self._scope(ws, store, stop, serialize=True) as runtime:
                # Plans charge their leaves to this same root rather than a
                # second nested budget or a single unaccounted batch.
                if args["op"] == "investigate":
                    key = operation_key or f"plan-{len(runtime.state().operations) if runtime else 0}"
                    text = dispatch_bounded(ws, store, args, runtime=runtime.child(key) if runtime else None)
                else:
                    value = self._perform(runtime, operation_key, "tool." + args["op"], args,
                        lambda allowance: {"text": dispatch_bounded(ws, store, args)})
                    text = value["text"]
                self._admit(text)
            self._record(store, op=args["op"], delivered_bytes=0 if stop.is_set() else len(text.encode("utf-8", "surrogateescape")),
                elapsed_seconds=time.monotonic()-started, producer=self.producer)
            return text
        except Exception as exc:
            self._record(store, op=args["op"], delivered_bytes=0, elapsed_seconds=time.monotonic()-started,
                error=type(exc).__name__, producer=self.producer)
            raise
        finally:
            store.close()

    async def get(
        self,
        ref: str,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
        span: str | None = None,
        symbol: str | None = None,
        bytes: str | tuple[int, int] | None = None,
        records: str | tuple[int, int] | None = None,
        json_pointer: str | None = None,
        hashlines: bool = False,
        fresh: bool = False,
        operation_key: str | None = None,
    ) -> str:
        """Read a bounded slice of a file or stored handle.

        Accepts ``start_line``/``end_line``, ``span``, ``symbol``, ``bytes``,
        ``records``, ``json_pointer``, and ``hashlines``.
        """
        if (start_line is None) != (end_line is None):
            raise ValueError("get needs an inclusive positive line range")
        if start_line is not None and (
            type(start_line) is not int or type(end_line) is not int or not 1 <= start_line <= end_line
        ):
            raise ValueError("get needs an inclusive positive line range")
        from ctx.refs import parse_ref
        parsed = parse_ref(ref)
        has_extra = any(x is not None for x in (span, symbol, bytes, records, json_pointer)) or bool(hashlines)
        if (
            parsed.kind == "repo"
            and not parsed.workspace_alias
            and start_line is not None
            and end_line is not None
            and not has_extra
        ):
            return await self.navigate(
                parsed.path,
                start_line=start_line,
                end_line=end_line,
                fresh=fresh,
                operation_key=operation_key,
            )
        selector: dict[str, Any] = {}
        if start_line is not None and end_line is not None:
            selector["lines"] = f"{start_line}:{end_line}"
        if span is not None:
            selector["span"] = span
        if symbol is not None:
            selector["symbol"] = symbol
        bytes_arg = _format_range(bytes, "bytes")
        if bytes_arg is not None:
            selector["bytes"] = bytes_arg
        records_arg = _format_range(records, "records")
        if records_arg is not None:
            selector["records"] = records_arg
        if json_pointer is not None:
            selector["jsonPointer"] = json_pointer
        if hashlines:
            selector["hashlines"] = True
        return await self.retrieve("get", ref=ref, selector=selector, operation_key=operation_key)

    async def navigate(
        self,
        path: str,
        *,
        symbol: str | None = None,
        start_line: int | None = None,
        end_line: int | None = None,
        mode: str = "auto",
        fresh: bool = False,
        operation_key: str | None = None,
    ) -> str:
        """Small files/ranges read directly; large files outline before bodies.

        Reuse applies only to complete lines delivered in this context epoch.
        Set fresh=True for a full view, including previously delivered lines.
        """
        if not isinstance(path, str) or not path or path.startswith(("ws:", "snapshot:", "run:", "blob:")):
            raise ValueError("navigate needs a repository path")
        if path.startswith("repo:"):
            path = path[5:]
        if mode not in {"auto", "outline"} or type(fresh) is not bool:
            raise ValueError("invalid navigation mode or fresh flag")
        if (start_line is None) != (end_line is None) or start_line is not None and (
            type(start_line) is not int or type(end_line) is not int or not 1 <= start_line <= end_line):
            raise ValueError("navigate needs an inclusive positive line range")
        if symbol is not None and (not isinstance(symbol, str) or not symbol or start_line is not None):
            raise ValueError("choose a symbol or line range")
        return await self._worker(self._navigate, path, symbol, start_line, end_line, mode, fresh, operation_key)

    def _navigate(
        self,
        stop: threading.Event,
        path: str,
        symbol: str | None,
        start: int | None,
        end: int | None,
        mode: str,
        fresh: bool,
        operation_key: str | None,
    ) -> str:
        from ctx.toolviews import navigate, MAX_SOURCE_BYTES
        from ctx.execution import snapshot_file
        ws = self._workspace()
        store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
        started = time.monotonic()
        try:
            with self._scope(ws, store, stop, serialize=True) as runtime:
                snap = snapshot_file(store, ws, path, max_bytes=MAX_SOURCE_BYTES)
                def observe(allowance):
                    text, refs = navigate(ws, store, path, self._delivery if self.reuse else {}, symbol=symbol,
                        start=start, end=end, mode=mode, fresh=fresh, snapshot=snap)
                    self._admit(" ".join(refs))
                    return {"text": text, "refs": refs}
                value = self._perform(runtime, operation_key, "tool.navigate", {
                    "path": path, "source": snap["blob"], "symbol": symbol,
                    "start": start, "end": end, "mode": mode, "fresh": fresh,
                    "epoch": hashlib.sha256(self.context_epoch.encode()).hexdigest(),
                    "reuse": self.reuse,
                    "budget": ws.config.budgets.result_tokens}, observe)
                self._admit(" ".join(value["refs"]))
            text = value["text"]
            self._record(store, op="navigate", delivered_bytes=0 if stop.is_set() else len(text.encode()),
                elapsed_seconds=time.monotonic()-started, producer=self.producer)
            return text
        except Exception as exc:
            self._record(store, op="navigate", delivered_bytes=0, elapsed_seconds=time.monotonic()-started,
                error=type(exc).__name__, producer=self.producer)
            raise
        finally:
            store.close()

    async def search(
        self,
        ref: str,
        pattern: str | Sequence[str],
        *,
        context: int = 3,
        fixed: bool = False,
        glob: str | None = None,
        scope: str | None = None,
        operation_key: str | None = None,
    ) -> str:
        if type(context) is not int or not 0 <= context <= 100:
            raise ValueError("context must be an integer in 0..100")
        patterns = [pattern] if isinstance(pattern, str) else list(pattern)
        options: dict[str, Any] = {"context": 0 if ref == ALL_RUNS else context, "fixed": fixed}
        if glob is not None:
            options["glob"] = glob
        if scope is not None:
            options["scope"] = scope
        return await self.retrieve("search", ref=ref, patterns=patterns, options=options, operation_key=operation_key)

    async def pack(
        self,
        task: str,
        *,
        budget_tokens: int | None = None,
        max_files: int | None = None,
        history: bool = True,
        as_json: bool = False,
        operation_key: str | None = None,
    ) -> str:
        """Build a ranked turn-one context pack for ``task``."""
        options: dict[str, Any] = {"task": task, "history": bool(history)}
        if budget_tokens is not None:
            options["budget"] = budget_tokens
        if max_files is not None:
            options["maxFiles"] = max_files
        if as_json:
            options["json"] = True
        return await self.retrieve("pack", options=options, operation_key=operation_key)

    async def checkpoint(
        self,
        goal: str | None = None,
        *,
        state: str | None = None,
        decisions: Sequence[str] | None = None,
        hypotheses: Sequence[str] | None = None,
        evidence: Sequence[str] | None = None,
        attempted: Sequence[str] | None = None,
        files: Sequence[str] | None = None,
        show: str | None = None,
        operation_key: str | None = None,
    ) -> str:
        """Create a pinned epoch checkpoint or display an existing one."""
        if show is None and (not isinstance(goal, str) or not goal.strip()):
            raise ValueError("checkpoint requires a non-empty goal or show handle")
        return await self._worker(
            self._checkpoint,
            goal,
            state,
            _str_seq(decisions, "decisions"),
            _str_seq(hypotheses, "hypotheses"),
            _str_seq(evidence, "evidence"),
            _str_seq(attempted, "attempted"),
            _str_seq(files, "files"),
            show,
            operation_key,
        )

    def _checkpoint(
        self,
        stop: threading.Event,
        goal: str | None,
        state: str | None,
        decisions: list[str] | None,
        hypotheses: list[str] | None,
        evidence: list[str] | None,
        attempted: list[str] | None,
        files: list[str] | None,
        show: str | None,
        operation_key: str | None,
    ) -> str:
        from ctx.checkpoint import create_checkpoint, show_checkpoint

        started = time.monotonic()
        ws = self._workspace()
        store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
        try:
            if stop.is_set():
                return ""
            with self._scope(ws, store, stop, serialize=True) as runtime:
                if show is not None:
                    value = self._perform(
                        runtime,
                        operation_key,
                        "tool.checkpoint",
                        {"show": show},
                        lambda allowance: {"text": show_checkpoint(store, ws, show)},
                    )
                    text = value["text"]
                else:
                    def _create(allowance):
                        cp_id, rendered = create_checkpoint(
                            store,
                            ws,
                            goal=str(goal),
                            state=state,
                            decisions=decisions,
                            hypotheses=hypotheses,
                            evidence=evidence,
                            attempted=attempted,
                            files=files,
                        )
                        return {"id": cp_id, "text": rendered}

                    value = self._perform(
                        runtime,
                        operation_key,
                        "tool.checkpoint",
                        {
                            "goal": goal,
                            "state": state,
                            "decisions": decisions,
                            "hypotheses": hypotheses,
                            "evidence": evidence,
                            "attempted": attempted,
                            "files": files,
                        },
                        _create,
                        kind="mutate",
                    )
                    text = value["text"]
                    if value.get("id"):
                        self._admit(f"checkpoint:{value['id']}")
                self._admit(text)
            self._record(
                store,
                op="checkpoint",
                delivered_bytes=0 if stop.is_set() else len(text.encode("utf-8", "surrogateescape")),
                elapsed_seconds=time.monotonic() - started,
                producer=self.producer,
            )
            return text
        except Exception as exc:
            self._record(
                store,
                op="checkpoint",
                delivered_bytes=0,
                elapsed_seconds=time.monotonic() - started,
                error=type(exc).__name__,
                producer=self.producer,
            )
            raise
        finally:
            store.close()

    async def intake(
        self,
        data: str | bytes,
        *,
        label: str = "paste",
        name: str | None = None,
        focus: str | None = None,
        operation_key: str | None = None,
    ) -> Any:
        """Store raw text or bytes in the workspace store and return an ``IntakeReceipt``."""
        if isinstance(data, str):
            raw = data.encode("utf-8")
        elif isinstance(data, (bytes, bytearray)):
            raw = bytes(data)
        else:
            raise ValueError("intake data must be str or bytes")
        return await self._worker(self._intake, raw, label, name, focus, operation_key)

    def _intake(
        self,
        stop: threading.Event,
        raw: bytes,
        label: str,
        name: str | None,
        focus: str | None,
        operation_key: str | None,
    ) -> Any:
        from ctx.intake import IntakeReceipt, intake_bytes

        started = time.monotonic()
        ws = self._workspace()
        store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
        try:
            with self._scope(ws, store, stop, serialize=True) as runtime:
                value = self._perform(
                    runtime,
                    operation_key,
                    "tool.intake",
                    {
                        "sha256": hashlib.sha256(raw).hexdigest(),
                        "label": label,
                        "name": name,
                        "focus": focus,
                    },
                    lambda allowance: asdict(intake_bytes(store, ws, raw, label=label, name=name, focus=focus)),
                )
                receipt = IntakeReceipt(**value)
                self._admit(receipt.address)
                self._admit(receipt.digest)
            self._record(
                store,
                op="intake",
                delivered_bytes=0 if stop.is_set() else len(receipt.digest.encode("utf-8", "surrogateescape")),
                captured_bytes=len(raw),
                elapsed_seconds=time.monotonic() - started,
                producer=self.producer,
            )
            return receipt
        except Exception as exc:
            self._record(
                store,
                op="intake",
                delivered_bytes=0,
                elapsed_seconds=time.monotonic() - started,
                error=type(exc).__name__,
                producer=self.producer,
            )
            raise
        finally:
            store.close()

    async def record_messages(self, messages: Iterable[Any], *, label: str = "") -> Any:
        """Save one Agent SDK session's messages and return a ``SessionRecord``:
        a transcript under ``ref`` that every read operation takes, and the
        messages as JSON lines under ``messages_ref``. Takes the SDK's message
        objects or their stream-json form, in order."""
        return await self._worker(self._record_messages, list(messages), label)

    def _record_messages(self, stop: threading.Event, messages: list[Any], label: str) -> Any:
        from ctx.sdkmessages import record_messages

        started = time.monotonic()
        ws = self._workspace()
        store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
        try:
            with self._scope(ws, store, stop, serialize=True):
                record = record_messages(store, ws, messages, label=label)
                self._admit(f"{record.ref} {record.messages_ref}\n{record.digest}")
            self._record(store, op="record_messages", delivered_bytes=len(record.digest.encode("utf-8")),
                         elapsed_seconds=time.monotonic() - started, producer=self.producer)
            return record
        finally:
            store.close()

    async def query(self, pipeline: str, *, operation_key: str | None = None) -> str:
        """Compose locate/narrow/read in one bounded, observe-only query."""
        return await self.retrieve("q", options={"pipeline": pipeline}, operation_key=operation_key)

    async def investigate(self, plan: Mapping[str, Any], *, operation_key: str | None = None) -> str:
        """Execute an observe-only evidence plan with aggregate bounded delivery."""
        return await self.retrieve("investigate", options={"plan": dict(plan)}, operation_key=operation_key)

    async def repair(
        self,
        failure_ref: str,
        *,
        request: dict[str, Any] | None = None,
        edit_receipt: str | None = None,
        targeted: Sequence[Any],
        regression: Sequence[Any],
        witnesses: Sequence[str] = (),
        operation_key: str | None = None,
    ) -> dict[str, Any]:
        """Apply an anchored request (or verify a receipt), then check exact bytes.

        ``targeted`` and ``regression`` are lists of edit_verification.Check.
        The first targeted argv must reproduce the observed failing command.
        """
        return await self._start_repair(failure_ref, request, edit_receipt, targeted, regression, witnesses, operation_key, False)

    async def repair_model(
        self,
        failure_ref: str,
        *,
        request: dict[str, Any] | None = None,
        edit_receipt: str | None = None,
        targeted: Sequence[Any],
        regression: Sequence[Any],
        witnesses: Sequence[str] = (),
        operation_key: str | None = None,
    ) -> str:
        """Repair with a bounded model summary; full proof stays addressable."""
        return await self._start_repair(failure_ref, request, edit_receipt, targeted, regression, witnesses, operation_key, True)

    async def _start_repair(
        self,
        failure_ref: str,
        request: dict[str, Any] | None,
        edit_receipt: str | None,
        targeted: Sequence[Any],
        regression: Sequence[Any],
        witnesses: Sequence[str],
        operation_key: str | None,
        model_view: bool,
    ) -> Any:
        if (request is None) == (edit_receipt is None):
            raise ValueError("provide an edit request or an applied edit receipt")
        return await self._worker(self._repair, failure_ref, request, edit_receipt,
                                  list(targeted), list(regression), tuple(witnesses), operation_key, model_view)

    def _repair(
        self,
        stop: threading.Event,
        failure_ref: str,
        request: dict[str, Any] | None,
        edit_receipt: str | None,
        targeted: list[Any],
        regression: list[Any],
        witnesses: tuple[str, ...],
        operation_key: str | None,
        model_view: bool,
    ) -> Any:
        from ctx.toolrepair import repair
        ws = self._workspace()
        store = Store(ws.workspace_id, retention_days=ws.config.store.retention_days, workspace_root=ws.root)
        started = time.monotonic()
        try:
            with self._scope(ws, store, stop, serialize=True) as runtime:
                key = operation_key or f"repair-{len(runtime.state().operations) if runtime else 0}"
                result = repair(ws, store, failure_ref, request=request, edit_receipt=edit_receipt,
                    targeted=targeted, regression=regression, witnesses=witnesses, key=key,
                    perform=lambda name, op, inputs, fn, **kwargs: self._perform(runtime, name, op, inputs, fn, **kwargs),
                    cancelled=lambda: stop.is_set() or bool(runtime and runtime.cancelled()),
                    env={**os.environ, **self.env},
                    capture_bytes=runtime.limits.capture_bytes if runtime else 262144)
                self._admit(" ".join([result["repairRef"], result["verificationRef"], result["editReceipt"],
                                      *(c["runRef"] for c in result["checks"])]))
            if model_view:
                from ctx.toolresult import fit_model_view
                head = f"[ctx repair outcome={result['outcome']}]\nproof: {result['repairRef']}\n"
                body = "\n".join(f"{c['role']} {c['kind']}: {'passed' if c['passed'] else 'failed'} {c['runRef']}" for c in result["checks"])
                body += f"\nchecks completed: {len(result['checks'])}/{len(targeted)+len(regression)}; inputs: {len(result['inputs'])} files\nfull: ctx get {result['repairRef']}"
                returned = fit_model_view(head, body, result["repairRef"], ws.config.budgets.result_tokens * 4)
            else:
                returned = result
            self._record(store, op="repair", delivered_bytes=0 if stop.is_set() else (len(returned.encode()) if model_view else len(canonical_json(returned))),
                elapsed_seconds=time.monotonic()-started, producer=self.producer)
            return returned
        except Exception as exc:
            self._record(store, op="repair", delivered_bytes=0, elapsed_seconds=time.monotonic()-started,
                error=type(exc).__name__, producer=self.producer)
            raise
        finally:
            store.close()

    async def export(self, path: str | os.PathLike[str]) -> Any:
        """Export this session's observed handles through the existing capsule."""
        return await self._worker(self._export, Path(path))

    def _export(self, stop: threading.Event, path: Path) -> Any:
        from ctx.capsule import export
        ws = self._workspace()
        store = Store(ws.workspace_id, workspace_root=ws.root)
        try:
            return export(store, list(self.handles), path)
        finally:
            store.close()
