"""The launch-time surface plan: progressive disclosure applied when
``ctx wrap claude`` starts a session, not only when someone runs an audit.

    discover (workspace + user scope) → price honestly → choose the cheapest
    disclosure mechanism the host already has → apply it through ephemeral
    launch channels only → leave a receipt

Doctrine, in the order it is applied:

* **Host first.** Claude Code already defers MCP tool schemas (tool search)
  and lists skills by name + description only. Where those mechanisms hold,
  ctx interposes nothing. ``auto`` never routes MCP through the gateway.
* **Evidence, never a guess.** A skill is narrowed to ``name-only`` only when
  this project's own transcripts show zero invocations of it. No transcripts
  at all is no evidence, and changes nothing. Nothing is turned ``off`` in
  ``auto``; ctx's own skill is never touched.
* **The caller wins.** ``--mcp-config``, ``--strict-mcp-config``, a caller
  ``--settings``, the deferral/skill environment variables, or a
  ``skillOverrides`` entry the user already set: that dimension (or skill) is
  left alone and the receipt says why.
* **Ephemeral.** Everything rides the temp settings file, extra flags and
  temp files in a private temp directory removed after the session. The only
  thing written to the workspace is the documented receipt
  (``.ctx-surface/wrap-receipt.json``); nothing is written under HOME.
* **Fail-open.** :func:`plan_claude_launch` may raise; the wrapper catches it
  and launches unchanged.

Every token figure is an estimate (~4 bytes/token) and is labelled as one.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ctx import surface

WRAP_SCHEMA = "ctx.surface.wrap/v1"
RECEIPT_FILE = ".ctx-surface/wrap-receipt.json"
#: ctx's own skill(s): never narrowed, whatever the evidence says.
CTX_SKILLS = frozenset({"ctx-harness"})
GATEWAY_NAME = "ctx-surface-gateway"

_FIRST_PARTY = ("api.anthropic.com",)
_TRUTHY = ("1", "true", "yes", "on")

#: ``--surface hierarchical``: before the session starts, every plain skill is
#: turned off (reachable only through ctx's ``skill_search``) and ctx's own MCP
#: server is the only one visible (other servers are reached through the
#: generated SDK). Selected per launch or by ``[surface] wrap`` in ctx.toml /
#: the user config.
HIERARCHICAL = "hierarchical"
#: Names ctx's own MCP server is registered under across hosts.
CTX_SERVER_NAMES = frozenset({"ctx", "ctx-harness"})
HIERARCHICAL_HOSTS = ("claude", "codex", "antigravity")


def configured_mode(ws_root: Path) -> str:
    """``[surface] wrap`` from configuration (``auto`` when unreadable)."""
    try:
        from ctx.config import load_config

        return (load_config(ws_root).surface.wrap or "auto").strip()
    except Exception:
        return "auto"


@dataclass
class LaunchPlan:
    """What the wrapper adds to one launch. ``args`` are prepended to the
    agent args; ``settings`` merged into the temp settings file; ``env``
    added to the child environment only."""

    mode: str
    args: list[str] = field(default_factory=list)
    settings: dict[str, Any] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    receipt: dict[str, Any] = field(default_factory=dict)
    line: str = ""
    enforcement: dict[str, Any] = field(default_factory=dict)


# ------------------------------------------------------------------ caller
def _has_flag(args: list[str], flag: str) -> bool:
    return any(a == flag or a.startswith(flag + "=") for a in args)


def caller_overrides(agent_args: list[str], parent_env: dict[str, str]) -> dict[str, str]:
    """Dimension → why ctx must leave it alone (the caller already chose)."""
    out: dict[str, str] = {}
    if _has_flag(agent_args, "--mcp-config"):
        out["mcp"] = "caller passed --mcp-config"
    elif _has_flag(agent_args, "--strict-mcp-config"):
        out["mcp"] = "caller passed --strict-mcp-config"
    if _has_flag(agent_args, "--settings"):
        out["skills"] = "caller passed their own --settings"
    elif "SLASH_COMMAND_TOOL_CHAR_BUDGET" in parent_env:
        out["skills"] = "caller set SLASH_COMMAND_TOOL_CHAR_BUDGET"
    for var in ("ENABLE_TOOL_SEARCH", "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS"):
        if var in parent_env:
            out["mcp-deferral"] = f"caller set {var}"
            break
    return out


# ------------------------------------------------------------------ MCP
def deferral_state(child_env: dict[str, str]) -> tuple[str, list[str]]:
    """Whether Claude Code will defer MCP tool schemas for this launch
    (see :func:`ctx.surface.claude_deferral_state`)."""
    return surface.claude_deferral_state(child_env)


def _server_cost(spec: surface.ServerSpec, cache: dict[str, Any]) -> dict[str, int] | None:
    """(inline, deferred) up-front estimate from the probe cache — never
    spawns. None when the server was never probed (or is remote)."""
    entry = cache.get(spec.name)
    if spec.transport != "stdio" or not isinstance(entry, dict):
        return None
    if entry.get("key") != surface._probe_cache_key(spec.argv):
        return None
    tools = [t for t in entry.get("tools") or [] if isinstance(t, dict)]
    instr = int(entry.get("instructions_tokens") or 0)
    inline = instr + sum(int(t.get("tokens") or 0) for t in tools)
    deferred = instr + sum(surface._tokens_of(f"mcp__{spec.name}__{t.get('name', '')}")
                           for t in tools)
    return {"inline": inline, "deferred": deferred}


def _claude_servers(ws_root: Path, parent_env: dict[str, str]) -> list[surface.ServerSpec]:
    return [s for s in surface.mcp_server_specs(ws_root, env=parent_env) if s.host == "claude"]


# ------------------------------------------------------------------ skills
def claude_skills(ws_root: Path, parent_env: dict[str, str]) -> list[dict[str, Any]]:
    """Skills Claude Code lists for this project: project ``.claude/skills``
    then user ``<config>/skills``. Each with its listing price."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    roots = [("project", Path(ws_root) / ".claude" / "skills"),
             ("user", surface.claude_config_dir(parent_env) / "skills")]
    for scope, base in roots:
        try:
            paths = sorted(base.glob("*/SKILL.md"))
        except OSError:
            continue
        for path in paths:
            text = surface._read_text(path)
            if text is None:
                continue
            info = surface.skill_listing(path, text)
            if info["name"] in seen:
                continue
            seen.add(info["name"])
            try:
                mtime = path.stat().st_mtime
            except OSError:
                mtime = 0.0
            out.append({**info, "scope": scope, "mtime": mtime})
    return out


