"""Repository policy: committed ``ctx.toml`` plus hard defaults from SPEC §13."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ctx import DEFAULT_CAPTURE_BYTES
from ctx.cachettl import MAX_WAIT_SLICE_S, WAIT_SLICE_S

# One source of truth for the host-neutral lean-model default (stdlib-only
# module, no import cycle) so the config default never drifts from the
# engagement mechanism's own default.
from ctx.engagement import DEFAULT_LEAN_MODELS as _DEFAULT_LEAN_MODELS
from ctx.engagement import (
    EMISSION_NUDGE_TOKENS_DEFAULT as _EMISSION_NUDGE_TOKENS_DEFAULT,
)

CONFIG_FILENAME = "ctx.toml"
IGNORE_FILENAME = ".ctxignore"

# Secret-bearing paths excluded from automatic capture regardless of config
# (SPEC §5.5). ``.ctxignore`` adds to these; nothing can remove them silently.
BUILTIN_DENY_GLOBS = (
    ".git",
    ".git/**",
    "**/.git",
    "**/.git/**",
    ".env",
    ".env.*",
    "**/.env",
    "**/.env.*",
    "**/secrets/**",
    "**/credentials/**",
    "**/*.pem",
    "**/*.key",
    "**/id_rsa*",
    "**/id_ed25519*",
    "**/.aws/**",
    "**/.config/gcloud/**",
    "**/.ssh/**",
    # Well-known credential files (.netrc, .npmrc, *.tfvars ...) are matched
    # by name, case-insensitively, by ctx.secretpaths (Workspace.is_ignored).
)


@dataclass(frozen=True)
class Budgets:
    digest_tokens: int = 480
    result_tokens: int = 1200
    turn_retrieval_tokens: int = 2800
    max_inline_bytes: int = 16384
    max_inline_lines: int = 240
    max_matches: int = 80
    session_read_budget_bytes: int = 262144
    # Universal emission gate (ctx.hook._emission_gate): a PostToolUse tool
    # result larger than this many bytes is replaced by a bounded digest with
    # a working retrieval ref. Decoupled from max_inline_bytes (input path) on
    # purpose; keep in sync with hook._MAX_TOOL_OUTPUT_BYTES_DEFAULT.
    max_tool_output_bytes: int = 16384
    # Window-pressure threshold (percent): when the Tier-0 proxy reports the
    # context window at or above this fullness, the guard tightens its inline
    # and session read budgets (see ctx.hook._apply_window_pressure).
    window_pressure_pct: int = 70
    # Failure asymmetry (measured, rtk-corpus eval): success output is
    # boilerplate, failure output is evidence. A failing run's digest gets
    # this multiple of the standard emission budget.
    failure_budget_factor: float = 2.0
    # HEAD/TAIL evidence window for text/v1 floods (eval-collapse S-C: CLIs
    # put conclusions at the END — the script's own SUMMARY tail line was
    # omitted when only "head stdout:L1" rode). First H and last T lines are
    # shown; the middle is declared-omitted with a span/--lines address.
    digest_head_lines: int = 5
    digest_tail_lines: int = 5
    # How a run digest is worded when it is delivered (ctx.digest.compact):
    # "compact" says the same facts in fewer words, "full" is the stored form.
    digest_layout: str = "compact"
    # Evidence map (ctx.digest.evidence_map): byte cap for its excerpts plus
    # its list of other distinct messages, measured after redaction. The
    # accounting line and the closing sentence ride outside the cap.
    evidence_map_bytes: int = 1500
    # Opt-in coverage-gated verdict lowering: when True, passing verdict
    # commands (tests/builds/lints) below 16 KiB may digest down to 6 KiB
    # only if a structured profile attests 100% coverage with zero omissions.
    verdict_coverage_gate: bool = False


@dataclass(frozen=True)
class Guard:
    mode: str = "guarded"  # advisory | guarded | strict
    unknown_command: str = "force_ask"  # allow | deny | ask | force_ask
    internal_error: str = "allow"  # availability-safe default (SPEC §10.2)
    # auto (default): on Claude Code and Codex shell commands run as written and
    # the output gate bounds them afterwards. rewrite: also capture at birth on
    # Claude Code -- its prompts and rules then concern the `ctx run` wrapper,
    # and a rule from a source ctx cannot read does not see the original.
    # deny: deny with remediation instead of either.
    steering: str = "auto"  # auto | rewrite | deny
    # Replacement surface (default posture): substitute loop-shapes with
    # collapsed ctx ops; set collapse=false to break-glass off.
    collapse: bool = True
    # On hosts with a fail-closed PostToolUse substitution field, let one
    # explicitly named pytest node run natively while the session is still
    # passive. Unexpectedly large output is still captured and replaced by
    # the emission gate. This removes ctx's fixed capture tax from the small
    # named-test case without relaxing Antigravity or broad-suite safety.
    speculative_native: bool = True
    # Repo-tunable classification: prefix matches against the canonical argv.
    allow_commands: tuple[str, ...] = ()
    deny_commands: tuple[str, ...] = ()
    # Post-edit diagnostic delta + 1-hop caller impact on native harness edits
    # (additionalContext only, 0 bytes when clean, warm LSP only).
    post_edit_diagnostics: bool = True
    # Session read ledger + post-edit diff-since-last-read / duplicate-read dedup.
    read_diff_dedup: bool = True
    # Automatic warm-LSP pre-warming and high-signal enrichment on Read and Grep.
    exploration_lsp: bool = True
    # NOTE: the guard hot path (ctx.hook._load_guard_policy) re-reads these
    # keys with its own stdlib-only parser for latency. tests/test_config_hook_
    # parity.py pins the two readers so they can never silently drift.


@dataclass(frozen=True)
class Engagement:
    """Graduated engagement (mechanism C): affordance surface scales with
    measured task scale. See ctx.engagement for the graduation rules."""

    mode: str = "auto"  # auto | active | passive
    activate_after_calls: int = 8
    lean_models: tuple[str, ...] = _DEFAULT_LEAN_MODELS
    # Emission-gate nudge budget (read on the hot path by ctx.hook); pinned to
    # the guard reader by tests/test_config_hook_parity.py.
    emission_nudge_tokens: int = _EMISSION_NUDGE_TOKENS_DEFAULT


@dataclass(frozen=True)
class OrchestratePolicy:
    """Harness collaboration (ctx.orchestrator): a cheap coordinator splits a
    task across the installed harnesses by capability x price and a closed loop
    coordinates it. The coordinator emits a ``ctx.route/v1`` DAG; when none can
    run, a deterministic capability-routed fallback is used. ``confirm`` is off
    by default — the plan is priced, shown, then run (rewrite-not-ask)."""

    confirm: bool = False       # print the priced plan and stop before running
    fallback_only: bool = False  # skip the coordinator model; always use the fallback route
    # Closed-loop totality bounds (mirrors PlanPolicy). The loop stops at the
    # first bound it hits; a single installed harness degrades gracefully.
    max_nodes: int = 12
    max_waves: int = 4
    max_replans: int = 2
    budget_usd: float = 0.0     # 0 = unbounded (still bounded by nodes/waves)
    node_timeout: float = 900.0
    # Opt-in inactivity bound (headlong's shellm: a run that goes silent is
    # dead, a run that is still emitting is allowed its wall clock). Seconds
    # without a byte of host output before the node is killed as `stalled`,
    # distinct from `wall_timeout` (still active when node_timeout ran out).
    # 0 = off: only the wall clock bounds a node. Claude nodes stream their
    # events (--output-format stream-json) only while this is on, so the
    # default launch stays byte-identical.
    idle_timeout: float = 0.0
    # Opt-in: independent mutation nodes with explicit disjoint targets run in
    # detached Git worktrees and merge only after every patch preflights.
    isolated_worktrees: bool = False
    # A per-node strict_output_schema remains authoritative; this setting makes
    # every declared output_schema fail closed without changing untyped nodes.
    strict_worker_yields: bool = False
    # Task-ledger steward bounds (docs/TASK-LEDGER.md). ``max_attempts`` is
    # how many times one node may be claimed before the steward stops trying
    # (2 preserves the historical "escalate once" shape). ``expected_turns``
    # is the per-node claim the steward compares actual turns against; going
    # past it is the over-turns feedback signal. ``turn_ceiling`` > 0 also
    # HARD-bounds Claude nodes at launch via --max-turns; 0 observes only.
    max_attempts: int = 2
    expected_turns: int = 12
    turn_ceiling: int = 0
    # Opt-in: a frontier model assigned to a mutation node is asked to plan,
    # make one validated edit, then hand off; on that signal the SAME node's
    # next attempt runs on the cheapest installed model below frontier,
    # carrying the plan and the first edit forward (docs/PREWALK.md). A
    # model that ignores the instruction may finish itself. Extra planning
    # and verification can cost more; savings require a matched evaluation.
    prewalk: bool = False
    # Optional paired evaluation JSONL. Native remains the default without evidence.
    edit_policy_file: str = ""
    prewalk_policy_file: str = ""
    # Complexity-adaptive implementation tier for the deterministic fallback:
    # "standard" (Gemini-3.6-flash) for real work, "economy" (3.5-flash-lite) for
    # simple edits. A live coordinator overrides this per task.
    implement_tier: str = "standard"
    # Coarse per-node token estimates for the deterministic fallback route and
    # for pricing the plan up front; real spend is reconciled from wire truth.
    explore_input_tokens: int = 24000
    explore_output_tokens: int = 3000
    implement_input_tokens: int = 48000
    implement_output_tokens: int = 9000
    review_input_tokens: int = 20000
    review_output_tokens: int = 2500


@dataclass(frozen=True)
class StorePolicy:
    backend: str = "user-state"  # user-state | local (advisory only)
    retention_days: int = 30
    # Hard cap on the output bytes a captured command stores per stream
    # (stdout and stderr each; head and tail kept, the middle dropped and
    # counted). See ctx.capture and docs/CONFIGURATION.md.
    max_capture_bytes: int = DEFAULT_CAPTURE_BYTES


@dataclass(frozen=True)
class PlanPolicy:
    """Compiled evidence plans (docs/EVIDENCE-PLANS.md): totality bounds and
    the epochal-control default. ``max_nodes``/``max_fanout`` are ceilings —
    a plan's own budget may only tighten them, never exceed them."""

    max_nodes: int = 24
    max_fanout: int = 64
    wall_seconds: float = 120.0
    replans: int = 1


