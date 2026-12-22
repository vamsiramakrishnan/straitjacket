#!/usr/bin/env python3
"""`ctx agy` — a headless, harnessed Antigravity CLI built on the Agent SDK.

The worker authenticates with ``GEMINI_API_KEY`` and owns its tool
implementations. The configured tools use ctx to bound evidence before they
return it to the model. The native Antigravity CLI uses its own credentials,
tools, and hook contract.

What is replaced
----------------
The command-output profile replaces RUN_COMMAND and exposes ctx_get/ctx_search.
File reading (view_file) and editing stay native. --tool-profile full also replaces
VIEW_FILE, SEARCH_DIR, LIST_DIR and FIND_FILE through the same public ToolSession.
--tool-profile code (opt-in) is full without view_file and search_dir, plus
ctx_code, which runs one Python script through ToolSession.eval; the launcher
refuses it without --approve-commands, which ctx_code needs, and with
--no-contain, which has no ctx tools.
A contained run keeps only the native builtins NATIVE_BUILTINS names
(create_file, edit_file and finish, plus view_file in command-output); every
other builtin, a later SDK's new ones included, is off. --no-contain keeps the
SDK's default set.
All tools are async; command termination is typed and cancellation belongs to
shared capture. No private manifest directory or printed-header parsing.

Safety policy
-------------
google-antigravity refuses to start an agent with write tools and no policy.
A print-mode run has nobody to confirm a command, so unless the caller passes
policies=, the tools that execute commands or code (COMMAND_TOOLS) are denied
with a reason the model sees, and every other tool is allowed by a wildcard
rule that is not named "allow_all" (that name alone switches off the SDK's
workspace containment). --approve-commands approves COMMAND_TOOLS instead.

Install
-------
The SDK conflicts with the system PyJWT, so it lives in its own venv::

    python -m venv /tmp/agy-venv
    /tmp/agy-venv/bin/pip install google-antigravity ctx-harness
    GEMINI_API_KEY=... /tmp/agy-venv/bin/python contrib/ctx-agy/ctx_agy.py \
        -p "fix the failing test" --model gemini-3.6-flash

Flag names mirror the real CLI (``-p/--print``, ``--model``) so it can stand in
where ``agy`` would be launched.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import sys

# Provider imports are inside run(); local tool tests need no vendor SDK.
FLOODING_BUILTINS = ("RUN_COMMAND", "VIEW_FILE", "SEARCH_DIR", "LIST_DIR", "FIND_FILE")
TOOL_PROFILES = ("command-output", "full", "code")

#: The native builtins a contained run keeps, by ``BuiltinTools`` member name.
#: run() passes them as the SDK's ``enabled_tools``, which switches every other
#: builtin off: run_command and the file views ctx replaces, and also
#: search_web, read_url_content, invoke_subagent, run_workflow, schedule,
#: generate_image and ask_question (0.1.24), and any builtin a later SDK adds.
#: The command-output profile keeps the native view_file; full and code replace
#: it. ``--no-contain`` keeps the SDK's own default set, the native baseline.
NATIVE_BUILTINS = {
    "command-output": ("VIEW_FILE", "CREATE_FILE", "EDIT_FILE", "FINISH"),
    "full": ("CREATE_FILE", "EDIT_FILE", "FINISH"),
    "code": ("CREATE_FILE", "EDIT_FILE", "FINISH"),
}

#: Tools that execute commands or code: ctx's run_command (and, under
#: --no-contain, the native builtin of the same name), ctx_repair and ctx_code.
COMMAND_TOOLS = ("run_command", "ctx_repair", "ctx_code")

#: Default ctx_code timeout in seconds; never above the run's timeout.
CODE_TIMEOUT = 120.0


def command_refusal(tool: str) -> str:
    """The deny reason the model sees for a command tool without approval."""
    return (f"{tool} is refused: this print-mode run was started without --approve-commands, "
            "so tools that run commands or code are refused. Answer with the read-only tools.")


def code_profile_refusal() -> str:
    """Why the launcher refuses --tool-profile code without --approve-commands."""
    return ("--tool-profile code needs --approve-commands: without it ctx_code is refused on "
            "every call, and the profile has no view_file or search_dir. Pass --approve-commands, "
            "or use --tool-profile full.")


def uncontained_code_refusal() -> str:
    """Why the launcher refuses --tool-profile code with --no-contain."""
    return ("--tool-profile code cannot be combined with --no-contain: an uncontained run has "
            "the native builtins and no ctx tools, so there is no ctx_code and the profile would "
            "change nothing. Drop --no-contain (and pass --approve-commands), or drop "
            "--tool-profile code for the native baseline.")


def capabilities(capabilities_config, builtin_tools, profile="command-output", *, contain=True):
    """The ``CapabilitiesConfig`` run() passes to the SDK.

    ``capabilities_config`` and ``builtin_tools`` are the SDK's
    ``CapabilitiesConfig`` and ``types.BuiltinTools``. Contained, only
    :data:`NATIVE_BUILTINS` for the profile are enabled, and subagents are
    off; any other builtin, including one a later SDK adds, stays off.
    Uncontained, the SDK's default set applies (the native baseline).
    """
    if not contain:
        return capabilities_config(disabled_tools=[])
    enabled = [getattr(builtin_tools, name) for name in NATIVE_BUILTINS[profile]]
    return capabilities_config(enabled_tools=enabled, enable_subagents=False)


def default_policies(policy, *, approve_commands=False) -> list:
    """The policy list run() applies when the caller passes none.

    ``policy`` is ``google.antigravity.hooks.policy``. Each command tool is
    denied with :func:`command_refusal` (or, with ``approve_commands``,
    approved by name); a wildcard rule allows the rest. No rule is named
    ``allow_all``, so the SDK keeps workspace containment on.
    """
    if approve_commands:
        rules = [policy.allow(tool, name="approve_commands") for tool in COMMAND_TOOLS]
    else:
        rules = [policy.deny(tool, name="confirm_commands", reason=command_refusal(tool))
                 for tool in COMMAND_TOOLS]
    return [*rules, policy.allow("*", name="allow_other_tools")]


SYSTEM = (
    "Shell results name the underlying command exit status, signal and timeout. "
    "Small complete output stays inline. Large output has a deterministic digest "
    "and a run address. Use ctx_get or ctx_search to retrieve omitted evidence "
    "instead of rerunning a command merely to print more output. File tools stay "
    "native in the command-output profile. Complete the original task normally."
)


def system_instructions(*, navigation=True, composition=True):
    text = SYSTEM
    if navigation:
        text += " Use ctx_navigate for a small direct read, large file outline, or symbol body; explicit line ranges read directly."
    if composition:
        text += " ctx_query composes locate/narrow/read, e.g. refs Foo | group file | top 3 | get --context 5."
    return text


def make_tools(root: pathlib.Path, *, timeout=600.0, profile="command-output", session=None,
               result_format="compact", navigation=True, composition=True):
    """Async tools on the public, provider-independent Straitjacket runtime."""
    from ctx.sdk import ToolSession
    if profile not in TOOL_PROFILES:
        raise ValueError("unknown tool profile")
    if result_format not in {"compact", "json"}:
        raise ValueError("unknown result format")
    session = session or ToolSession(root, timeout=timeout, producer="antigravity-sdk")
    command_timeout = min(600, timeout)

    async def run_command(command: str, working_directory: str = "", timeout_seconds: float = command_timeout, operation_key: str = "") -> str:
        """Execute a command with typed status and bounded output. Working directory
        is within the workspace; retrieve omitted evidence with ctx_get/search.
        Reusing operation_key replays its original result; use a new key after edits."""
        if result_format == "compact":
            return await session.run_model(command, working_directory=working_directory, timeout_seconds=timeout_seconds, operation_key=operation_key or None)
        return (await session.run(command, working_directory=working_directory, timeout_seconds=timeout_seconds, operation_key=operation_key or None)).to_json()

    async def ctx_get(address: str, start_line: int, end_line: int) -> str:
        """Retrieve a bounded, inclusive line range from an evidence address."""
        return await session.get(address, start_line=start_line, end_line=end_line)

    async def ctx_search(address: str, pattern: str) -> str:
        """Search stored evidence or repository files for a regex, with context."""
        return await session.search(address, pattern)

    async def ctx_navigate(path: str, symbol: str = "", start_line: int = 0, end_line: int = 0, fresh: bool = False) -> str:
        """Read a small file directly, outline a large file, or read one symbol.
        Optional inclusive lines bypass outlines; fresh re-emits prior context."""
        kwargs = {"start_line": start_line, "end_line": end_line} if start_line or end_line else {}
        return await session.navigate(path, symbol=symbol or None, fresh=fresh, **kwargs)

    async def ctx_query(pipeline: str) -> str:
        """Compose observations in one bounded query: refs Foo | group file | top 3 | get --context 5."""
        return await session.query(pipeline)

    async def ctx_investigate(plan: dict) -> str:
        """Run an observe-only ctx.plan/v1 evidence plan with aggregate budgets. No shell or edits."""
        return await session.investigate(plan)

    async def ctx_repair(failure_address: str, path: str, span: str, replacement: str,
                         targeted_command: str, regression_command: str, operation_key: str = "") -> str:
        """Apply one previously observed A:B@anchor span, rerun the failing shell
        command, then a regression command. Returns exact-byte verification proof.
        This tool writes source and executes caller-supplied commands."""
        from ctx.edit_verification import Check
        if not targeted_command.strip() or not regression_command.strip():
            raise ValueError("repair needs nonempty targeted and regression commands")
        request = {"schema": "ctx.edit-request/v1", "edits": [
            {"path": path, "span": span, "replacement": replacement}]}
        return await session.repair_model(failure_address, request=request,
            targeted=[Check("behavior", ("bash", "-lc", targeted_command), command_timeout)],
            regression=[Check("behavior", ("bash", "-lc", regression_command), command_timeout)],
            operation_key=operation_key or None)

    tools = [run_command, ctx_get, ctx_search, ctx_repair]
    if navigation:
        tools.append(ctx_navigate)
    if composition:
        tools.extend([ctx_query, ctx_investigate])
    if profile == "command-output":
        return tools

    async def view_file(path: str, start_line: int = 0, end_line: int = 0) -> str:
        """Navigate a file progressively; explicit 1-indexed ranges read directly."""
        if navigation:
            return await ctx_navigate(path, start_line=start_line, end_line=end_line)
        return await session.get(f"repo:{path}", start_line=start_line or 1, end_line=end_line or 200, fresh=True)

    async def search_dir(pattern: str, path: str = "") -> str:
        """Search repository files with a bounded hit census."""
        return await session.search(f"repo:{path}", pattern)

    async def list_dir(path: str = "") -> str:
        """Summarise a directory's file counts, languages and size."""
        return await session.retrieve("stats", ref=f"repo:{path}")

    async def find_file(name: str) -> str:
        """List files matching a path glob, including empty files."""
        import shlex
        return await session.query(f"corpus --glob {shlex.quote(name)}")

    if profile == "full":
        return [*tools, view_file, search_dir, list_dir, find_file]

    # A durable session (as run() builds it) stops each call at the task's
    # call_seconds, which can be below the run's timeout: 600 s for the CLI
    # default --timeout 900, or 60 s for a task --task-id creates.
    code_limit = session.call_timeout
    code_timeout = min(CODE_TIMEOUT, timeout, code_limit)

    async def ctx_code(script: str, timeout_seconds: float = code_timeout) -> str:
        if result_format == "compact":
            return await session.eval_model(script, timeout_seconds=timeout_seconds)
        return (await session.eval(script, timeout_seconds=timeout_seconds)).to_json()

    # The model reads the numbers this run applies: a fixed "default 120"
    # invited timeout_seconds=120 on a 60 s run, which the session refuses.
    ctx_code.__doc__ = code_doc(code_timeout, code_limit)
    return [*tools, list_dir, find_file, ctx_code]