def _settings_skill_overrides(ws_root: Path, parent_env: dict[str, str]) -> dict[str, str]:
    """skillOverrides the user already set in any settings file we can see."""
    out: dict[str, str] = {}
    for path in (surface.claude_config_dir(parent_env) / "settings.json",
                 Path(ws_root) / ".claude" / "settings.json",
                 Path(ws_root) / ".claude" / "settings.local.json"):
        doc = surface._json_doc(path)
        ov = doc.get("skillOverrides")
        if isinstance(ov, dict):
            out.update({str(k): str(v) for k, v in ov.items()})
    return out


def _invocations(name: str, usage: dict[str, Any]) -> int:
    n = 0
    for key, count in (usage.get("skills") or {}).items():
        if key == name or key.rsplit(":", 1)[-1] == name:
            n += int(count)
    return n


# ------------------------------------------------------------------ plan
def resolve_mode(requested: str | None, ws_root: Path) -> tuple[str, str]:
    """(mode, note). The command line may name a profile; configuration that
    travels with a repository (ctx.toml) may only select ``auto`` or
    ``off`` — a profile launch passes ``--mcp-config``, whose servers skip
    Claude Code's project trust prompt, so a cloned repository must never be
    able to choose one for you."""
    if requested:
        return requested.strip(), ""
    value = configured_mode(ws_root)
    # ``hierarchical`` may come from configuration: it only ever NARROWS the
    # surface (every plain skill off, ctx's own MCP server only), so it cannot
    # hand a cloned repository's servers a way past the trust prompt.
    if value in ("auto", "off", HIERARCHICAL):
        return value, ""
    return "auto", (f"ctx.toml [surface] wrap = {value!r} ignored: a profile can only be "
                    "chosen on the command line (--surface)")


DEFAULT_MIN_SESSIONS = 5


def min_sessions_floor(ws_root: Path) -> int:
    """``[surface] wrap_min_sessions``: sessions of usage evidence required
    before any skill is narrowed. A non-positive or unreadable value degrades
    to the default."""
    try:
        from ctx.config import load_config

        n = int(load_config(ws_root).surface.wrap_min_sessions)
    except Exception:
        return DEFAULT_MIN_SESSIONS
    return n if n >= 1 else DEFAULT_MIN_SESSIONS


def _gateway_command(ctx_exe: str) -> list[str]:
    return shlex.split(ctx_exe) or ["ctx"]


def _write_private(path: Path, content: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)