@dataclass(frozen=True)
class WorkspacePolicy:
    allow_outside_root: bool = False
    follow_symlinks: bool = False
    nested_repos: str = "separate"
    respect_gitignore: bool = True


def _all_redaction_patterns() -> tuple[str, ...]:
    from ctx.textutil import REDACTION_PATTERNS

    return tuple(REDACTION_PATTERNS)


@dataclass(frozen=True)
class Redaction:
    enabled: bool = True
    # Default: every vendored pattern. A committed ctx.toml may narrow this.
    patterns: tuple[str, ...] = field(default_factory=_all_redaction_patterns)


@dataclass(frozen=True)
class SessionPolicy:
    """``carry``: ``on`` (default) opens the session after Claude Code's
    ``/clear`` with what was said before it (:mod:`ctx.carry`); anything
    else is ``off``."""

    carry: str = "on"


@dataclass(frozen=True)
class TestsPolicy:
    """``quick`` (OFF by default): a pytest command under ``ctx run`` runs
    only the tests an edit can reach, then the whole suite once that is green
    (:mod:`ctx.quicktests`). ``quick_min_seconds``: a suite faster than this
    is left alone, because selecting tests would cost more than it saves."""

    __test__ = False  # not a test class, whatever its name says to pytest
    quick: bool = False
    quick_min_seconds: float = 30.0


@dataclass(frozen=True)
class SurfacePolicy:
    """Capability-surface containment (the input side). A SessionStart
    pre-flight gate audits the discretionary surface before any work begins —
    'bound before bloat', the mirror of the output side's 'capture before
    flood'. See docs/CAPABILITY-SURFACE.md."""

    max_static_tokens: int = 8000   # discretionary-surface budget per turn
    gate: str = "warn"              # off | warn (advisory at SessionStart)
    default_profile: str = ""       # profile to suggest when over budget
    gateway: bool = False           # gateway is the MCP delivery (progressive disclosure)
    probe: bool = True              # measure real MCP tool schemas (cached) in the gate
    # Surface plan applied when `ctx wrap claude` launches a session:
    # auto (host-native disclosure, usage-evidenced skill trimming) | off |
    # <profile name>. The `--surface` flag overrides it per launch.
    wrap: str = "auto"
    # Sessions of transcript evidence required before `auto` narrows any
    # skill to name-only (one session says nothing about "never used").
    wrap_min_sessions: int = 5


