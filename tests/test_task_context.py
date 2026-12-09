import io
import json
from types import SimpleNamespace

from conftest import make_store, make_ws
from ctx import task_context
from ctx.digest import digest_output, render_run_digest


def test_prompt_replaces_and_clears_context(monkeypatch, tmp_path):
    path = tmp_path / "task.json"
    monkeypatch.setenv("CTX_TASK_CONTEXT_FILE", str(path))
    monkeypatch.setenv("CTX_TASK_QUERY", "stale parent")
    assert task_context.current_query() is None
    task_context.submit_prompt({"prompt": "cache latency"})
    assert task_context.current_query() == "cache latency"
    task_context.submit_prompt({"prompt": "permissions"})
    assert task_context.current_query() == "permissions"
    task_context.submit_prompt({})
    assert task_context.current_query() is None


def test_bad_prompt_event_clears_old_task(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("CTX_TASK_CONTEXT_FILE", str(tmp_path / "task.json"))
    task_context.submit_prompt({"prompt": "old"})
    monkeypatch.setattr("sys.stdin", io.StringIO("malformed"))
    assert task_context.main_prompt() == 0
    assert json.loads(capsys.readouterr().out) == {}
    assert task_context.current_query() is None


def test_automatic_query_override_and_turn_change(state_home, workspace_dir, monkeypatch):
    monkeypatch.delenv("CTX_TASK_CONTEXT_FILE", raising=False)
    monkeypatch.delenv("CTX_TASK_QUERY", raising=False)
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    text = "noise\n" * 10000 + "cache latency p95=400ms\npermissions mode=0644\n"
    _, rid = digest_output(store, ws, "opaque", text)
    manifest = store.get_manifest(rid)
    baseline = render_run_digest(store, ws, manifest, focus="")[0]
    monkeypatch.setenv("CTX_TASK_QUERY", "cache latency")
    auto, meta = render_run_digest(store, ws, manifest)
    assert "text/focus-v2" in auto and "cache latency p95=400ms" in auto
    assert auto == render_run_digest(store, ws, manifest, focus="cache latency")[0]
    assert baseline == render_run_digest(store, ws, manifest, focus="")[0]
    monkeypatch.setenv("CTX_TASK_QUERY", "permissions")
    updated, updated_meta = render_run_digest(store, ws, manifest)
    assert "permissions mode=0644" in updated
    assert meta["digest"]["focusHash"] != updated_meta["digest"]["focusHash"]


def test_orchestrator_sets_subtask_without_parent_or_checkpoint_leak(monkeypatch, tmp_path):
    from ctx.hosts import detect_all
    from ctx.orchestrator import _launch_host

    host = next(h for h in detect_all(which=lambda b: "/bin/" + b) if h.name == "codex")
    monkeypatch.setenv("CTX_TASK_CONTEXT_FILE", "/parent/session.json")
    monkeypatch.setenv("CTX_TASK_QUERY", "parent task")
    seen = []

    def run(argv, **kwargs):
        seen.append(kwargs["env"])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("ctx.orchestrator._run_bounded", run)
    for goal in ("cache latency", "permissions"):
        _launch_host(host, tmp_path, "prompt with private checkpoint", "ctx",
                     timeout=5, task_query=goal)
    assert [env["CTX_TASK_QUERY"] for env in seen] == ["cache latency", "permissions"]
    assert all("CTX_TASK_CONTEXT_FILE" not in env for env in seen)
    assert task_context.current_query() is None  # parent file is still absent


def test_prompt_hook_is_installed():
    from ctx.installer import claude_hook_settings

    hooks = claude_hook_settings("ctx")["hooks"]["UserPromptSubmit"]
    assert hooks[0]["hooks"][0]["command"] == "ctx hook claude-code user-prompt-submit"


def test_extract_tool_intent_and_working_set_determinism(state_home, workspace_dir, monkeypatch):
    monkeypatch.delenv("CTX_TASK_CONTEXT_FILE", raising=False)
    monkeypatch.delenv("CTX_TASK_QUERY", raising=False)
    ws = make_ws(workspace_dir)

    # Generic empty calls produce empty intent and None focus (deterministic headless behavior).
    assert task_context.extract_tool_intent("mcp__github__list_commits", {}) == ""
    assert task_context.current_focus_context(str(ws.root)) is None

    # Extraction handles Grep, Read, rg, pytest -k, and jq, while filtering secrets.
    assert "authenticate_user" in task_context.extract_tool_intent(
        "Grep", {"pattern": "authenticate_user", "path": "src/auth_handler.py"}
    )
    assert "rate_limit" in task_context.extract_tool_intent(
        "Bash", {}, command="rg -n rate_limit src/billing.py"
    )
    assert "retry_backoff" in task_context.extract_tool_intent(
        "Bash", {}, command="pytest -k retry_backoff tests/test_net.py"
    )
    assert task_context.extract_tool_intent(
        "Read", {"file_path": "/repo/.env"}
    ) == ""

    # Prompt alone returns verbatim; prompt + working set + micro-intent composes cleanly.
    monkeypatch.setenv("CTX_TASK_QUERY", "cache latency")
    assert task_context.current_focus_context(str(ws.root)) == "cache latency"
    task_context.note_working_set(
        str(ws.root),
        files=("src/token_bucket.py", "/etc/secret.env"),
        symbols=("refill_tokens",),
        intent="burst",
    )
    ws_doc = task_context.read_working_set(str(ws.root))
    assert ws_doc["files"] == ["src/token_bucket.py"]
    assert ws_doc["symbols"] == ["refill_tokens"]
    combined = task_context.current_focus_context(
        str(ws.root), tool_intent="rate_limiter"
    )
    assert combined is not None
    assert combined.startswith("cache latency ")
    for tok in ("rate_limiter", "refill_tokens", "token_bucket", "burst"):
        assert tok in combined


def test_auto_focus_extends_to_search_and_json_profiles(state_home, workspace_dir, monkeypatch):
    monkeypatch.delenv("CTX_TASK_CONTEXT_FILE", raising=False)
    monkeypatch.setenv("CTX_TASK_QUERY", "authenticate_token")
    ws = make_ws(workspace_dir)
    store = make_store(ws)

    grep_lines = "\n".join(
        [f"src/mod_{i}.py:{i + 1}: helper_{i}(x)" for i in range(14)]
        + ["src/auth.py:42: def authenticate_token(user): return True"]
    ) + "\n"
    auto_search, rid_s = digest_output(store, ws, "Bash", grep_lines, argv=["rg", "-n", "def", "src"])
    meta_s = store.get_manifest(rid_s)
    assert meta_s["digest"]["profile"] == "search/v1"
    unfocused_s, meta_us = render_run_digest(store, ws, meta_s, focus="")
    assert meta_s["digest"]["focusHash"] != meta_us["digest"]["focusHash"]
    assert meta_s["digest"]["focusHash"] == render_run_digest(store, ws, meta_s, focus="authenticate_token")[1]["digest"]["focusHash"]

    rows = [{"id": i, "service": f"svc_{i}", "note": "ok", "region": "us"} for i in range(15)]
    rows.append({"id": 99, "service": "auth_gateway", "note": "authenticate_token failed", "region": "us"})
    auto_json, rid_j = digest_output(store, ws, "Bash", json.dumps(rows), argv=["curl", "http://x"])
    meta_j = store.get_manifest(rid_j)
    assert meta_j["digest"]["profile"] == "json/v1"
    unfocused_j, meta_uj = render_run_digest(store, ws, meta_j, focus="")
    assert meta_j["digest"]["focusHash"] != meta_uj["digest"]["focusHash"]
    assert auto_search != "" and unfocused_s != "" and unfocused_j != ""