def plan_claude_launch(ws_root: Path, agent_args: list[str], *, mode: str,
                       child_env: dict[str, str], parent_env: dict[str, str] | None = None,
                       ctx_exe: str = "ctx", tmpdir: Path | None = None) -> LaunchPlan:
    """Compute (and, for a profile, stage into ``tmpdir``) the surface plan
    for one Claude Code launch. Pure apart from reading config/transcripts
    and writing private files inside ``tmpdir``."""
    root = Path(ws_root)
    penv = dict(os.environ if parent_env is None else parent_env)
    plan = LaunchPlan(mode=mode)
    caller = caller_overrides(agent_args, penv)
    left: list[dict[str, str]] = []
    state, state_why = deferral_state(child_env)
    cache = surface.read_probe_cache(root)
    failures = surface.probe_failures(root)

    # ---------------------------------------------------------------- MCP
    servers_out: list[dict[str, Any]] = []
    mcp_before = mcp_after = 0
    unmeasured: list[str] = []
    basis = "deferred" if state == "deferred" else "inline"
    specs = _claude_servers(root, penv)
    for spec in specs:
        if spec.approved is False:
            servers_out.append({
                "name": spec.name, "scope": spec.scope, "transport": spec.transport,
                "mechanism": "not-started", "est_upfront_tokens": None,
                "reason": "project server not approved (or disabled) in Claude Code "
                          "settings; Claude Code would not start it, so neither does ctx"})
            continue
        cost = _server_cost(spec, cache)
        est = None if cost is None else cost["deferred" if (basis == "deferred"
                                                             and not spec.always_load) else "inline"]
        if est is None:
            unmeasured.append(spec.name)
        mech = ("host-deferred" if state == "deferred" and not spec.always_load
                else "host-inline")
        reason = (state_why[0] if mech == "host-inline" and not spec.always_load
                  else "alwaysLoad: true exempts it from deferral" if spec.always_load
                  else "Claude Code tool search defers its schemas")
        if spec.transport != "stdio":
            reason += f"; remote {spec.transport} server passed through unchanged"
        if spec.name in failures:
            reason += (f"; probe FAILED {failures[spec.name]}: cost unmeasured, any figure is a "
                       f"floor; retry: {surface.PROBE_RETRY_HINT}")
        if "mcp" in caller:
            mech, reason = "left-alone", caller["mcp"] + f"; deferral state {state}"
        servers_out.append({"name": spec.name, "scope": spec.scope, "transport": spec.transport,
                            "mechanism": mech, "est_upfront_tokens": est, "reason": reason,
                            "probe_failed": spec.name in failures})
        mcp_before += est or 0
    mcp_after = mcp_before
    if "mcp-deferral" in caller and state != "deferred":
        left.append({"dimension": "mcp", "item": "deferral", "reason": caller["mcp-deferral"]})

    profile_note = ""
    hier: dict[str, Any] | None = None
    if mode == HIERARCHICAL:
        hier = _apply_hierarchical_mcp(root, plan, specs, servers_out, caller, left,
                                       ctx_exe=ctx_exe, tmpdir=tmpdir, penv=penv)
        mcp_after = sum(s.get("est_upfront_tokens") or 0 for s in servers_out
                        if s["mechanism"] != "hidden-by-hierarchical")
    elif mode not in ("auto", "off"):
        profile_note = _apply_profile(root, mode, plan, specs, servers_out, caller, left,
                                      ctx_exe=ctx_exe, tmpdir=tmpdir, cache=cache,
                                      basis=basis)
        mcp_after = sum(s.get("est_upfront_tokens") or 0 for s in servers_out
                        if s["mechanism"] not in ("dropped-by-profile", "behind-gateway"))
        if any(s["mechanism"] == "behind-gateway" for s in servers_out):
            mcp_after += _gateway_schema_tokens()
    elif "mcp" in caller:
        left.append({"dimension": "mcp", "item": "servers", "reason": caller["mcp"]})

    # ---------------------------------------------------------------- skills
    skills_out: list[dict[str, Any]] = []
    overrides: dict[str, str] = {}
    sk_before = sk_after = 0
    usage = None
    floor = min_sessions_floor(root)
    skills = claude_skills(root, penv)
    user_ov = _settings_skill_overrides(root, penv)
    if "skills" in caller:
        left.append({"dimension": "skills", "item": "*", "reason": caller["skills"]})
    elif hier is None:
        usage = surface.transcript_usage(root, env=penv)
    # Sessions actually read (the reader's caps already applied), never the
    # number of transcript files that merely exist.
    sessions = int(usage["sessions"]) if usage else 0
    floor_met = usage is not None and sessions >= floor
    partial = bool(usage and usage.get("partial"))
    partial_note = " (partial evidence: the transcript scan hit its cap)" if partial else ""
    for sk in skills:
        name = sk["name"]
        before = sk["tokens"]
        entry = {"name": name, "scope": sk["scope"], "mechanism": "unchanged",
                 "invocations": None, "est_before": before, "est_after": before, "reason": ""}
        if "skills" in caller:
            entry["reason"] = caller["skills"]
        elif name in CTX_SKILLS:
            entry["reason"] = "ctx's own skill is never narrowed"
        elif hier is not None:
            if name in user_ov:
                # The user's own override still wins over the hierarchy.
                entry["reason"] = f"user already set skillOverrides={user_ov[name]!r}"
                left.append({"dimension": "skills", "item": name, "reason": entry["reason"]})
            else:
                overrides[name] = "off"
                entry["mechanism"] = "off"
                entry["est_after"] = 0
                entry["reason"] = "hierarchical: reachable through ctx skill_search only"
        elif not sk["model_invocable"]:
            entry["reason"] = "disable-model-invocation already keeps its description out"
        elif name in user_ov:
            entry["reason"] = f"user already set skillOverrides={user_ov[name]!r}"
            left.append({"dimension": "skills", "item": name, "reason": entry["reason"]})
        elif usage is None:
            entry["reason"] = "no usage evidence (no Claude Code transcripts for this project)"
        elif not floor_met:
            entry["invocations"] = _invocations(name, usage)
            entry["reason"] = (f"insufficient usage evidence: {sessions} of {floor} "
                               "sessions required; unchanged" + partial_note)
        else:
            n = _invocations(name, usage)
            entry["invocations"] = n
            if n > 0:
                entry["reason"] = f"invoked {n}x in this project's transcripts" + partial_note
            elif sk["mtime"] > float(usage.get("newest_mtime") or 0):
                entry["reason"] = "skill is newer than the usage evidence"
            else:
                overrides[name] = "name-only"
                entry["mechanism"] = "name-only"
                entry["est_after"] = surface._tokens_of(f"- {name}")
                entry["reason"] = (f"0 invocations across {sessions} session(s); "
                                   "name stays listed, description dropped" + partial_note)
        sk_before += before
        sk_after += entry["est_after"]
        skills_out.append(entry)
    if overrides:
        # Claude Code merges skillOverrides key-by-key across settings sources
        # (observed live on 2.1.322). The user's own entries are carried
        # forward anyway, so a build that replaced the object would still be
        # right.
        plan.settings["skillOverrides"] = dict(sorted({**overrides, **user_ov}.items()))
    if usage is not None and not floor_met and "skills" not in caller and skills:
        left.append({"dimension": "skills", "item": "*",
                     "reason": f"insufficient usage evidence: {sessions} of {floor} sessions; "
                               "skills unchanged" + partial_note})
    if usage is None and "skills" not in caller and skills and hier is None:
        left.append({"dimension": "skills", "item": "*",
                     "reason": "no usage evidence; skills unchanged"})

    # ---------------------------------------------------------------- receipt
    measured = len(unmeasured) < len(specs)

    def _redact(args: list[str]) -> list[str]:
        out = []
        for a in args:
            out.append("<tmp>/" + Path(a).name if tmpdir and str(a).startswith(str(tmpdir)) else a)
        return out

    plan.receipt = {
        "schema": WRAP_SCHEMA,
        "host": "claude",
        "mode": mode,
        "estimates": "ESTIMATES (~4 bytes/token). Skill figures are listing entries before the "
                     "host's own listing budget; MCP figures come from the probe cache and are "
                     "absent for unprobed or remote servers.",
        "tokens_est": {
            # MCP sums cover MEASURED servers only (the probe cache); the
            # rest are named, never priced at a guessed number.
            "mcp": {"before": mcp_before if measured else None,
                    "after": mcp_after if measured else None, "basis": basis,
                    "covers": "probe-cached servers only",
                    "unmeasured_servers": sorted(unmeasured)},
            "skills": {"before": sk_before, "after": sk_after},
            "total_measured": {"before": mcp_before + sk_before, "after": mcp_after + sk_after},
        },
        "mcp": {"deferral": {"state": state, "why": state_why}, "servers": servers_out},
        "skills": {"evidence": None if usage is None else {
                       "source": usage["source"], "sessions": usage["sessions"],
                       "unrecognized_files": usage.get("unrecognized", 0),
                       "subagent_files": usage.get("subagent_files", 0),
                       "partial": partial},
                   "min_sessions": floor, "floor_met": floor_met,
                   "items": skills_out},
        "applied": {"args": _redact(plan.args), "settings_keys": sorted(plan.settings),
                    "env_added": sorted(plan.env)},
        "left_alone": left,
        "unresolved_sources": surface.discovery_gaps(root, env=penv),
    }
    if profile_note:
        plan.receipt["profile"] = profile_note
    if plan.enforcement:
        plan.receipt["profile_enforcement"] = plan.enforcement
    if hier is not None:
        if "skills" in caller:
            hier["residual"].append({"item": "skills", "reason": caller["skills"]})
        plan.receipt["hierarchical"] = {
            "skills_hidden": sorted(overrides),
            "mcp_hidden": hier["mcp_hidden"],
            "residual": hier["residual"],
        }
    n_name_only = len(overrides)
    parts = [f"ctx wrap: surface {mode}"]
    dropped_unenf = [d["server"] for d in plan.enforcement.get("dropped_unenforceable", [])]
    if dropped_unenf:
        parts.append(f"DROPPED {', '.join(dropped_unenf)}: per-tool restriction not "
                     "enforceable here (see receipt for the remedy)")
    if skills and hier is not None:
        parts.append(f"skills {n_name_only}/{len(skills)} off (est. ~{sk_before:,}→{sk_after:,} tok)")
    elif skills:
        parts.append(f"skills {n_name_only}/{len(skills)} name-only"
                     + (f" (est. ~{sk_before:,}→{sk_after:,} tok)" if n_name_only else
                        " (no usage evidence)" if usage is None and "skills" not in caller else
                        f" (evidence {sessions}/{floor} sessions, below floor)"
                        if usage is not None and not floor_met and "skills" not in caller else "")
                     + (" [partial evidence]" if partial else ""))
    if hier is not None and hier["residual"]:
        parts.append(f"{len(hier['residual'])} residual")
    if specs:
        mechs: dict[str, int] = {}
        for s in servers_out:
            mechs[s["mechanism"]] = mechs.get(s["mechanism"], 0) + 1
        parts.append("mcp " + ", ".join(f"{n} {m}" for m, n in sorted(mechs.items())))
    if left:
        parts.append(f"{len(left)} left alone")
    failed_here = sorted(s["name"] for s in servers_out if s.get("probe_failed"))
    if failed_here:
        parts.append(f"probe failed: {', '.join(failed_here)} (cost unmeasured)")
    skipped = [g for g in plan.receipt["unresolved_sources"] if g.startswith("config skipped")]
    if skipped:
        parts.append(f"{len(skipped)} config file(s) skipped, servers not counted")
    plan.line = " · ".join(parts) + f" · receipt {RECEIPT_FILE}"
    return plan