@dataclass(frozen=True)
class MediaPolicy:
    """Media reads (ctx.mediaread, read on the guard hot path by ctx.hook).

    ``image_read``: what a native read of a large image does. ``advise``
    (default) lets it proceed unchanged with a short note naming the exact
    ``ctx view`` crop command; ``redirect`` opts into replacing the read with
    a gridded overview (falls back to the note without Pillow, on error, or
    past ``redirect_budget_ms``); ``off`` leaves image reads alone.
    ``video_read``: ``steer`` (default) denies a read of video or audio with
    the exact ``ctx view`` command; ``off`` leaves it alone.
    ``file_mentions`` (OFF by default): under ``ctx wrap claude``, route
    ``@file`` prompt mentions through the Read tool (and so through this
    guard) by setting CLAUDE_CODE_DISABLE_FILE_MENTIONS=1 in the child; never
    outside the wrapper, never over the user's own value. Observed on Claude
    Code 2.1.322 (haiku, -p): the host already does not inline a large
    mention (a 352 KB log became a ``too_large`` reference, a 58 KB one got no
    attachment) and the model searched and answered correctly; routed through
    Read, the same 58 KB log was bounded to 240 lines and the model, not then
    told of the bound, answered wrongly. Worth enabling when mentions of
    images (so the media note applies) or of files the host does inline
    should pass the guard; the bound is now stated to the model."""

    image_read: str = "advise"          # advise | redirect | off
    video_read: str = "steer"           # steer | off
    file_mentions: bool = False
    redirect_budget_ms: int = 6000      # clamped to 500..8000 (hook timeout is 10 s)


_IMAGE_READ_MODES = ("advise", "redirect", "off")
_VIDEO_READ_MODES = ("steer", "off")


def _media_policy(raw: Any) -> MediaPolicy:
    """``[media]`` with unknown values falling back to the default, never to
    a different behavior (mirrors the hot-path reader in ctx.hook)."""
    md = MediaPolicy()
    if not isinstance(raw, dict):
        return md
    image_read = raw.get("image_read")
    video_read = raw.get("video_read")
    budget = raw.get("redirect_budget_ms")
    return MediaPolicy(
        image_read=image_read if image_read in _IMAGE_READ_MODES else md.image_read,
        video_read=video_read if video_read in _VIDEO_READ_MODES else md.video_read,
        file_mentions=_coerce_like(md.file_mentions, raw.get("file_mentions", md.file_mentions)),
        redirect_budget_ms=(max(500, min(budget, 8000))
                            if isinstance(budget, int) and not isinstance(budget, bool)
                            else md.redirect_budget_ms),
    )


@dataclass(frozen=True)
class IntakePolicy:
    """The prompt gate: what happens to an oversized pasted prompt.

    ``mode``
      ``advise`` (default): oversized content is stored once and a bounded
      digest with its retrieval handle is ADDED as context. A prompt hook
      cannot shorten or replace the prompt on Claude Code or Codex, so the
      paste still reaches the model this turn; the value is that it becomes
      addressable (cite and re-read regions) and survives compaction.
      ``block``: the content is stored and the prompt is stopped before any
      model call; the user is told the handle and how to resend their message
      without the paste (one resubmission). The only hook-level way to keep a
      paste out of context entirely.
      ``off``: the gate does nothing and stores nothing.

      ``mode`` is a privacy control, so it fails toward ``off``: it is
      trimmed and case-folded, and anything that is not exactly one of the
      three (a typo, a non-string, an ``[intake]`` that is not a table) means
      ``off``; and a ``ctx.toml`` that cannot be parsed at all means ``off``
      for the gate, never the default.

    ``threshold_bytes``
      A pasted region, or a prompt with no separable paste, larger than this
      many UTF-8 bytes is stored. 0 (default) means ``[budgets]
      max_inline_bytes``. Values below 4096 are raised to 4096, which keeps
      the common short prompt free of any work.

    Privacy: stored prompt content is user content, kept VERBATIM and
    UNREDACTED (redaction applies to what the model is shown, never to the
    stored bytes) in this machine's ctx state directory for this workspace
    (``$CTX_STATE_HOME`` or ``$XDG_STATE_HOME/ctx/workspaces/<id>/``; that
    directory is mode 0700 and files are 0600) for ``[store] retention_days``
    (30 by default), and is then eligible for ``ctx gc``. Nothing leaves the
    machine. The gate never stores a prompt inside the repository on its own:
    when the state directory is unusable (the automatic in-project
    fallback) the prompt goes through unstored; only an explicit ``[store]
    backend = "local"`` keeps it in the project's ``.ctx-session-reads/store``.
    With mode ``off`` nothing is stored. The gate books no "tokens avoided":
    its telemetry event records bytes stored with raw equal to emitted.
    """

    mode: str = "advise"          # advise | block | off
    threshold_bytes: int = 0      # 0 = [budgets] max_inline_bytes


#: Hosted default for ``[picker] endpoint`` (a compatible server can be named
#: instead). Contacted only when ``[picker] mode`` is ``shadow`` or ``model``.
PICKER_DEFAULT_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"


@dataclass(frozen=True)
class PickerPolicy:
    """Who chooses which distinct messages a digest's evidence map expands.

    ``mode``
      ``local`` (default): the deterministic local rule; nothing is sent
      anywhere and no network module is imported.
      ``shadow``: the decision endpoint is asked too and both choices are
      recorded in ``.ctx-session-reads/picker.jsonl``, but the digest is the
      local one, byte for byte.
      ``model``: the endpoint's yes/no relevance scores choose the expanded
      excerpts (top ``threshold``-or-better, local order for the rest).
      The list of every other message is unchanged, so nothing is hidden.

      Any value other than ``shadow`` or ``model`` means ``local``: sending
      is opt-in and a typo never turns it on.

    What is sent, only in ``shadow``/``model`` mode: an intent line (the
    user's last prompt when ctx has it, first 300 characters, else the
    command line and ``--focus``), the command, and up to ``max_candidates``
    candidate excerpts (each at most ``max_candidate_bytes``), all redacted.
    The key is read from the environment variable NAMED by ``api_key_env``
    at call time; its value is never logged, stored or shown. On a timeout
    (``timeout_ms``), an error, a missing key or a malformed answer the
    digest is exactly the local one and the failure is recorded once in
    ``guard-failures.jsonl``.

    ``model`` defaults to ``gemini-decision-2`` (1.9.0; it was
    ``gemini-decision-1``). A home file that names ``model`` keeps its own.
    Google advises recalibrating thresholds when moving from v1 to v2, so a
    ``threshold`` tuned on v1 may want a second look.
    """

    mode: str = "local"           # local | shadow | model
    endpoint: str = PICKER_DEFAULT_ENDPOINT
    model: str = "gemini-decision-2"
    api_key_env: str = "GEMINI_API_KEY"
    timeout_ms: int = 3000
    threshold: float = 0.5
    max_candidates: int = 40
    max_candidate_bytes: int = 600
    #: connection, home file only: "" no proxy, "env" the environment's,
    #: or a proxy URL; a CA bundle path ("" = the built-in trust store)
    proxy: str = ""
    ca_file: str = ""
    #: where the effective mode came from (shown by `ctx doctor`)
    source: str = "default"
    #: settings that were ignored, and why (shown by `ctx doctor`)
    notes: tuple[str, ...] = ()


