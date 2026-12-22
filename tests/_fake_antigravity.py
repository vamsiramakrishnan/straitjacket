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
* Which builtins are active: :data:`DEFAULT` is 0.1.24's
  ``BuiltinTools.default()`` (``types.py`` lines 670-681), and
  :func:`resolve_active_tools` its ``connection.resolve_active_tools``
  (``enabled_tools`` is the whole set; else the default less
  ``disabled_tools``). ``CapabilitiesConfig`` refuses both lists at once, as
  0.1.24's validator does. :func:`later_builtins` adds members, standing in
  for a later SDK whose new builtins are on by default.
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

#: ``BuiltinTools.default()`` in google-antigravity 0.1.24, in enum order: every
#: builtin but ASK_QUESTION and the deprecated LIST_DIR, SEARCH_DIR and FIND_FILE.
DEFAULT = ("view_file", "create_file", "edit_file", "run_command", "invoke_subagent",
           "run_workflow", "generate_image", "search_web", "read_url_content", "schedule",
           "finish")


def later_builtins(**extra: str):
    """``BuiltinTools`` with ``extra`` members (NAME="value"), as a later SDK might add."""
    return enum.Enum("BuiltinTools", [(t.name, t.value) for t in BuiltinTools] + list(extra.items()),
                     type=str)


def default_tools(builtins=BuiltinTools) -> list[str]:
    """The default set for ``builtins``: :data:`DEFAULT`, plus any member 0.1.24
    lacks (a later SDK's new builtin, assumed on by default)."""
    known = {t.value for t in BuiltinTools}
    return [*DEFAULT, *(t.value for t in builtins if t.value not in known)]


def _tool_name(tool) -> str:
    return str(getattr(tool, "value", tool))


def resolve_active_tools(cfg, builtins=BuiltinTools) -> set[str]:
    """0.1.24's ``connection.resolve_active_tools``, as tool names."""
    if cfg is not None:
        if cfg.enabled_tools is not None:
            return {_tool_name(t) for t in cfg.enabled_tools}
        if cfg.disabled_tools is not None:
            return set(default_tools(builtins)) - {_tool_name(t) for t in cfg.disabled_tools}
    return set(default_tools(builtins))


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


def install(monkeypatch, captured: dict, builtins=BuiltinTools) -> None:
    """Put the fake SDK in ``sys.modules``; each config lands in ``captured``.
    ``builtins`` replaces the ``BuiltinTools`` enum (see :func:`later_builtins`)."""

    class CapabilitiesConfig:
        def __init__(self, enable_subagents=True, enabled_tools=None, disabled_tools=None, **kw):
            if enabled_tools is not None and disabled_tools is not None:
                raise ValueError("enabled_tools and disabled_tools should be mutually exclusive.")
            self.enable_subagents = enable_subagents
            # pydantic validates list[BuiltinTools]: an unknown name is an error.
            self.enabled_tools = (None if enabled_tools is None
                                  else [builtins(_tool_name(t)) for t in enabled_tools])
            self.disabled_tools = (None if disabled_tools is None
                                   else [builtins(_tool_name(t)) for t in disabled_tools])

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
            active = resolve_active_tools(kw["capabilities"], builtins)
            has_write_tools = bool(active - {t.value for t in _READ_ONLY | _DEPRECATED})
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

    google: Any = types.ModuleType("google")
    antigravity: Any = types.ModuleType("google.antigravity")
    antigravity.Agent = Agent
    antigravity.CapabilitiesConfig = CapabilitiesConfig
    antigravity.LocalAgentConfig = LocalAgentConfig
    sdk_types: Any = types.ModuleType("google.antigravity.types")
    sdk_types.BuiltinTools = builtins
    hooks: Any = types.ModuleType("google.antigravity.hooks")
    policy: Any = types.ModuleType("google.antigravity.hooks.policy")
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