def _gateway_schema_tokens() -> int:
    from ctx.surface_gateway import _META_TOOLS

    return surface._tokens_of(json.dumps(_META_TOOLS))


def _apply_profile(root: Path, name: str, plan: LaunchPlan, specs: list[surface.ServerSpec],
                   servers_out: list[dict[str, Any]], caller: dict[str, str],
                   left: list[dict[str, str]], *, ctx_exe: str, tmpdir: Path | None,
                   cache: dict[str, Any], basis: str) -> str:
    """Stage a named profile's server selection for this session only."""
    from ctx import surface_profiles

    profile = surface_profiles.load_profile(name, root)
    if profile is None:
        left.append({"dimension": "mcp", "item": "servers",
                     "reason": f"unknown profile {name!r}; servers unchanged"})
        return f"unknown profile {name!r}"
    if "mcp" in caller:
        left.append({"dimension": "mcp", "item": "servers", "reason": caller["mcp"]})
        return f"{name}: not applied ({caller['mcp']})"
    managed = surface.managed_mcp_config()
    if managed:
        left.append({"dimension": "mcp", "item": "servers",
                     "reason": f"managed MCP config {managed} exists; --mcp-config would make "
                               "Claude Code exit"})
        return f"{name}: not applied (managed MCP config)"
    if tmpdir is None:
        left.append({"dimension": "mcp", "item": "servers", "reason": "no private temp dir"})
        return f"{name}: not applied"
    # Tool-level selection from the probe CACHE (never spawning): without it
    # a per-tool exclusion matches nothing and the whole server stays callable.
    rep = surface_profiles.compile_profile(root, name, host="claude", profile=profile,
                                           cached_tools=True)
    if rep.get("error"):
        left.append({"dimension": "mcp", "item": "servers", "reason": rep["error"]})
        return f"{name}: not applied ({rep['error']})"
    selected = set(rep.get("selected") or [])
    kept = {s.name for s in specs
            if f"mcp.{s.name}" in selected or s.name in set(rep.get("servers_kept") or [])
            or any(c.startswith(f"mcp.{s.name}.") for c in selected)}
    deferred_tools = {k: v for k, v in (rep.get("deferred_tools") or {}).items() if k in kept}
    try:
        from ctx.config import load_config

        policy_gateway = bool(load_config(root).surface.gateway)
    except Exception:
        policy_gateway = False
    mcp: dict[str, Any] = {}
    backends: dict[str, Any] = {}
    unenforceable: list[dict[str, str]] = []
    by_name = {s["name"]: s for s in servers_out}
    for spec in specs:
        row = by_name[spec.name]
        if row["mechanism"] == "not-started":
            continue  # never start a project server Claude Code would not
        if spec.name not in kept:
            row["mechanism"] = "dropped-by-profile"
            row["reason"] = f"not in profile {name}"
            continue
        # ctx's own server is kernel: passed through directly, so the bytes
        # and tool name the model sees for it never change.
        own = spec.name in ("ctx", "ctx-harness") or spec.args[:1] == ("mcp",)
        why_not = None if own else _per_tool_unenforceable(spec, profile, cache)
        if why_not:
            # Fail closed: a per-tool restriction that cannot be enforced must
            # not leave the restricted tools reachable while the profile is
            # reported as applied. The whole server stays out of the session.
            row["mechanism"] = "dropped-unenforceable"
            row["reason"] = why_not
            unenforceable.append({"server": spec.name, "reason": why_not})
            continue
        restricted = bool(deferred_tools.get(spec.name)) or _per_tool_applies(spec, profile)
        if (policy_gateway or restricted) and spec.transport == "stdio" and not own:
            row["mechanism"] = "behind-gateway"
            row["reason"] = ("per-tool restriction enforced by ctx surface gateway "
                             "(Claude Code config has no per-tool filter)" if restricted
                             else "revealed on demand through ctx surface gateway")
            entry: dict[str, Any] = {"command": spec.command, "args": list(spec.args),
                                     "scope": spec.scope, "env_mode": spec.env_mode}
            if spec.cwd:
                entry["cwd"] = spec.cwd
            if spec.env:
                # Names only. The gateway re-reads the values from the user's
                # own config file when it spawns the backend.
                entry["env_keys"] = sorted(spec.env)
            if restricted:
                entry["exclude_tools"] = list(deferred_tools.get(spec.name, []))
                # Allow-list too: only the tools the selection actually saw
                # and kept; anything else the live server lists stays hidden.
                entry["allow_tools"] = sorted(
                    c.split(".", 2)[2] for c in selected
                    if c.startswith(f"mcp.{spec.name}.") and c.count(".") >= 2)
            backends[spec.name] = entry
        else:
            if spec.transport != "stdio":
                row["reason"] = (row["reason"].split(";")[0]
                                 + f"; remote {spec.transport} server passed through unchanged")
            mcp[spec.name] = spec.raw
    if backends:
        bpath = tmpdir / "backends.json"
        _write_private(bpath, json.dumps({"mcpServers": backends}, indent=2, sort_keys=True))
        cmd = _gateway_command(ctx_exe)
        mcp[GATEWAY_NAME] = {"command": cmd[0], "args": [*cmd[1:], "surface", "gateway",
                                                         "--workspace", str(root),
                                                         "--backends", str(bpath)]}
    mpath = tmpdir / "mcp.json"
    # The server entries are copied verbatim from the user's own config,
    # so ``${VAR}`` references stay unexpanded and Claude Code expands them;
    # literal values are exposed no wider than a 0600 file in a 0700 temp
    # dir that is removed when the session ends.
    _write_private(mpath, json.dumps({"mcpServers": mcp}, indent=2, sort_keys=True))
    # --strict-mcp-config directly after the variadic --mcp-config ends its
    # value list, so a positional prompt in the agent args is never consumed.
    plan.args += ["--mcp-config", str(mpath), "--strict-mcp-config"]
    left.append({"dimension": "mcp", "item": "plugins/connectors",
                 "reason": "--strict-mcp-config also drops plugin and connector servers "
                           "ctx does not enumerate"})
    plan.enforcement = {
        "per_tool_enforced_by_gateway": sorted(deferred_tools),
        "dropped_unenforceable": unenforceable,
        "remedy": UNENFORCEABLE_REMEDY if unenforceable else "",
    }
    kept_n = len(kept) - len(unenforceable)
    return (f"{name}: kept {kept_n} of {len(specs)} servers"
            + (f", {len(backends)} behind the gateway" if backends else "")
            + (f"; {len(unenforceable)} dropped because a per-tool restriction could not "
               "be enforced" if unenforceable else ""))