#: The only names ``api_key_env`` may take: even a wrong file can never name
#: an arbitrary secret as the value sent off the machine.
PICKER_KEY_ENVS = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "CTX_PICKER_API_KEY")
_PICKER_KEYS = ("mode", "endpoint", "model", "api_key_env", "timeout_ms", "threshold",
                "max_candidates", "max_candidate_bytes", "proxy", "ca_file")
#: What a workspace ctx.toml or an environment variable may do: only turn
#: the picker off (mode = "local") or LOWER these limits. Both can be set by
#: a repository (ctx.toml; a host's project settings can set the hook's
#: environment), so neither can turn sending on or choose where it goes.
_PICKER_LOWER = ("max_candidates", "max_candidate_bytes", "timeout_ms")
_PICKER_ENV = {
    "mode": "CTX_PICKER_MODE", "endpoint": "CTX_PICKER_ENDPOINT", "model": "CTX_PICKER_MODEL",
    "api_key_env": "CTX_PICKER_API_KEY_ENV", "timeout_ms": "CTX_PICKER_TIMEOUT_MS",
    "threshold": "CTX_PICKER_THRESHOLD", "max_candidates": "CTX_PICKER_MAX_CANDIDATES",
    "max_candidate_bytes": "CTX_PICKER_MAX_CANDIDATE_BYTES",
}


def account_home() -> str | None:
    """The current account's home directory from the OS account database
    (``pwd``), never from ``$HOME``. On Windows (no ``pwd``) the user
    profile folder the OS reports (``SHGetFolderPathW(CSIDL_PROFILE)``).
    None when it cannot be determined (the picker then stays local).
    Tests monkeypatch this one function."""
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_dir or None
    except ImportError:
        pass
    except (KeyError, OSError):
        return None
    try:  # pragma: no cover - Windows only
        import ctypes
        from ctypes import wintypes

        buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x0028, None, 0, buf) == 0:
            return buf.value or None
    except Exception:
        return None
    return None


def user_config_path() -> Path | None:
    """``<account home>/.config/ctx/config.toml``: the ONLY place that can
    turn the picker on. Not ``$HOME`` or ``$XDG_CONFIG_HOME``: both can be
    set by project-controlled configuration on some hosts."""
    home = account_home()
    return Path(home) / ".config" / "ctx" / "config.toml" if home else None


def current_uid() -> int | None:
    """The current user id (None where there is none). Tests monkeypatch
    this, as they do :func:`account_home`."""
    return os.getuid() if hasattr(os, "getuid") else None


_USER_FILE_MAX = 65536


def _stat_problem(st: os.stat_result) -> str | None:
    uid = current_uid()
    if uid is None:
        return None
    if st.st_uid != uid:
        return "not owned by the current user"
    if st.st_mode & 0o022:
        return "writable by group or others"
    return None


def file_trust_problem(path: str | Path) -> str | None:
    """None when ``path`` may be trusted (POSIX: owned by the current user,
    not writable by group or others), else why not."""
    try:
        st = os.stat(path)
    except OSError as e:
        return f"cannot stat ({type(e).__name__})"
    return _stat_problem(st)


