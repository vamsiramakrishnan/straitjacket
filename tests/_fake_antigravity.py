"""A stand-in for the google-antigravity SDK, for ctx-agy tests.

No vendor code is imported and no model is called. The pieces ctx-agy
touches are reproduced from google-antigravity 0.1.24:

* ``Agent.__aenter__`` refuses a config whose builtins include a write tool
  (or that has MCP servers) when it has no policy and no decide hook
  (``agent.py`` lines 194-216). Every ctx-agy profile leaves CREATE_FILE and
  EDIT_FILE on, so an empty policy list is refused exactly as the real SDK
  refused every ``ctx-agy`` launch before this check was honoured.
* ``hooks.policy``: ``allow``/``deny``/``allow_all``; :func:`decide` applies
  the SDK's precedence (specific before wildcard, deny before allow, then
  list order) and :func:`containment_disabled` its one rule for switching
  off workspace containment (an unconditional APPROVE on ``*`` named
  exactly ``allow_all``).
"""

from __future__ import annotations

import dataclasses
import enum
import sys
import types
from typing import Any

SAFETY_REFUSAL = ("Write tools or MCP servers are enabled without a safety policy. "
                  "Add policies=[policy.allow_all()] to approve all tool calls.")


class BuiltinTools(str, enum.Enum):
    LIST_DIR = "list_directory"
    SEARCH_DIR = "search_directory"
    FIND_FILE = "find_file"
    VIEW_FILE = "view_file"
    CREATE_FILE = "create_file"
    EDIT_FILE = "edit_file"
    RUN_COMMAND = "run_command"
    ASK_QUESTION = "ask_question"
    INVOKE_SUBAGENT = "invoke_subagent"
    RUN_WORKFLOW = "run_workflow"
    GENERATE_IMAGE = "generate_image"
    SEARCH_WEB = "search_web"
    READ_URL_CONTENT = "read_url_content"
    SCHEDULE = "schedule"
    FINISH = "finish"


_DEPRECATED = {BuiltinTools.LIST_DIR, BuiltinTools.SEARCH_DIR, BuiltinTools.FIND_FILE}
_READ_ONLY = {BuiltinTools.VIEW_FILE, BuiltinTools.READ_URL_CONTENT, BuiltinTools.SCHEDULE,
              BuiltinTools.FINISH}


class Decision(enum.Enum):
    APPROVE = "APPROVE"
    DENY = "DENY"


@dataclasses.dataclass(frozen=True)
class Policy:
    tool: str
    decision: Decision
    when: Any = None
    name: str = ""
    reason: str = ""


def allow(tool, mcp_tools=None, *, when=None, name=""):
    assert isinstance(tool, str) and mcp_tools is None
    return Policy(tool, Decision.APPROVE, when, name)


def deny(tool, mcp_tools=None, *, when=None, name="", reason=""):
    assert isinstance(tool, str) and mcp_tools is None
    return Policy(tool, Decision.DENY, when, name, reason)


def allow_all():
    return allow("*", name="allow_all")


def decide(policies, tool: str) -> tuple[bool, str]:
    """(allowed, message) for a call to ``tool``, by the SDK's precedence."""
    order = {Decision.DENY: 0, Decision.APPROVE: 2}
    ranked = sorted(policies, key=lambda p: (2 if p.tool == "*" else 0, order[p.decision]))
    for p in ranked:
        if p.tool in ("*", tool) and p.when is None:
            if p.decision is Decision.DENY:
                return False, p.reason or f"Denied by policy '{p.name or p.tool}'."
            return True, ""
    return True, ""


def containment_disabled(policies) -> bool:
    return any(p.name == "allow_all" and p.tool == "*" and p.decision is Decision.APPROVE
               and p.when is None for p in policies)


class _Resp:
    async def text(self):
        return "done"


def install(monkeypatch, captured: dict) -> None:
    """Put the fake SDK in ``sys.modules``; each config lands in ``captured``."""

    class CapabilitiesConfig:
        def __init__(self, disabled_tools=None, **kw):
            self.disabled_tools = list(disabled_tools or [])

    class LocalAgentConfig:
        def __init__(self, **kw):
            captured.clear()
            captured.update(kw)
            self.kw = kw

    class Agent:
        def __init__(self, cfg):
            self.cfg = cfg
            self.conversation = types.SimpleNamespace(total_usage=types.SimpleNamespace(
                prompt_token_count=10, candidates_token_count=5, total_token_count=15))

        async def __aenter__(self):
            kw = self.cfg.kw
            disabled = {BuiltinTools(str(getattr(t, "value", t))) for t in kw["capabilities"].disabled_tools}
            active = (set(BuiltinTools) - _DEPRECATED - {BuiltinTools.ASK_QUESTION}) - disabled
            has_write_tools = bool(active - _READ_ONLY - _DEPRECATED)
            has_mcp_servers = bool(kw.get("mcp_servers"))
            has_decide_hook = any(getattr(h, "decide", False) for h in kw.get("hooks") or ())
            if (has_write_tools or has_mcp_servers) and not list(kw.get("policies") or []) \
                    and not has_decide_hook:
                raise ValueError(SAFETY_REFUSAL)
            return self

        async def __aexit__(self, *exc):
            return None

        async def chat(self, prompt):
            return _Resp()

    google = types.ModuleType("google")
    antigravity = types.ModuleType("google.antigravity")
    antigravity.Agent = Agent
    antigravity.CapabilitiesConfig = CapabilitiesConfig
    antigravity.LocalAgentConfig = LocalAgentConfig
    sdk_types = types.ModuleType("google.antigravity.types")
    sdk_types.BuiltinTools = BuiltinTools
    hooks = types.ModuleType("google.antigravity.hooks")
    policy = types.ModuleType("google.antigravity.hooks.policy")
    for fn in (allow, deny, allow_all):
        setattr(policy, fn.__name__, fn)
    policy.Policy = Policy
    hooks.policy = policy
    google.antigravity = antigravity
    antigravity.hooks = hooks
    antigravity.types = sdk_types
    for name, module in (("google", google), ("google.antigravity", antigravity),
                         ("google.antigravity.types", sdk_types), ("google.antigravity.hooks", hooks),
                         ("google.antigravity.hooks.policy", policy)):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