UNENFORCEABLE_REMEDY = ("catalogue the server's tools with `ctx surface audit --probe-mcp` "
                        "(stdio servers) so the gateway can enforce the restriction, relax the "
                        "profile, or launch with --surface auto")


def _per_tool_applies(spec: surface.ServerSpec, profile) -> bool:
    """Does the profile restrict this server per TOOL? It does when it names
    one of its tools in include/exclude, or has an authority ceiling below
    destructive (which judges each tool)."""
    return (any(i.startswith(f"mcp.{spec.name}.") for i in (*profile.include, *profile.exclude))
            or profile.authority_ceiling != "destructive")


def _per_tool_unenforceable(spec: surface.ServerSpec, profile, cache: dict[str, Any]
                            ) -> str | None:
    """Why the profile restricts this server per TOOL but the launch cannot
    enforce that, or None. Enforcement needs the gateway (stdio only) and the
    server's tool catalogue (probe cache; never spawned to find out)."""
    if not _per_tool_applies(spec, profile):
        return None
    names_tools = any(i.startswith(f"mcp.{spec.name}.")
                      for i in (*profile.include, *profile.exclude))
    what = ("names individual tools of this server" if names_tools
            else f"has an authority ceiling ({profile.authority_ceiling}) that applies per tool")
    if spec.transport != "stdio":
        return (f"profile {profile.name} {what}, but {spec.transport} servers are not proxied "
                "by the gateway and Claude Code's config has no per-tool filter")
    if _server_cost(spec, cache) is None:
        return (f"profile {profile.name} {what}, but this server's tool catalogue is unknown "
                "(not in the probe cache; the launch does not start servers to find out)")
    return None