def _read_trusted(path: Path) -> tuple[str | None, str | None]:
    """(text, None) or (None, why): the file is opened once and the owner
    and mode are checked on THAT descriptor (fstat) before it is read from,
    so nothing can be swapped in between the check and the read."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as e:
        return None, f"cannot open ({type(e).__name__})"
    try:
        import stat as _stat

        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode):
            return None, "not a regular file"
        why = _stat_problem(st)
        if why:
            return None, why
        data = b""
        while len(data) <= _USER_FILE_MAX:
            chunk = os.read(fd, 16384)
            if not chunk:
                break
            data += chunk
        if len(data) > _USER_FILE_MAX:
            return None, "too large"
        return data.decode("utf-8"), None
    except (OSError, UnicodeDecodeError) as e:
        return None, f"unreadable ({type(e).__name__})"
    finally:
        os.close(fd)


#: Values of CTX_PICKER_MODE / mode that mean off.
_OFF_WORDS = ("local", "off", "0", "false", "no", "none", "disabled")


def resolve_picker(ws_raw: Any, workspace_root: Path | None) -> PickerPolicy:
    """The effective ``[picker]``. Only the account-home file can turn the
    picker on or set its endpoint, model and key variable; environment
    variables and the workspace ``ctx.toml`` may only turn it off
    (``mode = "local"``) or lower ``max_candidates``, ``max_candidate_bytes``
    and ``timeout_ms``. Anything else is ignored and recorded once in the
    guard-failure ledger; so is a file that fails the ownership check or
    names a key variable outside :data:`PICKER_KEY_ENVS`."""
    proto = PickerPolicy()
    vals: dict[str, Any] = {}
    source = "default"
    notes: list[str] = []
    path = user_config_path()
    if path is not None and os.path.lexists(path):
        text, why = _read_trusted(path)
        if why:
            notes.append(f"{path} ignored: {why}")
        else:
            import tomllib

            try:
                user = tomllib.loads(text or "").get("picker")
            except tomllib.TOMLDecodeError:
                user = None
                notes.append(f"{path} ignored: unreadable")
            if isinstance(user, dict):
                for k, v in user.items():
                    if k in _PICKER_KEYS:
                        vals[k] = _coerce_like(getattr(proto, k), v)
                if "mode" in user:
                    source = str(path)
    pol = replace(proto, **vals)
    if pol.api_key_env not in PICKER_KEY_ENVS:
        notes.append(f"api_key_env must be one of {', '.join(PICKER_KEY_ENVS)}; picker kept local")
        pol = replace(pol, mode="local", api_key_env=proto.api_key_env)
    mode = pol.mode.strip().casefold() if isinstance(pol.mode, str) else "local"
    pol = replace(pol, mode=mode if mode in ("shadow", "model") else "local")

    def lower_only(items: dict[str, Any], where: str) -> list[str]:
        nonlocal pol, source
        ignored = []
        for k, v in items.items():
            word = _mode_word(v)
            if k == "mode" and word in _OFF_WORDS:
                if pol.mode != "local":
                    pol = replace(pol, mode="local")
                    source += f"; disabled by {where}"
            elif k == "mode" and word == "shadow" and pol.mode in ("shadow", "model"):
                if pol.mode == "model":       # lowering model to shadow is allowed
                    pol = replace(pol, mode="shadow")
                    source += f"; lowered to shadow by {where}"
            elif k in _PICKER_LOWER:
                lowered = _coerce_like(getattr(proto, k), v)
                if lowered < getattr(pol, k):
                    pol = replace(pol, **{k: lowered})
            else:
                ignored.append(k)
        return ignored

    env_items = {k: os.environ[n].strip() for k, n in _PICKER_ENV.items()
                 if os.environ.get(n, "").strip()}
    ignored_env = lower_only(env_items, "the environment")
    if ignored_env:
        names = sorted(_PICKER_ENV[k] for k in ignored_env)
        notes.append("the environment can only disable the picker or lower its limits; "
                     "ignored: " + ", ".join(names))
    if isinstance(ws_raw, dict) and ws_raw:
        ignored = lower_only(ws_raw, "workspace ctx.toml")
        if ignored:
            notes.append("workspace ctx.toml [picker] can only disable the picker or lower its "
                         "limits; ignored: " + ", ".join(sorted(ignored)))
    for n in notes:
        _note_ignored_picker(workspace_root, n)
    return replace(pol,
                   timeout_ms=max(100, min(pol.timeout_ms, 30000)),
                   threshold=max(0.0, min(pol.threshold, 1.0)),
                   max_candidates=max(1, min(pol.max_candidates, 200)),
                   max_candidate_bytes=max(80, min(pol.max_candidate_bytes, 4000)),
                   source=source, notes=tuple(notes))


def _note_ignored_picker(workspace_root: Path | None, detail: str, stage: str = "picker") -> None:
    """One guard-failure record per distinct reason (``stage`` names the
    section: ``picker`` or ``decider``)."""
    if workspace_root is None:
        return
    try:
        import json
        import time

        from ctx.sessiondir import session_reads_dir

        d = session_reads_dir(workspace_root)
        ledger = os.path.join(d, "guard-failures.jsonl")
        needle = json.dumps(detail)
        try:
            with open(ledger, encoding="utf-8") as fh:
                if any(needle in line for line in fh):
                    return
        except OSError:
            pass
        os.makedirs(d, exist_ok=True)
        with open(ledger, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"op": "config", "stage": stage, "error": "ignored",
                                 "detail": detail, "ts": time.time()}, sort_keys=True) + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------- [jobs]
#: The environment variable that sets ``[jobs] wait_slice_s``.
JOB_WAIT_SLICE_ENV = "CTX_JOB_WAIT_SLICE_S"
#: The shortest non-zero wait slice; a smaller positive value is raised to it.
MIN_WAIT_SLICE_S = 30


@dataclass(frozen=True)
class JobsPolicy:
    """Background jobs (``[jobs]``).

    ``wait_slice_s``
      How long one ``ctx job <id> --wait`` blocks at most before it returns a
      compact "still running" status (exit 124) when no ``--timeout`` is
      given. The default, 240 s (:data:`ctx.cachettl.WAIT_SLICE_S`), is a
      minute under the shortest prompt-cache lifetime, so the agent's next
      request still reads its cached prefix. ``0`` or less means no slice
      (the wait is bounded by ``--timeout`` only; add ``--done-only`` for
      the 1.8 wait). Any other value, a fraction under 1 included, is
      clamped to 30..3540 (:data:`ctx.cachettl.MAX_WAIT_SLICE_S`). A workspace
      ``ctx.toml`` and the environment (``CTX_JOB_WAIT_SLICE_S``, which wins)
      may both set it: it only changes how long a local wait blocks, and
      nothing leaves the machine.
    """

    wait_slice_s: int = WAIT_SLICE_S


def clamp_wait_slice(value: Any) -> int | None:
    """``value`` as a wait slice: 0 (no slice) or 30..3540 seconds; None when
    it is not a number (the caller keeps what it had)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None  # NaN and infinities are not a number of seconds
    if f <= 0:
        return 0
    # Compared before truncating: 0.5 is a (tiny) slice, clamped to 30 s,
    # never "no slice".
    return max(MIN_WAIT_SLICE_S, min(int(min(f, MAX_WAIT_SLICE_S)), MAX_WAIT_SLICE_S))


def _jobs_policy(raw: Any) -> JobsPolicy:
    """``[jobs]`` from the workspace ``ctx.toml``, then ``CTX_JOB_WAIT_SLICE_S``."""
    slice_s = WAIT_SLICE_S
    if isinstance(raw, dict) and "wait_slice_s" in raw:
        got = clamp_wait_slice(raw.get("wait_slice_s"))
        if got is not None:
            slice_s = got
    env = os.environ.get(JOB_WAIT_SLICE_ENV, "").strip()
    if env:
        got = clamp_wait_slice(env)
        if got is not None:
            slice_s = got
    return JobsPolicy(wait_slice_s=slice_s)


# ---------------------------------------------------------------- [decider]
#: Default model of the decider (the Decisions API's current model).
DECIDER_DEFAULT_MODEL = "gemini-decision-2"