def code_doc(default: float, limit: float) -> str:
    """The ctx_code docstring (resident tool surface) for one run's timeouts."""
    return (
        "Run one Python 3 script in a fresh interpreter; returns its exit status and output\n"
        "(large output: a digest and a run address for ctx_get). The script has `ws`:\n"
        "ws.files(glob='**/*') -> sorted repo-relative paths (globs as in find_file);\n"
        "ws.read(path, start=1, end=None) -> lines start..end as one str;\n"
        "ws.search(pattern, path='', glob=None) -> [{'path','line','text'}] per-line regex hits;\n"
        "ws.skipped lists the binary or unreadable files a search skipped.\n"
        "ws skips ignored, credential and ctx state files. The standard library (ast, re, json,\n"
        "collections, pathlib) is available; cwd is the workspace root; credential-like\n"
        "environment variables are left out, so they are not printed by accident.\n"
        f"timeout_seconds: default {default:g}, at most {limit:g}.\n"
        "Search, filter and count in the script and print only the answer.")


async def run(prompt: str, root: pathlib.Path, model: str, timeout: float,
              contain: bool, profile="command-output", usage_semantics="unknown", evidence_output=None,
              result_format="compact", navigation=True, composition=True, task_id=None, context_epoch=None,
              policies=None, approve_commands=False) -> dict:
    """Run one prompt; returns the text and the usage record.

    With ``profile="code"`` and neither ``approve_commands`` nor a caller
    policy that allows ``ctx_code``, the SDK refuses ``ctx_code`` on every
    call and the run has fewer file views than ``full``; ``main()`` refuses
    that combination (:func:`code_profile_refusal`).
    """
    if policies is not None and approve_commands:
        raise ValueError("pass policies= or approve_commands=True, not both")
    from google.antigravity import Agent, CapabilitiesConfig, LocalAgentConfig
    # The optional SDK is not installed where mypy runs; the two imports around
    # this one get the same import-not-found there. 0.1.24 ships hooks/policy.py.
    from google.antigravity.hooks import policy as sdk_policy  # type: ignore[import-not-found]
    from google.antigravity.types import BuiltinTools
    from ctx.sdk import ToolSession
    from ctx.tooltelemetry import usage_record
    from ctx.task_runtime import ExecutionLimits

    limits = ExecutionLimits(wall_seconds=timeout, call_seconds=min(600, timeout), max_steps=4096, capture_bytes=8*1024*1024)
    session = ToolSession(root, timeout=timeout, producer="antigravity-sdk", durable=True,
        task_id=task_id, limits=None if task_id else limits, context_epoch=context_epoch) if contain else None
    tools = make_tools(root, timeout=timeout, profile=profile, session=session,
        result_format=result_format, navigation=navigation, composition=composition) if contain else []
    if policies is not None:
        chosen, policy_label = list(policies), "caller"
    else:
        chosen = default_policies(sdk_policy, approve_commands=approve_commands)
        policy_label = "approve-commands" if approve_commands else "confirm-commands"
    cfg = LocalAgentConfig(
        model=model,
        api_key=os.environ["GEMINI_API_KEY"],
        workspaces=[str(root)],
        tools=tools,
        capabilities=capabilities(CapabilitiesConfig, BuiltinTools, profile, contain=contain),
        # The SDK refuses write tools with no policy and no decide hook, so
        # default_policies() applies whenever the caller passes none.
        policies=chosen,
        system_instructions=system_instructions(navigation=navigation, composition=composition) if contain else None,
        app_data_dir=str(root / ".agdata"),
    )
    text, timed_out, error = "", False, ""
    async with Agent(cfg) as agent:

        async def turn() -> str:
            # chat() returns a streaming response at once (0.1.24); the model
            # and tool calls run while text() drains it, so --timeout bounds
            # both, not only the send.
            resp = await agent.chat(prompt)
            return await resp.text()

        try:
            text = await asyncio.wait_for(turn(), timeout=timeout)
        except asyncio.TimeoutError:
            timed_out = True
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {e}"[:300]
        u = agent.conversation.total_usage
    usage = usage_record(u, input_semantics=usage_semantics)
    if evidence_output is not None and session is not None and session.handles:
        await session.export(evidence_output)
    return {
        "text": text,
        "input_tokens": usage["raw"]["prompt_token_count"],
        "output_tokens": usage["raw"]["candidates_token_count"],
        "total_tokens": usage["raw"]["total_token_count"],
        "usage": usage,
        "task_id": session.task_id if session else None,
        "model_requests": None,  # Aggregate usage does not expose request boundaries.
        **(session.metrics if session else {"custom_tool_calls": 0, "delivered_bytes": 0, "retrieval_calls": 0}),
        "all_tool_calls": None,  # Native edits/other builtins are not intercepted.
        "delivery": {"format": result_format, "navigation": navigation, "composition": composition},
        "policy": policy_label,
        "timed_out": timed_out,
        "error": error,
    }


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="ctx agy",
        description="Headless, harnessed Antigravity agent (google-antigravity SDK)",
    )
    ap.add_argument("-p", "--print", dest="prompt", required=True,
                    help="run a single prompt non-interactively and print the response")
    ap.add_argument("--model", default="gemini-3.6-flash")
    ap.add_argument("--add-dir", default=".", help="workspace root")
    ap.add_argument("--timeout", type=float, default=900.0)
    ap.add_argument("--no-contain", action="store_true",
                    help="run with the SDK's default native builtins instead of the ctx-backed "
                         "tools (the uncontained baseline, for A/B only; not with "
                         "--tool-profile code)")
    ap.add_argument("--tool-profile", choices=TOOL_PROFILES, default="command-output",
                    help="command-output (default), full, or code: full without view_file and "
                         "search_dir, plus ctx_code (opt-in; needs --approve-commands, because "
                         "ctx_code runs scripts)")
    ap.add_argument("--approve-commands", action="store_true",
                    help="let run_command, ctx_repair and ctx_code (and, with --no-contain, the "
                         "native run_command) run without confirmation. Without it those tools "
                         "are refused, because a print-mode run has nobody to confirm them")
    ap.add_argument("--result-format", choices=("compact", "json"), default="compact")
    ap.add_argument("--no-navigation", action="store_true")
    ap.add_argument("--no-composition", action="store_true")
    ap.add_argument("--task-id", help="resume a durable tool task (operation keys are required for exact replay)")
    ap.add_argument("--context-epoch", help="enable read reuse; advance this value after any model context loss")
    ap.add_argument("--usage-input-semantics", choices=("unknown", "includes_cache", "excludes_cache"), default="unknown")
    ap.add_argument("--evidence-output", type=pathlib.Path, help="export observed evidence as a portable capsule")
    ap.add_argument("--json", action="store_true", help="print the usage record too")
    ns = ap.parse_args()
    if ns.tool_profile == "code" and ns.no_contain:
        ap.error(uncontained_code_refusal())
    if ns.tool_profile == "code" and not ns.approve_commands:
        ap.error(code_profile_refusal())

    if not os.environ.get("GEMINI_API_KEY"):
        print("error: GEMINI_API_KEY not set", file=sys.stderr)
        return 2
    root = pathlib.Path(ns.add_dir).resolve()
    result = asyncio.run(run(ns.prompt, root, ns.model, ns.timeout, not ns.no_contain,
        profile=ns.tool_profile, usage_semantics=ns.usage_input_semantics, evidence_output=ns.evidence_output,
        result_format=ns.result_format, navigation=not ns.no_navigation, composition=not ns.no_composition,
        task_id=ns.task_id, context_epoch=ns.context_epoch, approve_commands=ns.approve_commands))
    print(result["text"])
    if ns.json:
        print(json.dumps({k: v for k, v in result.items() if k != "text"}))
    return 1 if (result["error"] or result["timed_out"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