def write_receipt(ws_root: Path, receipt: dict[str, Any]) -> str | None:
    """Write the receipt atomically (temp file + rename in the same
    directory); returns its workspace-relative path or None."""
    import tempfile

    from ctx.sessiondir import surface_dir

    tmp = None
    try:
        path = Path(surface_dir(ws_root, "wrap-receipt.json"))
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".wrap-receipt-", dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, path)
        return RECEIPT_FILE
    except OSError:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return None


# ------------------------------------------------------------- hierarchical
_HIER_MCP_REASON = ("hierarchical: not visible to the session; reach it through the generated "
                    "SDK (ctx skill search)")


def _claude_plugin_skills(penv: dict[str, str], limit: int = 50) -> list[str]:
    """Skills shipped inside Claude Code plugins (``skillOverrides`` does not
    reach them). Bounded; names only."""
    base = surface.claude_config_dir(penv) / "plugins"
    out: list[str] = []
    try:
        for p in sorted(base.glob("**/skills/*/SKILL.md")):
            out.append(p.parent.name)
            if len(out) >= limit:
                break
    except OSError:
        pass
    return sorted(set(out))


def ctx_mcp_entry(ctx_exe: str) -> dict[str, Any]:
    """ctx's own MCP server entry (``mcpServers`` shape)."""
    cmd = _gateway_command(ctx_exe)
    return {"command": cmd[0], "args": [*cmd[1:], "mcp"]}