@dataclass(frozen=True)
class DeciderPolicy:
    """A hosted yes/no, choice or score decision model (``[decider]``),
    used by ``ctx decide`` and by a cache-aware ``ctx job --wait``.

    ``mode``
      ``off`` (default): nothing is sent anywhere and no network module is
      imported. ``shadow``: a job wait asks and records the answer in
      ``.ctx-session-reads/decider.jsonl`` but never acts on it (``ctx
      decide`` refuses). ``on``: answers are used. Anything else means
      ``off``: sending is opt-in and a typo never turns it on.

    Where it may be set (the picker's rules): only the account-home file
    ``<account home>/.config/ctx/config.toml`` can turn it on or set
    ``endpoint``, ``model``, ``api_key_env``, ``threshold``, ``proxy`` and
    ``ca_file``. The environment (``CTX_DECIDER_MODE``,
    ``CTX_DECIDER_TIMEOUT_MS``, ``CTX_DECIDER_MIN_INTERVAL_S``,
    ``CTX_DECIDER_MAX_INPUT_BYTES``) and a workspace ``[decider]`` may only
    turn it off, lower ``on`` to ``shadow``, lower ``timeout_ms`` and
    ``max_input_bytes``, and raise ``min_interval_s``. Everything else is
    ignored and recorded once in ``guard-failures.jsonl`` (stage
    ``decider``); ``api_key_env`` outside :data:`PICKER_KEY_ENVS` keeps it
    off.

    What is sent: a fixed framing line, the redacted text the caller asks
    about (its last ``max_input_bytes`` bytes: the tail, where a log's
    conclusion is), and the questions. The key is read from the variable
    NAMED by ``api_key_env`` at call time and sent only in the request
    header; it is never logged, stored or shown.
    """

    mode: str = "off"             # off | shadow | on
    #: ``shadow``: at each prompt, record whether a new session would have
    #: done (:mod:`ctx.session_shadow`). It sends prompt text, which nothing
    #: else here does, so it has its own switch: home file only, and a
    #: workspace or the environment may only turn it off.
    sessions: str = "off"         # off | shadow
    endpoint: str = PICKER_DEFAULT_ENDPOINT
    model: str = DECIDER_DEFAULT_MODEL
    api_key_env: str = "GEMINI_API_KEY"
    timeout_ms: int = 2000        # clamped to 100..10000
    #: a job wait asks at most once per interval, and only about new output
    min_interval_s: float = 15.0  # clamped to 5..600
    max_input_bytes: int = 6000   # clamped to 256..20000
    #: a job wait wakes when P(yes) >= threshold
    threshold: float = 0.8        # clamped to 0.5..0.99
    #: connection, home file only (as the picker's)
    proxy: str = ""
    ca_file: str = ""
    #: where the effective mode came from (shown by `ctx doctor`)
    source: str = "default"
    #: settings that were ignored, and why (shown by `ctx doctor`)
    notes: tuple[str, ...] = ()


_DECIDER_KEYS = ("mode", "sessions", "endpoint", "model", "api_key_env", "timeout_ms", "min_interval_s",
                 "max_input_bytes", "threshold", "proxy", "ca_file")
#: What the environment or a workspace may LOWER (or, for the interval, raise).
_DECIDER_LOWER = ("timeout_ms", "max_input_bytes")
_DECIDER_RAISE = ("min_interval_s",)
#: Every variable the decider reads, the ones that can only be ignored
#: included, so setting one of those is named in the notes.
_DECIDER_ENV = {
    "mode": "CTX_DECIDER_MODE", "sessions": "CTX_DECIDER_SESSIONS",
    "timeout_ms": "CTX_DECIDER_TIMEOUT_MS",
    "min_interval_s": "CTX_DECIDER_MIN_INTERVAL_S",
    "max_input_bytes": "CTX_DECIDER_MAX_INPUT_BYTES",
    "endpoint": "CTX_DECIDER_ENDPOINT", "model": "CTX_DECIDER_MODEL",
    "api_key_env": "CTX_DECIDER_API_KEY_ENV", "threshold": "CTX_DECIDER_THRESHOLD",
}


def _number_like(default: int | float, value: Any) -> int | float | None:
    """``value`` as the type of ``default``, or None when it is not a number
    (a non-number from the environment or a workspace is ignored, never read
    as the default)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return int(f) if isinstance(default, int) else f


def _mode_word(value: Any) -> str | None:
    """A ``mode`` value as a word: TOML ``false`` and ``0`` read as the off
    words they spell (a workspace that writes ``mode = false`` means off)."""
    if isinstance(value, str):
        return value.strip().casefold()
    if value is False:
        return "false"
    if not isinstance(value, bool) and isinstance(value, (int, float)) and value == 0:
        return "0"
    return None


def resolve_decider(ws_raw: Any, workspace_root: Path | None) -> DeciderPolicy:
    """The effective ``[decider]``, under exactly the picker's trust rules
    (see :class:`DeciderPolicy` and :func:`resolve_picker`)."""
    proto = DeciderPolicy()
    vals: dict[str, Any] = {}
    source = "default"
    notes: list[str] = []
    path = user_config_path()
    if path is not None and os.path.lexists(path):
        text, why = _read_trusted(path)
        if why:
            notes.append(f"{path} ignored for the decider: {why}")
        else:
            import tomllib

            try:
                user = tomllib.loads(text or "").get("decider")
            except tomllib.TOMLDecodeError:
                user = None
                notes.append(f"{path} ignored for the decider: unreadable")
            if isinstance(user, dict):
                for k, v in user.items():
                    if k in _DECIDER_KEYS:
                        vals[k] = _coerce_like(getattr(proto, k), v)
                if "mode" in user:
                    source = str(path)
    pol = replace(proto, **vals)
    if pol.api_key_env not in PICKER_KEY_ENVS:
        notes.append(f"decider api_key_env must be one of {', '.join(PICKER_KEY_ENVS)}; "
                     "decider kept off")
        pol = replace(pol, mode="off", api_key_env=proto.api_key_env)
    mode = pol.mode.strip().casefold() if isinstance(pol.mode, str) else "off"
    pol = replace(pol, mode=mode if mode in ("shadow", "on") else "off",
                  sessions="shadow" if _mode_word(pol.sessions) == "shadow" else "off")

    def reduce_only(items: dict[str, Any], where: str) -> list[str]:
        nonlocal pol, source
        ignored = []
        for k, v in items.items():
            word = _mode_word(v)
            if k == "mode" and word in _OFF_WORDS:
                if pol.mode != "off":
                    pol = replace(pol, mode="off")
                    source += f"; disabled by {where}"
            elif k == "mode" and word == "shadow" and pol.mode in ("shadow", "on"):
                if pol.mode == "on":          # lowering on to shadow is allowed
                    pol = replace(pol, mode="shadow")
                    source += f"; lowered to shadow by {where}"
            elif k == "sessions" and word in _OFF_WORDS:
                pol = replace(pol, sessions="off")
            elif k in _DECIDER_LOWER or k in _DECIDER_RAISE:
                got = _number_like(getattr(proto, k), v)
                if got is None:
                    ignored.append(k)
                elif k in _DECIDER_LOWER and got < getattr(pol, k):
                    pol = replace(pol, **{k: got})
                elif k in _DECIDER_RAISE and got > getattr(pol, k):
                    pol = replace(pol, **{k: got})
            else:
                ignored.append(k)
        return ignored

    env_items = {k: os.environ[n].strip() for k, n in _DECIDER_ENV.items()
                 if os.environ.get(n, "").strip()}
    ignored_env = reduce_only(env_items, "the environment")
    if ignored_env:
        names = sorted(_DECIDER_ENV[k] for k in ignored_env)
        notes.append("the environment can only disable the decider, lower its limits or "
                     "raise its interval; ignored: " + ", ".join(names))
    if isinstance(ws_raw, dict) and ws_raw:
        ignored = reduce_only(ws_raw, "workspace ctx.toml")
        if ignored:
            notes.append("workspace ctx.toml [decider] can only disable the decider, lower its "
                         "limits or raise its interval; ignored: " + ", ".join(sorted(ignored)))
    elif ws_raw is not None and not isinstance(ws_raw, dict):
        notes.append("workspace ctx.toml [decider] is not a table; ignored")
    for n in notes:
        _note_ignored_picker(workspace_root, n, stage="decider")
    return replace(pol,
                   timeout_ms=max(100, min(int(pol.timeout_ms), 10000)),
                   min_interval_s=max(5.0, min(float(pol.min_interval_s), 600.0)),
                   max_input_bytes=max(256, min(int(pol.max_input_bytes), 20000)),
                   threshold=max(0.5, min(float(pol.threshold), 0.99)),
                   source=source, notes=tuple(notes))


@dataclass(frozen=True)
class Config:
    version: int = 1
    repo_key: str | None = None
    workspace: WorkspacePolicy = field(default_factory=WorkspacePolicy)
    budgets: Budgets = field(default_factory=Budgets)
    guard: Guard = field(default_factory=Guard)
    engagement: Engagement = field(default_factory=Engagement)
    orchestrate: OrchestratePolicy = field(default_factory=OrchestratePolicy)
    store: StorePolicy = field(default_factory=StorePolicy)
    plan: PlanPolicy = field(default_factory=PlanPolicy)
    redaction: Redaction = field(default_factory=Redaction)
    surface: SurfacePolicy = field(default_factory=SurfacePolicy)
    session: SessionPolicy = field(default_factory=SessionPolicy)
    tests: TestsPolicy = field(default_factory=TestsPolicy)
    media: MediaPolicy = field(default_factory=MediaPolicy)
    intake: IntakePolicy = field(default_factory=IntakePolicy)
    picker: PickerPolicy = field(default_factory=PickerPolicy)
    decider: DeciderPolicy = field(default_factory=DeciderPolicy)
    jobs: JobsPolicy = field(default_factory=JobsPolicy)
    scopes: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # ws:<alias> routing targets: alias -> workspace path (absolute, or
    # relative to this workspace root). Committed in ctx.toml [aliases].
    aliases: dict[str, str] = field(default_factory=dict)
    deny_globs: tuple[str, ...] = BUILTIN_DENY_GLOBS


def _coerce_like(default: Any, value: Any) -> Any:
    """``value`` as the same TYPE as ``default``, or ``default`` if it cannot.

    ctx.toml is foreign input: a user hand-edits it, and TOML happily parses
    `max_inline_bytes = "lots"` as a perfectly valid string. Config declares
    a fail-open contract for malformed files (SPEC 15) and it only covered
    SYNTAX errors -- a well-formed file with a wrong-typed value flowed
    straight through to consumers, where it surfaced as an uncaught
    ValueError from `int()` or a TypeError from `n <= budget`. Three
    separate commands crashed that way, each looking like its own bug.

    Coercing at LOAD time means no consumer can meet an un-numeric number,
    which is one guard instead of one per arithmetic site.
    """
    if isinstance(default, bool):  # before int: bool IS an int
        return value if isinstance(value, bool) else default
    if isinstance(default, int):
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError):
            return default
    if isinstance(default, float):
        try:
            return float(value)
        except (TypeError, ValueError, OverflowError):
            return default
    if isinstance(default, str):
        return value if isinstance(value, str) else default
    if isinstance(default, tuple):
        return tuple(value) if isinstance(value, (list, tuple)) else default
    return value


def _str_tuple(value: Any) -> tuple[str, ...]:
    """A tuple of strings from a TOML value, or () if it is not a list.

    A bare `tuple(str(x) for x in value)` iterates whatever it is given: an
    int raises TypeError out of load_config, which every command calls, so a
    single typo in ctx.toml broke the entire tool rather than that one
    setting. A string would be worse than a crash -- it would iterate into
    per-character rules.
    """
    if isinstance(value, (list, tuple)):
        return tuple(str(x) for x in value)
    return ()


def _pick(data: dict[str, Any], cls: type, **overrides: Any) -> Any:
    names = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
    proto = cls()  # every config section is fully defaulted
    kwargs = {
        k: _coerce_like(getattr(proto, k), v)
        for k, v in data.items()
        if k in names
    }
    kwargs.update(overrides)
    return cls(**kwargs)


def load_config(
    workspace_root: Path | None,
    *,
    fallback_root: Path | None = None,
) -> Config:
    """Load ``ctx.toml`` from the workspace root; malformed files degrade to
    defaults rather than blocking the harness (fail-open, SPEC §15)."""
    if workspace_root is None:
        return Config(picker=resolve_picker(None, None), decider=resolve_decider(None, None),
                      jobs=_jobs_policy(None))
    path = workspace_root / CONFIG_FILENAME
    if not path.is_file() and fallback_root is not None:
        fallback_path = fallback_root / CONFIG_FILENAME
        if fallback_path.is_file():
            path = fallback_path
    if not path.is_file():
        return Config(picker=resolve_picker(None, workspace_root),
                      decider=resolve_decider(None, workspace_root),
                      jobs=_jobs_policy(None))
    # Lazy: tomllib costs ~4ms at import and the common hook-path case
    # (no ctx.toml present) returns above without ever needing it.
    import tomllib

    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return Config(picker=resolve_picker(None, workspace_root),
                      decider=resolve_decider(None, workspace_root),
                      jobs=_jobs_policy(None))

    scopes: dict[str, tuple[str, ...]] = {}
    for name, body in (raw.get("scopes") or {}).items():
        roots = body.get("roots") if isinstance(body, dict) else None
        if isinstance(roots, list):
            scopes[str(name)] = tuple(str(r) for r in roots)

    # A scalar section (e.g. `budgets = 5`) is not a dict -- `or {}` only catches
    # falsy/missing, so guard explicitly against a wrong-typed section too.
    budgets_raw = raw.get("budgets")
    budgets = _pick(budgets_raw if isinstance(budgets_raw, dict) else {}, Budgets)
    # Guard is hand-built (not _pick) so list keys coerce to tuples and bools
    # coerce honestly — and so Config models every key the hot-path guard reads.
    guard_raw = raw.get("guard")
    guard_raw = guard_raw if isinstance(guard_raw, dict) else {}
    gd = Guard()
    guard = Guard(
        mode=str(guard_raw.get("mode", gd.mode)),
        unknown_command=str(guard_raw.get("unknown_command", gd.unknown_command)),
        internal_error=str(guard_raw.get("internal_error", gd.internal_error)),
        steering=_coerce_like(gd.steering, guard_raw.get("steering", gd.steering)),
        # `bool()` on a non-bool is a SILENT reinterpretation, not a
        # coercion: `collapse = "no"` is truthy and turns the flag ON.
        collapse=_coerce_like(gd.collapse, guard_raw.get("collapse", gd.collapse)),
        speculative_native=_coerce_like(
            gd.speculative_native,
            guard_raw.get("speculative_native", gd.speculative_native),
        ),
        # _str_tuple, not a bare generator: `deny_commands = 42` iterated an
        # int and crashed load_config -- and load_config is on the path of
        # every command, so one typo in ctx.toml broke the whole tool.
        allow_commands=_str_tuple(guard_raw.get("allow_commands", ())),
        deny_commands=_str_tuple(guard_raw.get("deny_commands", ())),
        post_edit_diagnostics=_coerce_like(
            gd.post_edit_diagnostics,
            guard_raw.get("post_edit_diagnostics", gd.post_edit_diagnostics),
        ),
        read_diff_dedup=_coerce_like(
            gd.read_diff_dedup,
            guard_raw.get("read_diff_dedup", gd.read_diff_dedup),
        ),
        exploration_lsp=_coerce_like(
            gd.exploration_lsp,
            guard_raw.get("exploration_lsp", gd.exploration_lsp),
        ),
    )
    orchestrate = _pick(raw.get("orchestrate") or {}, OrchestratePolicy)
    store = _pick(raw.get("store") or {}, StorePolicy)
    plan = _pick(raw.get("plan") or {}, PlanPolicy)
    ws = _pick(raw.get("workspace") or {}, WorkspacePolicy)
    surface = _pick(raw.get("surface") or {}, SurfacePolicy)
    session_raw = raw.get("session")
    carry = session_raw.get("carry", "on") if isinstance(session_raw, dict) else "on"
    session = SessionPolicy(carry="on" if carry is True or _mode_word(carry) == "on" else "off")
    tests_raw = raw.get("tests")
    tests = _pick(tests_raw if isinstance(tests_raw, dict) else {}, TestsPolicy)
    intake_raw = raw.get("intake")
    intake = _pick(intake_raw if isinstance(intake_raw, dict) else {}, IntakePolicy)
    # The mode is a privacy control: trimmed and case-folded, and anything
    # that is not exactly advise/block/off (a typo, a wrong type, a section
    # that is not a table) means off. See IntakePolicy.
    raw_mode = intake_raw.get("mode", "advise") if isinstance(intake_raw, dict) else (
        "advise" if intake_raw is None else None)
    mode = raw_mode.strip().casefold() if isinstance(raw_mode, str) else "off"
    intake = IntakePolicy(mode=mode if mode in ("advise", "block", "off") else "off",
                          threshold_bytes=intake.threshold_bytes)

    picker = resolve_picker(raw.get("picker"), workspace_root)
    decider = resolve_decider(raw.get("decider"), workspace_root)
    jobs = _jobs_policy(raw.get("jobs"))

    eng_raw = raw.get("engagement") or {}
    ed = Engagement()
    engagement = Engagement(
        mode=str(eng_raw.get("mode", ed.mode)),
        activate_after_calls=_coerce_like(
            ed.activate_after_calls, eng_raw.get("activate_after_calls", ed.activate_after_calls)
        ),
        # The one list field that still iterated whatever TOML produced:
        # `lean_models = 42` raised TypeError out of load_config (on every
        # command's path), and `lean_models = "sonnet"` became six
        # single-letter models. A non-list keeps the shipped default rather
        # than emptying the setting, because "no lean models" changes routing.
        lean_models=(
            _str_tuple(eng_raw["lean_models"])
            if isinstance(eng_raw.get("lean_models"), (list, tuple))
            else ed.lean_models
        ),
        emission_nudge_tokens=_coerce_like(
            ed.emission_nudge_tokens,
            eng_raw.get("emission_nudge_tokens", ed.emission_nudge_tokens)
        ),
    )

    red_raw = raw.get("redaction") or {}
    # A non-list `patterns` (e.g. a bare string from a missing-brackets typo)
    # would be iterated character-by-character, silently disabling all secret
    # redaction. Fall back to the full default set unless it is a real list.
    red_patterns = red_raw.get("patterns", None)
    if not isinstance(red_patterns, list):
        red_patterns = list(Redaction().patterns)
    redaction = Redaction(
        # NOT bool(): a non-bool value there silently DISABLED redaction in
        # one direction and enabled it in the other, and this flag decides
        # whether secrets are stripped from model-visible output. Fail open
        # to the documented default instead.
        enabled=_coerce_like(True, red_raw.get("enabled", True)),
        patterns=tuple(str(p) for p in red_patterns),
    )

    aliases = {
        str(k): str(v)
        for k, v in (raw.get("aliases") or {}).items()
        if isinstance(v, str)
    }

    return Config(
        version=_coerce_like(1, raw.get("version", 1)),
        repo_key=raw.get("repo_key"),
        workspace=ws,
        budgets=budgets,
        guard=guard,
        engagement=engagement,
        orchestrate=orchestrate,
        store=store,
        plan=plan,
        redaction=redaction,
        surface=surface,
        session=session,
        tests=tests,
        media=_media_policy(raw.get("media")),
        intake=intake,
        picker=picker,
        decider=decider,
        jobs=jobs,
        scopes=scopes,
        aliases=aliases,
    )


def load_ctxignore(
    workspace_root: Path | None,
    *,
    fallback_root: Path | None = None,
) -> tuple[str, ...]:
    """Globs from ``.ctxignore`` merged with the built-in secret deny list."""
    patterns: list[str] = list(BUILTIN_DENY_GLOBS)
    path: Path | None = None
    if workspace_root is not None:
        cand = workspace_root / IGNORE_FILENAME
        if cand.is_file():
            path = cand
        elif fallback_root is not None:
            fb = fallback_root / IGNORE_FILENAME
            if fb.is_file():
                path = fb
    if path is not None:
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    patterns.append(line)
        except (OSError, UnicodeDecodeError):
            pass
    return tuple(dict.fromkeys(patterns))