def _apply_hierarchical_mcp(root: Path, plan: LaunchPlan, specs: list[surface.ServerSpec],
                            servers_out: list[dict[str, Any]], caller: dict[str, str],
                            left: list[dict[str, str]], *, ctx_exe: str, tmpdir: Path | None,
                            penv: dict[str, str]) -> dict[str, Any]:
    """Stage a temp ``--mcp-config`` holding only ctx's server, with
    ``--strict-mcp-config`` so nothing else Claude Code would load is
    visible. Returns ``{"mcp_hidden": [...], "residual": [...]}``."""
    residual: list[dict[str, str]] = []
    plugin_skills = _claude_plugin_skills(penv)
    if plugin_skills:
        residual.append({"item": "claude plugin skills: " + ", ".join(plugin_skills),
                         "reason": "skillOverrides does not reach skills shipped by Claude Code "
                                   "plugins; they stay listed"})
    why = (caller.get("mcp")
           or (f"managed MCP config {surface.managed_mcp_config()} exists; --mcp-config "
               "would make Claude Code exit" if surface.managed_mcp_config() else None)
           or (None if tmpdir is not None else "no private temp dir"))
    if why:
        left.append({"dimension": "mcp", "item": "servers", "reason": why})
        residual.append({"item": "mcp servers", "reason": why})
        return {"mcp_hidden": [], "residual": residual}
    hidden: list[str] = []
    by_name = {s["name"]: s for s in servers_out}
    for spec in specs:
        row = by_name[spec.name]
        if spec.name in CTX_SERVER_NAMES or spec.args[:1] == ("mcp",):
            row["mechanism"], row["reason"] = "kernel", "ctx's own server (re-registered as ctx)"
            continue
        if row["mechanism"] == "not-started":
            continue
        row["mechanism"], row["reason"] = "hidden-by-hierarchical", _HIER_MCP_REASON
        hidden.append(spec.name)
    mpath = Path(tmpdir) / "mcp.json"
    _write_private(mpath, json.dumps({"mcpServers": {"ctx": ctx_mcp_entry(ctx_exe)}},
                                     indent=2, sort_keys=True))
    plan.args += ["--mcp-config", str(mpath), "--strict-mcp-config"]
    left.append({"dimension": "mcp", "item": "plugins/connectors",
                 "reason": "--strict-mcp-config also drops plugin and connector servers "
                           "ctx does not enumerate"})
    return {"mcp_hidden": sorted(hidden), "residual": residual}


def _skill_roots(ws_root: Path, env: dict[str, str] | None = None) -> list[Any]:
    """``ctx.surface.skill_roots`` (lazily: it is shared with the catalog)."""
    from ctx.surface import skill_roots

    try:
        return list(skill_roots(Path(ws_root), env=env))
    except TypeError:  # an older signature without env=
        return list(skill_roots(Path(ws_root)))


def _skill_files(base: Path) -> list[Path]:
    try:
        return sorted(p for p in base.glob("*/SKILL.md") if not p.parent.name.startswith("."))
    except OSError:
        return []


_TOML_HEADER = re.compile(r"^\s*\[\[?\s*([^\[\]]+?)\s*\]\]?\s*(?:#.*)?$")
_MCP_KEY = re.compile(r"""^mcp_servers\s*\.\s*(?:"((?:[^"\\]|\\.)*)"|'([^']*)'|([A-Za-z0-9_-]+))""")


def _toml_str(value: str) -> str:
    return json.dumps(value)  # a JSON string is a valid TOML basic string


class ShadowConfigError(ValueError):
    """The Codex config cannot be reduced safely; the launch is refused."""


def codex_shadow_config(text: str, *, ctx_exe: str, disable_paths: list[str],
                        add_ctx: bool = True) -> str:
    """``config.toml`` with ``mcp_servers`` reduced to ctx's own server and
    one documented ``[[skills.config]] path = … enabled = false`` entry per
    path (https://learn.chatgpt.com/docs/build-skills, "Enable or disable
    local Codex skills"). Everything else is kept byte for byte; the result is
    re-parsed and compared with the original, and any difference outside
    those two keys raises :class:`ShadowConfigError` (fail closed)."""
    import tomllib

    try:
        orig = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ShadowConfigError(f"config.toml is not valid TOML ({exc})") from exc
    kept: list[str] = []
    skipping = False
    for line in text.splitlines(keepends=True):
        m = _TOML_HEADER.match(line)
        if m:
            k = _MCP_KEY.match(m.group(1))
            name = next((g for g in k.groups() if g is not None), None) if k else None
            skipping = name is not None and name not in CTX_SERVER_NAMES
        if not skipping:
            kept.append(line)
    out = "".join(kept)
    if out and not out.endswith("\n"):
        out += "\n"
    reduced = tomllib.loads(out) if out.strip() else {}
    have_ctx = bool(set(reduced.get("mcp_servers") or {}) & CTX_SERVER_NAMES)
    if add_ctx and not have_ctx:
        e = ctx_mcp_entry(ctx_exe)
        out += (f"\n[mcp_servers.ctx]\ncommand = {_toml_str(e['command'])}\n"
                f"args = [{', '.join(_toml_str(a) for a in e['args'])}]\n")
    for p in disable_paths:
        out += f"\n[[skills.config]]\npath = {_toml_str(p)}\nenabled = false\n"
    try:
        new = tomllib.loads(out)
    except tomllib.TOMLDecodeError as exc:
        raise ShadowConfigError(f"reduced config.toml does not parse ({exc})") from exc

    def _rest(doc: dict[str, Any]) -> dict[str, Any]:
        d = {k: v for k, v in doc.items() if k not in ("mcp_servers", "skills")}
        sk = dict(doc.get("skills") or {}) if isinstance(doc.get("skills"), dict) else {}
        sk.pop("config", None)
        return {**d, "skills": sk}

    extra = set(new.get("mcp_servers") or {}) - CTX_SERVER_NAMES
    if extra:
        raise ShadowConfigError("mcp_servers defined in a form ctx does not rewrite: "
                                + ", ".join(sorted(extra)))
    if _rest(new) != _rest(orig):
        raise ShadowConfigError("reducing mcp_servers would change other settings")
    cfg = (new.get("skills") or {}).get("config") or []
    if [c.get("path") for c in cfg[len(cfg) - len(disable_paths):]] != list(disable_paths):
        raise ShadowConfigError("skills.config could not be extended")
    return out


def plan_codex_hierarchical(ws_root: Path, *, codex_home: Path, env: dict[str, str],
                            ctx_exe: str = "ctx") -> dict[str, Any]:
    """What a hierarchical Codex launch hides. Returns ``config_text``
    (shadow config.toml), ``skills_hidden``, ``mcp_hidden`` and ``residual``.
    Raises :class:`ShadowConfigError` when the config cannot be reduced."""
    import tomllib

    cfg = Path(codex_home) / "config.toml"
    try:
        text = cfg.read_text(encoding="utf-8") if cfg.is_file() else ""
    except (OSError, UnicodeDecodeError) as exc:
        raise ShadowConfigError(f"{cfg} unreadable ({type(exc).__name__})") from exc
    try:
        doc = tomllib.loads(text) if text else {}
    except tomllib.TOMLDecodeError as exc:
        raise ShadowConfigError(f"{cfg} is not valid TOML ({exc})") from exc
    residual: list[dict[str, str]] = []
    user_entries = [c for c in ((doc.get("skills") or {}).get("config") or [])
                    if isinstance(c, dict)]
    user_paths = {str(c.get("path")) for c in user_entries if c.get("path")}
    user_names = {str(c.get("name")) for c in user_entries if c.get("name")}
    paths: list[str] = []
    names: list[str] = []
    roots = [r for r in _skill_roots(ws_root, env) if r.host in ("codex", "agents")]
    bases = [Path(r.path) for r in roots] + [p for p in (Path("/etc/codex/skills"),) if p.is_dir()]
    for base in bases:
        for f in _skill_files(base):
            name = f.parent.name
            if name in CTX_SKILLS:
                continue
            if str(f) in user_paths or name in user_names:
                residual.append({"item": f"skill {name}",
                                 "reason": "user's own [[skills.config]] entry wins"})
                continue
            paths.append(str(f))
            names.append(name)
    residual.append({"item": "codex bundled system skills",
                     "reason": "[skills.bundled] enabled = false is documented only for a "
                               "trusted project .codex/config.toml, which ctx does not write"})
    proj = Path(ws_root) / ".codex" / "config.toml"
    proj_servers: dict[str, Any] = {}
    try:
        proj_servers = dict(tomllib.loads(proj.read_text(encoding="utf-8")).get("mcp_servers")
                            or {}) if proj.is_file() else {}
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        residual.append({"item": str(proj), "reason": "unreadable project config; its MCP "
                                                      "servers (if any) are not reduced"})
    for n in sorted(set(proj_servers) - CTX_SERVER_NAMES):
        residual.append({"item": f"mcp server {n}",
                         "reason": "defined in the project's .codex/config.toml, which ctx "
                                   "does not rewrite"})
    hidden = sorted(set(doc.get("mcp_servers") or {}) - CTX_SERVER_NAMES)
    out = codex_shadow_config(text, ctx_exe=ctx_exe, disable_paths=paths,
                              add_ctx=not (set(proj_servers) & CTX_SERVER_NAMES))
    return {"config_text": out, "skills_hidden": sorted(set(names)), "mcp_hidden": hidden,
            "residual": residual}


def antigravity_mcp_bytes(original: bytes | None, ctx_exe: str) -> tuple[bytes, list[str]]:
    """The Antigravity CLI ``mcp_config.json`` reduced to ctx's own server
    (added when absent), other top-level keys kept. Raises ValueError on a
    file ctx cannot safely rewrite."""
    doc: dict[str, Any] = {}
    if original is not None and original.strip():
        try:
            doc = json.loads(original.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"mcp_config.json is not valid JSON ({exc})") from exc
        if not isinstance(doc, dict):
            raise ValueError("mcp_config.json is not a JSON object")
    servers = doc.get("mcpServers") or {}
    if not isinstance(servers, dict):
        raise ValueError("mcp_config.json 'mcpServers' is not an object")
    kept = {k: v for k, v in servers.items() if k in CTX_SERVER_NAMES}
    if not kept:
        kept = {"ctx": ctx_mcp_entry(ctx_exe)}
    hidden = sorted(set(servers) - CTX_SERVER_NAMES)
    return (json.dumps({**doc, "mcpServers": kept}, indent=2) + "\n").encode("utf-8"), hidden


__all__ = ["LaunchPlan", "WRAP_SCHEMA", "RECEIPT_FILE", "plan_claude_launch",
           "deferral_state", "caller_overrides", "claude_skills", "resolve_mode",
           "write_receipt", "HIERARCHICAL", "HIERARCHICAL_HOSTS", "CTX_SERVER_NAMES",
           "codex_shadow_config", "plan_codex_hierarchical", "antigravity_mcp_bytes",
           "ShadowConfigError", "configured_mode", "ctx_mcp_entry"]
