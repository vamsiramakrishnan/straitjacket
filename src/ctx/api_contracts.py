"""Cross-repo API contract extraction and matching (pure stdlib).

Discovers API providers and consumers across one or more repositories for five
contract families:

* ``http``    — FastAPI/Flask, Express/Hono, Go Gin/Echo/Chi/net/http, Rust Axum/Actix
                vs ``fetch``/``axios``/``requests``/``httpx``/``http.Get``/``client.*``
* ``grpc``    — ``.proto`` ``service``/``rpc`` definitions vs client stubs & full paths
* ``graphql`` — ``.graphql``/``.gql`` root ``Query``/``Mutation``/``Subscription`` fields
                vs query/mutation/subscription operation field selections
* ``topic``   — ``publish``/``produce``/``emit`` vs ``subscribe``/``consume``/``on``
* ``env``     — ``.env.example``/``.env.sample``/``.env.template`` keys & setters
                vs env reads (variable NAMES only — never reads raw ``.env`` or values)

Security & confinement invariants:
* Strictly honors ``ws.is_ignored``, ``ws.confine``, and ``ctx.secretpaths``.
* Skips symlinks escaping the repository root.
* Bounds scanned file count (<= 5,000 per repo) and file size (<= 512 KiB).
* Never reads raw ``.env`` files and never emits env var values anywhere.
* Never emits absolute filesystem paths in JSON or formatted output.
"""

from __future__ import annotations

import ast
import os
import re
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ctx import pathglob, safegit
from ctx.secretpaths import is_credential_file
from ctx.textutil import active_patterns, redact_strings, secret_marker, strip_control
from ctx.workspace import Workspace, WorkspaceError, resolve_workspace

SCHEMA = "ctx.api-contracts/v1"
ALL_KINDS: tuple[str, ...] = ("http", "grpc", "graphql", "topic", "env")

_MAX_FILES = 5000
_MAX_FILE_BYTES = 512 * 1024  # 512 KiB

_ENV_TEMPLATE_NAMES = frozenset({".env.example", ".env.sample", ".env.template"})
_BUILTIN_ENV_DENY = frozenset({".env", ".env.*", "**/.env", "**/.env.*"})

_JS_EXTS = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"})
_GQL_EXTS = frozenset({".graphql", ".gql"})
_SCANNABLE_EXTS = _JS_EXTS | _GQL_EXTS | frozenset({".py", ".go", ".rs", ".proto"})

_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
_HTTP_METHODS_LOWER = frozenset({"get", "post", "put", "patch", "delete"})

_TOPIC_PROVIDERS = frozenset({"publish", "produce", "emit"})
_TOPIC_CONSUMERS = frozenset({"subscribe", "consume", "on"})
_TOPIC_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")

_NON_RPC_METHODS = frozenset({
    "close",
    "connect",
    "channel",
    "get_channel",
    "getChannel",
    "wait_for_ready",
    "waitForReady",
    "makeUnaryRequest",
    "makeClientStreamRequest",
    "makeServerStreamRequest",
    "makeBidiStreamRequest",
    "make_unary_request",
    "with_interceptor",
    "with_origin",
    "from_shared",
    "into_inner",
    "clone",
    "ready",
    "new",
    "send_compressed",
    "accept_compressed",
    "max_decoding_message_size",
    "max_encoding_message_size",
})

_GQL_SKIP_WORDS = frozenset({
    "on",
    "fragment",
    "query",
    "mutation",
    "subscription",
    "true",
    "false",
    "null",
    "__typename",
    "return",
    "const",
    "let",
    "var",
    "if",
    "else",
    "for",
    "while",
    "function",
    "class",
    "def",
    "fn",
    "func",
    "type",
    "struct",
    "interface",
    "import",
    "export",
    "from",
})

_JS_ENV_SKIP_PROPS = frozenset({
    "toString",
    "valueOf",
    "hasOwnProperty",
    "constructor",
    "prototype",
    "keys",
    "values",
    "entries",
})

_STATUS_ORDER = ("cross_repo", "orphan_consumer", "orphan_provider", "matched")


# --------------------------------------------------------------- data shapes
@dataclass(frozen=True)
class ContractSite:
    """One provider or consumer site for a canonical API contract."""

    contract_id: str
    kind: str
    role: str  # "provider" | "consumer"
    repo: str
    rel: str
    line: int
    raw: str


@dataclass(frozen=True)
class ContractMatch:
    """Matched providers and consumers sharing a canonical ``contract_id``."""

    contract_id: str
    kind: str
    providers: tuple[ContractSite, ...]
    consumers: tuple[ContractSite, ...]
    status: str  # "cross_repo" | "matched" | "orphan_provider" | "orphan_consumer"


# ----------------------------------------------------------- secret redaction
_HTTP_SCHEME_RE = re.compile(r"^(?:https?|wss?)://[^/?#]+(.*)", re.IGNORECASE)
_REDACTED_URL_CRED_RE = re.compile(
    r"^\[ctx:redacted:url-credentials:[0-9a-f]+\][^/?#]+(.*)"
)
_SLACK_HOOK_URL_RE = re.compile(
    r"(?i:https?://hooks\.slack\.com)/services/T[A-Z0-9]{8,}/B[A-Z0-9]{8,}/[A-Za-z0-9_-]{16,}"
)
_SLACK_HOOK_PATH_RE = re.compile(
    r"/services/T[A-Z0-9]{8,}/B[A-Z0-9]{8,}/[A-Za-z0-9_-]{16,}"
)
# Token patterns anchored with non-alphanumeric lookbehind rather than `\b` so
# tokens embedded after `_` (e.g. `token_ghp_...`, `key_sk_live_...`) are also
# redacted before forming `contract_id` or `raw`.
_EMBEDDED_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "github-token",
        re.compile(
            r"(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{60,})"
        ),
    ),
    (
        "stripe-key",
        re.compile(r"(?<![A-Za-z0-9])[sr]k_(?:live|test)_[A-Za-z0-9]{16,}"),
    ),
    (
        "anthropic-key",
        re.compile(r"(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9_-]{16,}"),
    ),
    (
        "aws-access-key",
        re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}(?![0-9A-Z])"),
    ),
    (
        "slack-token",
        re.compile(r"(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9-]{10,}"),
    ),
    (
        "gitlab-token",
        re.compile(r"(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{20,}"),
    ),
    (
        "sendgrid-key",
        re.compile(r"(?<![A-Za-z0-9])SG\.[A-Za-z0-9_-]{20,1024}\.[A-Za-z0-9_-]{20,1024}"),
    ),
    (
        "npm-token",
        re.compile(r"(?<![A-Za-z0-9])npm_[A-Za-z0-9]{36}"),
    ),
    (
        "huggingface-token",
        re.compile(r"(?<![A-Za-z0-9])hf_[A-Za-z0-9]{30,}"),
    ),
    (
        "google-api-key",
        re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{35}"),
    ),
    (
        "jwt",
        re.compile(
            r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{20,1024}\.[A-Za-z0-9_-]{10,1024}\.[A-Za-z0-9_-]{10,1024}"
        ),
    ),
    (
        "generic-api-token",
        re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}"),
    ),
)


def _scrub_text(text: str, policy: Any = None) -> str:
    """Redact secrets from contract text using ``policy`` (or all patterns when
    ``policy`` is ``None``), including Slack webhook URLs/paths and tokens
    embedded after ``_``."""
    if not text:
        return text
    active_names = {name for name, _ in active_patterns(policy)}
    if not active_names:
        return strip_control(text)
    out = strip_control(text)
    if "slack-token" in active_names:
        out = _SLACK_HOOK_URL_RE.sub(
            lambda m: secret_marker("slack-token", m.group(0)), out
        )
    out = redact_strings(out, policy)
    if "slack-token" in active_names:
        out = _SLACK_HOOK_PATH_RE.sub(
            lambda m: f"/services/{secret_marker('slack-token', m.group(0))}", out
        )
    for name, rx in _EMBEDDED_TOKEN_PATTERNS:
        if name in active_names:
            out = rx.sub(lambda m, _name=name: secret_marker(_name, m.group(0)), out)
    return out


def _scrub_site(site: ContractSite, policy: Any = None) -> ContractSite:
    cid = _scrub_text(site.contract_id, policy)
    raw = _scrub_text(site.raw, policy)
    if cid == site.contract_id and raw == site.raw:
        return site
    return ContractSite(
        contract_id=cid,
        kind=site.kind,
        role=site.role,
        repo=site.repo,
        rel=site.rel,
        line=site.line,
        raw=raw,
    )


def _scrub_payload(value: Any, policy: Any = None) -> Any:
    if isinstance(value, str):
        return _scrub_text(value, policy)
    if isinstance(value, dict):
        return {k: _scrub_payload(v, policy) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_payload(v, policy) for v in value]
    if isinstance(value, tuple):
        return [_scrub_payload(v, policy) for v in value]
    return value


# ----------------------------------------------------------- canonicalization
def normalize_http_method(method: str) -> str:
    """Normalize an HTTP method to uppercase ``GET|POST|PUT|PATCH|DELETE|ANY``."""
    m = (method or "").strip().upper()
    if not m or m in ("ALL", "*", "ANY"):
        return "ANY"
    if m in _HTTP_METHODS:
        return m
    return "ANY"


def normalize_http_path(raw: str, *, redaction: Any = None) -> str | None:
    """Canonicalize an HTTP route or URL path.

    Redacts secrets (including full webhook URLs and embedded tokens) before
    stripping scheme/authority, leading template base URLs (``${BASE}/...`` or
    ``{base}/...``), query strings, fragments, and trailing slashes (keeping
    ``/``), and normalizes ``:id``, ``<id>``, ``<int:id>``, ``{id}``, ``${id}``
    path parameters to ``{param}``.
    """
    s = (raw or "").strip()
    if not s:
        return None

    had_scheme = bool(_HTTP_SCHEME_RE.match(s))
    s = _scrub_text(s, redaction)

    # Strip scheme + authority (e.g. https://api.example.com:8443/v1/users).
    m = _HTTP_SCHEME_RE.match(s)
    if m:
        s = m.group(1) or "/"
    else:
        m_cred = _REDACTED_URL_CRED_RE.match(s)
        if m_cred:
            s = m_cred.group(1) or "/"
        elif had_scheme and s.startswith("[ctx:redacted:"):
            # Entire URL (e.g. Slack webhook) was replaced by a redaction
            # marker before host stripping; keep a leading-slash path.
            s = "/" + s
        elif not s.startswith("/"):
            # Strip leading base-URL placeholder like `${API_URL}/v1/users` or `{base}/v1/users`.
            lead = re.match(r"^(?:\$\{[^}]+\}|\{[^{}/]*\})(/.*)", s)
            if lead:
                s = lead.group(1)
            else:
                return None

    # Strip fragment and query string.
    s = s.split("#", 1)[0].split("?", 1)[0]
    if not s or any(ch.isspace() for ch in s):
        return None

    # Normalize path parameters to `{param}`.
    # 1. JS template interpolations `${...}` (may contain dots/parens).
    s = re.sub(r"\$\{[^}]+\}", "{param}", s)
    # 2. Flask/Werkzeug `<id>`, `<int:id>`, `<uuid:user_id>`, `<path:rest>`.
    s = re.sub(r"<[^>/]+>", "{param}", s)
    # 3. FastAPI/Axum/Chi/Echo/Go1.22 `{id}`, `{id:\d+}`, `{*path}`, `{}`.
    s = re.sub(r"\{[^{}/]*\}", "{param}", s)
    # 4. Express/Gin/Hono/Actix `:id`, `:user_id?`, `*filepath` path segments.
    s = re.sub(r"(?<=/)[:*][A-Za-z_][A-Za-z0-9_]*\??(?=/|$)", "{param}", s)
    # 5. Printf placeholders `%s`, `%d`, `%v` as full path segments.
    s = re.sub(r"(?<=/)%[sdvq](?=/|$)", "{param}", s)

    # Collapse repeated slashes and trim trailing slash (keep `/`).
    s = re.sub(r"/{2,}", "/", s)
    if len(s) > 1 and s.endswith("/"):
        s = s.rstrip("/") or "/"
    if not s.startswith("/"):
        return None
    return s


def http_contract_id(method: str, path: str) -> str:
    return f"http::{normalize_http_method(method)}::{path}"


def grpc_contract_id(service: str, method: str) -> str:
    return f"grpc::{service}.{method}"


def graphql_contract_id(root_type: str, field_name: str) -> str:
    return f"graphql::{root_type}.{field_name}"


def topic_contract_id(name: str) -> str:
    return f"topic::{name}"


def env_contract_id(key: str) -> str:
    return f"env::{key}"


def _to_pascal_case(name: str) -> str:
    """Convert snake_case or lowerCamelCase gRPC stub method names to PascalCase."""
    if not name:
        return name
    if "_" in name:
        parts = [p for p in name.split("_") if p]
        return "".join(p[0].upper() + p[1:] for p in parts)
    return name[0].upper() + name[1:]


def _is_valid_topic_name(name: str) -> bool:
    s = name.strip()
    return bool(s) and not s.startswith("/") and bool(_TOPIC_NAME_RE.match(s))


# ----------------------------------------------------------- security & walk
def _is_env_template(rel: str) -> bool:
    name = rel.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name in _ENV_TEMPLATE_NAMES


def _is_env_template_allowed(ws: Workspace, rel: str) -> bool:
    """Permit ONLY `.env.example`/`.env.sample`/`.env.template` unless excluded
    by credential checks, an ignored ancestor directory, or a non-builtin ignore
    rule (e.g. an explicit `.ctxignore` rule)."""
    norm = rel.replace("\\", "/").removeprefix("./")
    if not _is_env_template(norm):
        return False
    if is_credential_file(norm):
        return False
    parts = norm.split("/")
    for i in range(1, len(parts)):
        parent = "/".join(parts[:i])
        if ws.is_ignored(parent):
            return False
    # Check every ignore glob EXCEPT the four built-in `.env` patterns.
    for glob in ws.ignore_globs:
        if glob in _BUILTIN_ENV_DENY:
            continue
        if pathglob.matches(norm, glob):
            return False
        if glob.endswith("/**") and pathglob.matches(norm, glob[: -len("/**")]):
            return False
    return True


def _is_scannable_rel(rel: str) -> bool:
    if _is_env_template(rel):
        return True
    suffix = Path(rel).suffix.lower()
    return suffix in _SCANNABLE_EXTS


def _raw_repo_candidates(ws: Workspace) -> tuple[list[str], str | None]:
    """Enumerate candidate relative paths respecting `.gitignore` when git is
    available, without prematurely hiding `.env.example`/`.sample`/`.template`.

    Returns ``(rels, degraded)``. ``degraded`` is None unless git was expected
    (a git workspace that respects .gitignore) but refused or failed, in which
    case it names why (a ``safegit`` refusal reason, or ``git_failed`` for a
    nonzero exit) and the listing came from a directory walk instead."""
    rels: list[str] = []
    degraded: str | None = None
    follow = ws.config.workspace.follow_symlinks
    if ws.git is not None and ws.config.workspace.respect_gitignore:
        out = safegit.run(ws.root, "ls-files", "--cached", "--others", "--exclude-standard", "-z", timeout=30)
        if isinstance(out, safegit.Refusal) or out.returncode != 0:
            degraded = out.reason if isinstance(out, safegit.Refusal) else "git_failed"
        else:
            for name in out.stdout.decode("utf-8", "replace").split("\0"):
                if not name:
                    continue
                entry = ws.root / name
                if not follow and entry.is_symlink():
                    continue
                if entry.is_file():
                    rels.append(Path(name).as_posix())
            return sorted(set(rels)), None

    for dirpath, dirnames, filenames in os.walk(ws.root):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d != ".git" and not ws.is_ignored(ws.relativize_as_asked(Path(dirpath) / d))
        )
        for fn in filenames:
            full = Path(dirpath) / fn
            if full.is_symlink() and not follow:
                continue
            rel = ws.rel_if_inside(full)
            if rel is not None:
                rels.append(rel)
    return sorted(set(rels)), degraded


def _iter_repo_files(
    ws: Workspace,
    *,
    max_files: int = _MAX_FILES,
    max_file_bytes: int = _MAX_FILE_BYTES,
) -> tuple[list[tuple[str, Path]], bool, str | None]:
    """Return bounded, confined, secret-safe ``(rel, resolved_path)`` pairs,
    whether the file cap was hit, and the named reason the git listing degraded
    to a directory walk (None when it did not)."""
    root_resolved = ws.root.resolve()
    follow = ws.config.workspace.follow_symlinks
    kept: list[tuple[str, Path]] = []
    capped = False

    candidates, degraded = _raw_repo_candidates(ws)
    for rel in candidates:
        if not _is_scannable_rel(rel):
            continue
        if is_credential_file(rel):
            continue
        is_tmpl = _is_env_template(rel)
        if is_tmpl:
            if not _is_env_template_allowed(ws, rel):
                continue
        elif ws.is_ignored(rel):
            continue

        raw_path = ws.root / rel
        if raw_path.is_symlink() and not follow:
            continue
        try:
            resolved = ws.confine(rel, must_exist=True)
        except (WorkspaceError, OSError):
            continue
        # Defense-in-depth: never read a symlink resolving outside root even if
        # allow_outside_root is enabled in config.
        if not resolved.is_relative_to(root_resolved):
            continue
        resolved_rel = ws.relativize(resolved)
        if is_credential_file(resolved_rel):
            continue
        if _is_env_template(resolved_rel):
            if not _is_env_template_allowed(ws, resolved_rel):
                continue
        elif ws.is_ignored(resolved_rel):
            continue

        try:
            st = resolved.stat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_file_bytes:
            continue

        if len(kept) >= max_files:
            capped = True
            break
        kept.append((rel, resolved))

    return kept, capped, degraded


def _read_text_safe(path: Path, *, max_bytes: int = _MAX_FILE_BYTES) -> str | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) > max_bytes or b"\x00" in data[:8192]:
        return None
    return data.decode("utf-8", errors="replace")


# ----------------------------------------------------------- lexical helpers
def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _strip_c_comments(text: str, *, allow_single_quote: bool = True, allow_backtick: bool = True) -> str:
    """Replace ``//...`` and ``/*...*/`` comments with spaces while preserving
    string literals (so ``https://...`` stays intact) and exact line numbers."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        # Double-quoted string
        if ch == '"':
            j = i + 1
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == '"':
                    j += 1
                    break
                j += 1
            out.append(text[i:j])
            i = j
            continue
        # Single-quoted string (disabled for Rust lifetimes like `'a`)
        if allow_single_quote and ch == "'":
            j = i + 1
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == "'":
                    j += 1
                    break
                j += 1
            out.append(text[i:j])
            i = j
            continue
        # Backtick template / raw string (JS/TS, Go)
        if allow_backtick and ch == "`":
            j = i + 1
            while j < n:
                if allow_single_quote and text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == "`":
                    j += 1
                    break
                j += 1
            out.append(text[i:j])
            i = j
            continue
        # Line comment //
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            j = text.find("\n", i + 2)
            if j == -1:
                out.append(" " * (n - i))
                break
            out.append(" " * (j - i))
            i = j
            continue
        # Block comment /* ... */
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            if end == -1:
                seg = text[i:]
                out.append("".join("\n" if c == "\n" else " " for c in seg))
                break
            seg = text[i : end + 2]
            out.append("".join("\n" if c == "\n" else " " for c in seg))
            i = end + 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_hash_comments(text: str) -> str:
    """Replace ``#...`` GraphQL comments with spaces, preserving strings and lines."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i : i + 3] == '"""':
            end = text.find('"""', i + 3)
            if end == -1:
                out.append(text[i:])
                break
            out.append(text[i : end + 3])
            i = end + 3
            continue
        if text[i] == '"':
            j = i + 1
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == '"':
                    j += 1
                    break
                j += 1
            out.append(text[i:j])
            i = j
            continue
        if text[i] == "#":
            j = text.find("\n", i + 1)
            if j == -1:
                out.append(" " * (n - i))
                break
            out.append(" " * (j - i))
            i = j
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _extract_balanced_parens(text: str, open_idx: int, *, limit: int = 800) -> str:
    """Return substring inside balanced ``(...)`` starting at ``open_idx``."""
    n = min(len(text), open_idx + limit)
    depth = 0
    i = open_idx
    quote: str | None = None
    while i < n:
        ch = text[i]
        if quote:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'", "`"):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1 : i]
        i += 1
    return text[open_idx + 1 : n]


def _iter_string_literals(
    text: str,
    *,
    allow_single: bool = True,
    allow_backtick: bool = True,
) -> list[tuple[str, int]]:
    """Extract ``(literal_content, start_line)`` for strings/templates in code."""
    results: list[tuple[str, int]] = []
    i = 0
    n = len(text)
    line = 1
    while i < n:
        ch = text[i]
        if ch == "\n":
            line += 1
            i += 1
            continue
        if ch == '"' or (allow_single and ch == "'") or (allow_backtick and ch == "`"):
            start_line = line
            quote = ch
            j = i + 1
            buf: list[str] = []
            while j < n:
                c = text[j]
                if c == "\n":
                    line += 1
                if c == "\\" and quote != "`" and j + 1 < n:
                    if text[j + 1] == "\n":
                        line += 1
                    buf.append(text[j + 1])
                    j += 2
                    continue
                if c == quote:
                    j += 1
                    break
                buf.append(c)
                j += 1
            results.append(("".join(buf), start_line))
            i = j
            continue
        i += 1
    return results


# ----------------------------------------------------------- env templates
def _extract_env_template(repo: str, rel: str, text: str) -> list[ContractSite]:
    """Extract env var KEY names ONLY from `.env.example`/`.sample`/`.template`."""
    sites: list[ContractSite] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        m = _ENV_LINE_RE.match(line)
        if not m:
            continue
        key = m.group(1)
        # Never store or emit the right-hand side value.
        sites.append(
            ContractSite(
                contract_id=env_contract_id(key),
                kind="env",
                role="provider",
                repo=repo,
                rel=rel,
                line=lineno,
                raw=key,
            )
        )
    return sites


# ----------------------------------------------------------- proto (gRPC)
_PROTO_SERVICE_RE = re.compile(r"\bservice\s+([A-Za-z_]\w*)\s*\{")
_PROTO_RPC_RE = re.compile(r"\brpc\s+([A-Za-z_]\w*)\s*\(")


def _extract_proto(repo: str, rel: str, text: str) -> list[ContractSite]:
    clean = _strip_c_comments(text, allow_single_quote=True, allow_backtick=False)
    sites: list[ContractSite] = []
    for m in _PROTO_SERVICE_RE.finditer(clean):
        service = m.group(1)
        # Find matching closing brace for this service block.
        depth = 1
        i = m.end()
        n = len(clean)
        while i < n and depth > 0:
            if clean[i] == "{":
                depth += 1
            elif clean[i] == "}":
                depth -= 1
            i += 1
        body = clean[m.end() : i - 1 if depth == 0 else n]
        body_start = m.end()
        for rm in _PROTO_RPC_RE.finditer(body):
            method = rm.group(1)
            line = _line_of(clean, body_start + rm.start())
            sites.append(
                ContractSite(
                    contract_id=grpc_contract_id(service, method),
                    kind="grpc",
                    role="provider",
                    repo=repo,
                    rel=rel,
                    line=line,
                    raw=f"service {service} / rpc {method}",
                )
            )
    return sites


# ----------------------------------------------------------- GraphQL
_GQL_ROOT_TYPE_RE = re.compile(
    r"\b(?:extend\s+)?type\s+(Query|Mutation|Subscription)\b[^{}]{0,512}\{"
)
_GQL_OP_RE = re.compile(
    r"\b(query|mutation|subscription)\b"
    r"(?:\s+[A-Za-z_]\w*)?"
    r"(?:\s*\([^)]{0,512}\))?"
    r"(?:\s*@[A-Za-z_]\w*(?:\s*\([^)]{0,256}\))?){0,16}"
    r"\s*\{"
)
_IDENT_RE = re.compile(r"[A-Za-z_]\w*")


def _skip_gql_string(text: str, i: int) -> int:
    n = len(text)
    if text[i : i + 3] == '"""':
        end = text.find('"""', i + 3)
        return n if end == -1 else end + 3
    j = i + 1
    while j < n:
        if text[j] == "\\" and j + 1 < n:
            j += 2
            continue
        if text[j] == '"':
            return j + 1
        j += 1
    return n


def _skip_balanced(text: str, i: int, open_ch: str, close_ch: str) -> int:
    n = len(text)
    depth = 1
    j = i + 1
    while j < n and depth > 0:
        c = text[j]
        if c == '"':
            j = _skip_gql_string(text, j)
            continue
        if c == open_ch:
            depth += 1
        elif c == close_ch:
            depth -= 1
        j += 1
    return j


def _extract_graphql_schema_providers(repo: str, rel: str, text: str) -> list[ContractSite]:
    if "{" not in text:
        return []
    clean = _strip_hash_comments(text)
    sites: list[ContractSite] = []
    n = len(clean)
    for m in _GQL_ROOT_TYPE_RE.finditer(clean):
        root_type = m.group(1)
        i = m.end()
        brace_depth = 1
        while i < n and brace_depth > 0:
            ch = clean[i]
            if ch == '"':
                i = _skip_gql_string(clean, i)
                continue
            if ch == "{":
                brace_depth += 1
                i += 1
                continue
            if ch == "}":
                brace_depth -= 1
                i += 1
                continue
            if ch == "(":
                i = _skip_balanced(clean, i, "(", ")")
                continue
            if ch == "@":
                i += 1
                dm = _IDENT_RE.match(clean, i)
                if dm:
                    i = dm.end()
                continue
            if brace_depth == 1 and (ch.isalpha() or ch == "_"):
                im = _IDENT_RE.match(clean, i)
                assert im is not None
                ident = im.group(0)
                start_pos = i
                j = im.end()
                while j < n and clean[j].isspace():
                    j += 1
                if j < n and clean[j] == "(":
                    j = _skip_balanced(clean, j, "(", ")")
                    while j < n and clean[j].isspace():
                        j += 1
                if j < n and clean[j] == ":":
                    line = _line_of(clean, start_pos)
                    sites.append(
                        ContractSite(
                            contract_id=graphql_contract_id(root_type, ident),
                            kind="graphql",
                            role="provider",
                            repo=repo,
                            rel=rel,
                            line=line,
                            raw=f"type {root_type} {{ {ident} }}",
                        )
                    )
                    i = j + 1
                    continue
                i = im.end()
                continue
            i += 1
    return sites


def _extract_graphql_operations(
    repo: str,
    rel: str,
    text: str,
    *,
    base_line: int = 1,
) -> list[ContractSite]:
    """Extract top-level root field selections from GraphQL operations."""
    if "{" not in text:
        return []
    low = text.lower()
    if "query" not in low and "mutation" not in low and "subscription" not in low:
        return []
    clean = _strip_hash_comments(text)
    sites: list[ContractSite] = []
    n = len(clean)
    for m in _GQL_OP_RE.finditer(clean):
        # Guard against `type Query { ... }` or `foo.query { ... }`.
        prefix_start = max(0, m.start() - 12)
        prefix = clean[prefix_start : m.start()]
        if re.search(r"(?:\.|type\s+|interface\s+)$", prefix):
            continue
        op_kw = m.group(1)
        root_type = op_kw.capitalize()
        i = m.end()
        brace_depth = 1
        while i < n and brace_depth > 0:
            ch = clean[i]
            if ch == '"':
                i = _skip_gql_string(clean, i)
                continue
            if ch == "{":
                brace_depth += 1
                i += 1
                continue
            if ch == "}":
                brace_depth -= 1
                i += 1
                continue
            if ch == "(":
                i = _skip_balanced(clean, i, "(", ")")
                continue
            if ch == "@":
                i += 1
                dm = _IDENT_RE.match(clean, i)
                if dm:
                    i = dm.end()
                while i < n and clean[i].isspace():
                    i += 1
                if i < n and clean[i] == "(":
                    i = _skip_balanced(clean, i, "(", ")")
                continue
            if clean[i : i + 3] == "...":
                i += 3
                while i < n and clean[i].isspace():
                    i += 1
                fm = _IDENT_RE.match(clean, i)
                if fm:
                    if fm.group(0) == "on":
                        i = fm.end()
                        while i < n and clean[i].isspace():
                            i += 1
                        tm = _IDENT_RE.match(clean, i)
                        if tm:
                            i = tm.end()
                    else:
                        i = fm.end()
                continue
            if brace_depth == 1 and (ch.isalpha() or ch == "_"):
                im = _IDENT_RE.match(clean, i)
                assert im is not None
                ident = im.group(0)
                field_pos = i
                j = im.end()
                while j < n and clean[j].isspace():
                    j += 1
                # Handle GraphQL alias `aliasName: realField`.
                if j < n and clean[j] == ":":
                    j += 1
                    while j < n and clean[j].isspace():
                        j += 1
                    rm = _IDENT_RE.match(clean, j)
                    if rm:
                        ident = rm.group(0)
                        field_pos = rm.start()
                        j = rm.end()
                if ident not in _GQL_SKIP_WORDS and not ident.startswith("__"):
                    line = base_line + clean.count("\n", 0, field_pos)
                    sites.append(
                        ContractSite(
                            contract_id=graphql_contract_id(root_type, ident),
                            kind="graphql",
                            role="consumer",
                            repo=repo,
                            rel=rel,
                            line=line,
                            raw=f"{op_kw} {{ {ident} }}",
                        )
                    )
                i = j
                continue
            i += 1
    return sites


# ----------------------------------------------------------- gRPC path strings
# Matches `/pkg.ServiceName/MethodName` or `/FooService/MethodName` inside quotes.
_GRPC_FULL_PATH_RE = re.compile(
    r"""(?P<q>['"`])/(?:[a-z][\w.]*\.)?(?P<svc>[A-Z][A-Za-z0-9_]*)/(?P<meth>[A-Z][A-Za-z0-9_]*)(?P=q)"""
)


def _extract_grpc_full_paths(repo: str, rel: str, text: str) -> list[ContractSite]:
    sites: list[ContractSite] = []
    for m in _GRPC_FULL_PATH_RE.finditer(text):
        full_raw = m.group(0)[1:-1]
        svc = m.group("svc")
        meth = m.group("meth")
        # Require either a package dot (`/pkg.Service/Method`) or `Service` suffix
        # so PascalCase HTTP routes cannot collide.
        if "." not in full_raw and not svc.endswith("Service"):
            continue
        sites.append(
            ContractSite(
                contract_id=grpc_contract_id(svc, meth),
                kind="grpc",
                role="consumer",
                repo=repo,
                rel=rel,
                line=_line_of(text, m.start()),
                raw=full_raw,
            )
        )
    return sites


# ----------------------------------------------------------- Python (AST)
def _py_str_const(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _py_url_expr(node: ast.expr | None) -> str | None:
    """Extract a URL/route string from a Python literal, f-string, `.format()`, or `+`."""
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for v in node.values:
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                parts.append(v.value)
            else:
                parts.append("{param}")
        return "".join(parts)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr == "format":
            base = _py_str_const(node.func.value)
            if base is not None:
                return base
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _py_url_expr(node.left)
        right = _py_url_expr(node.right)
        if left is not None and right is not None:
            return left + right
        if left is not None and "/" in left:
            return left + "{param}"
        if right is not None and "/" in right:
            return "{param}" + right
    return None


def _py_kwarg(call: ast.Call, *names: str) -> ast.expr | None:
    for kw in call.keywords:
        if kw.arg in names:
            return kw.value
    return None


def _py_attr_tail(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _py_dotted(node: ast.expr) -> str:
    parts: list[str] = []
    cur: ast.expr = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
    else:
        return ""
    return ".".join(reversed(parts))


def _py_is_environ(node: ast.expr) -> bool:
    dotted = _py_dotted(node)
    return dotted in ("os.environ", "environ")


def _py_stub_service_from_call(call: ast.Call) -> str | None:
    tail = _py_attr_tail(call.func)
    if tail.endswith("Stub") and len(tail) > 4 and tail[0].isupper():
        return tail[:-4]
    return None


def _py_stub_service_from_ann(ann: ast.expr | None) -> str | None:
    if ann is None:
        return None
    tail = _py_attr_tail(ann)
    if tail.endswith("Stub") and len(tail) > 4 and tail[0].isupper():
        return tail[:-4]
    return None


_PY_FAST_HTTP_RE = re.compile(
    r"\.(?:get|post|put|patch|delete|route|api_route|request)\s*\(", re.IGNORECASE
)
_PY_FAST_GRPC_RE = re.compile(r"Stub\b|\b(?:unary|stream)_(?:unary|stream)\b")
_PY_FAST_GQL_RE = re.compile(r"\b(?:query|mutation|subscription)\b", re.IGNORECASE)
_PY_FAST_TOPIC_RE = re.compile(
    r"\b(?:publish|produce|emit|subscribe|consume|on)\s*\(", re.IGNORECASE
)
_PY_FAST_ENV_RE = re.compile(r"\b(?:environ|getenv|putenv)\b")


def _py_has_candidate(source: str, kinds: frozenset[str]) -> bool:
    if "env" in kinds and _PY_FAST_ENV_RE.search(source):
        return True
    if "http" in kinds and _PY_FAST_HTTP_RE.search(source):
        return True
    if "topic" in kinds and _PY_FAST_TOPIC_RE.search(source):
        return True
    if "grpc" in kinds and _PY_FAST_GRPC_RE.search(source):
        return True
    if "graphql" in kinds and "{" in source and _PY_FAST_GQL_RE.search(source):
        return True
    return False


def _extract_python(
    repo: str,
    rel: str,
    source: str,
    kinds: frozenset[str],
    *,
    redaction: Any = None,
) -> list[ContractSite]:
    if not _py_has_candidate(source, kinds):
        return []
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []

    sites: list[ContractSite] = []
    router_prefixes: dict[str, str] = {}
    grpc_stubs: dict[str, str] = {}
    decorator_call_ids: set[int] = set()

    # Pass 1: collect router/blueprint prefixes and gRPC stub variable bindings.
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call):
                    decorator_call_ids.add(id(dec))
            for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                svc = _py_stub_service_from_ann(arg.annotation)
                if svc:
                    grpc_stubs[arg.arg] = svc
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            tail = _py_attr_tail(node.value.func)
            if tail in ("APIRouter", "Blueprint"):
                pref_expr = _py_kwarg(node.value, "prefix", "url_prefix")
                pref = _py_str_const(pref_expr)
                if pref:
                    for tgt in node.targets:
                        name = _py_dotted(tgt)
                        if name:
                            router_prefixes[name] = pref.rstrip("/")
            svc = _py_stub_service_from_call(node.value)
            if svc:
                for tgt in node.targets:
                    name = _py_dotted(tgt)
                    if name:
                        grpc_stubs[name] = svc
                        if "." in name:
                            grpc_stubs[name.rsplit(".", 1)[-1]] = svc
        elif isinstance(node, ast.AnnAssign):
            name = _py_dotted(node.target)
            svc = _py_stub_service_from_ann(node.annotation)
            if not svc and isinstance(node.value, ast.Call):
                svc = _py_stub_service_from_call(node.value)
            if svc and name:
                grpc_stubs[name] = svc

    # Pass 2: extract contracts across AST nodes.
    for node in ast.walk(tree):
        # HTTP providers via decorators (@app.get, @router.post, @app.route, ...).
        if "http" in kinds and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
                    continue
                attr = dec.func.attr.lower()
                recv = _py_dotted(dec.func.value)
                prefix = router_prefixes.get(recv, "")
                if attr in _HTTP_METHODS_LOWER:
                    raw_path = _py_url_expr(dec.args[0] if dec.args else _py_kwarg(dec, "path", "rule"))
                    if raw_path is None:
                        continue
                    full = f"{prefix}{raw_path}" if (prefix and raw_path.startswith("/")) else raw_path
                    norm = normalize_http_path(full, redaction=redaction)
                    if norm:
                        safe_full = _scrub_text(full, redaction)
                        safe_raw = (
                            safe_full
                            if safe_full != strip_control(full)
                            else _scrub_text(raw_path, redaction)
                        )
                        sites.append(
                            ContractSite(
                                contract_id=http_contract_id(attr, norm),
                                kind="http",
                                role="provider",
                                repo=repo,
                                rel=rel,
                                line=int(dec.lineno),
                                raw=f"@{recv or 'app'}.{attr}({safe_raw!r})",
                            )
                        )
                elif attr in ("route", "api_route"):
                    raw_path = _py_url_expr(dec.args[0] if dec.args else _py_kwarg(dec, "rule", "path"))
                    if raw_path is None:
                        continue
                    full = f"{prefix}{raw_path}" if (prefix and raw_path.startswith("/")) else raw_path
                    norm = normalize_http_path(full, redaction=redaction)
                    if not norm:
                        continue
                    safe_full = _scrub_text(full, redaction)
                    safe_raw = (
                        safe_full
                        if safe_full != strip_control(full)
                        else _scrub_text(raw_path, redaction)
                    )
                    methods_expr = _py_kwarg(dec, "methods")
                    methods: list[str] = []
                    if isinstance(methods_expr, (ast.List, ast.Tuple, ast.Set)):
                        for elt in methods_expr.elts:
                            ms = _py_str_const(elt)
                            if ms:
                                methods.append(normalize_http_method(ms))
                    if not methods:
                        methods = ["GET"]
                    for mth in methods:
                        sites.append(
                            ContractSite(
                                contract_id=http_contract_id(mth, norm),
                                kind="http",
                                role="provider",
                                repo=repo,
                                rel=rel,
                                line=int(dec.lineno),
                                raw=f"@{recv or 'app'}.{attr}({safe_raw!r})",
                            )
                        )

        # Env providers & consumers via subscript (`os.environ["K"] = ...` vs `os.environ["K"]`).
        if "env" in kinds and isinstance(node, ast.Subscript) and _py_is_environ(node.value):
            key = _py_str_const(node.slice)
            if key and _ENV_KEY_RE.match(key):
                if isinstance(node.ctx, ast.Store):
                    sites.append(
                        ContractSite(
                            contract_id=env_contract_id(key),
                            kind="env",
                            role="provider",
                            repo=repo,
                            rel=rel,
                            line=int(node.lineno),
                            raw=f'os.environ["{key}"] = ...',
                        )
                    )
                elif isinstance(node.ctx, ast.Load):
                    sites.append(
                        ContractSite(
                            contract_id=env_contract_id(key),
                            kind="env",
                            role="consumer",
                            repo=repo,
                            rel=rel,
                            line=int(node.lineno),
                            raw=f'os.environ["{key}"]',
                        )
                    )

        # GraphQL operations inside Python string constants.
        if "graphql" in kinds and isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value
            if "{" in val and any(k in val for k in ("query", "mutation", "subscription")):
                sites.extend(
                    _extract_graphql_operations(
                        repo, rel, val, base_line=int(getattr(node, "lineno", 1))
                    )
                )

        if not isinstance(node, ast.Call):
            continue

        # Env calls: `os.environ.get("K")`, `os.getenv("K")`, `os.putenv("K", ...)`
        if "env" in kinds:
            if isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                dotted = _py_dotted(node.func)
                if attr == "get" and _py_is_environ(node.func.value):
                    key = _py_str_const(node.args[0] if node.args else _py_kwarg(node, "key"))
                    if key and _ENV_KEY_RE.match(key):
                        sites.append(
                            ContractSite(
                                contract_id=env_contract_id(key),
                                kind="env",
                                role="consumer",
                                repo=repo,
                                rel=rel,
                                line=int(node.lineno),
                                raw=f'os.environ.get("{key}")',
                            )
                        )
                elif dotted == "os.getenv":
                    key = _py_str_const(node.args[0] if node.args else _py_kwarg(node, "key"))
                    if key and _ENV_KEY_RE.match(key):
                        sites.append(
                            ContractSite(
                                contract_id=env_contract_id(key),
                                kind="env",
                                role="consumer",
                                repo=repo,
                                rel=rel,
                                line=int(node.lineno),
                                raw=f'os.getenv("{key}")',
                            )
                        )
                elif dotted == "os.putenv":
                    key = _py_str_const(node.args[0] if node.args else _py_kwarg(node, "key"))
                    if key and _ENV_KEY_RE.match(key):
                        sites.append(
                            ContractSite(
                                contract_id=env_contract_id(key),
                                kind="env",
                                role="provider",
                                repo=repo,
                                rel=rel,
                                line=int(node.lineno),
                                raw=f'os.putenv("{key}", ...)',
                            )
                        )
            elif isinstance(node.func, ast.Name) and node.func.id == "getenv":
                key = _py_str_const(node.args[0] if node.args else _py_kwarg(node, "key"))
                if key and _ENV_KEY_RE.match(key):
                    sites.append(
                        ContractSite(
                            contract_id=env_contract_id(key),
                            kind="env",
                            role="consumer",
                            repo=repo,
                            rel=rel,
                            line=int(node.lineno),
                            raw=f'getenv("{key}")',
                        )
                    )

        # HTTP consumers (`requests.*`, `httpx.*`, `client.*`, `session.*`).
        if "http" in kinds and id(node) not in decorator_call_ids and isinstance(node.func, ast.Attribute):
            attr = node.func.attr.lower()
            recv_tail = _py_attr_tail(node.func.value).lower()
            is_http_client = (
                recv_tail in ("requests", "httpx", "client", "session", "aiohttp")
                or recv_tail.endswith(("_client", "client", "_session", "session"))
            )
            if is_http_client and attr in _HTTP_METHODS_LOWER:
                raw_url = _py_url_expr(node.args[0] if node.args else _py_kwarg(node, "url"))
                norm = normalize_http_path(raw_url, redaction=redaction) if raw_url else None
                if norm and raw_url is not None:
                    safe_url = _scrub_text(raw_url, redaction)
                    sites.append(
                        ContractSite(
                            contract_id=http_contract_id(attr, norm),
                            kind="http",
                            role="consumer",
                            repo=repo,
                            rel=rel,
                            line=int(node.lineno),
                            raw=f"{recv_tail}.{attr}({safe_url})",
                        )
                    )
            elif is_http_client and attr == "request":
                m_expr = node.args[0] if len(node.args) >= 1 else _py_kwarg(node, "method")
                u_expr = node.args[1] if len(node.args) >= 2 else _py_kwarg(node, "url")
                m_str = _py_str_const(m_expr)
                raw_url = _py_url_expr(u_expr)
                norm = normalize_http_path(raw_url, redaction=redaction) if raw_url else None
                if m_str and norm and raw_url is not None:
                    safe_url = _scrub_text(raw_url, redaction)
                    sites.append(
                        ContractSite(
                            contract_id=http_contract_id(m_str, norm),
                            kind="http",
                            role="consumer",
                            repo=repo,
                            rel=rel,
                            line=int(node.lineno),
                            raw=f"{recv_tail}.request({m_str!r}, {safe_url})",
                        )
                    )

        # gRPC consumers (stub calls & unary_unary/stream full paths).
        if "grpc" in kinds and isinstance(node.func, ast.Attribute):
            meth = node.func.attr
            if meth not in _NON_RPC_METHODS and not meth.startswith("_"):
                svc: str | None = None
                if isinstance(node.func.value, ast.Call):
                    svc = _py_stub_service_from_call(node.func.value)
                else:
                    dotted = _py_dotted(node.func.value)
                    svc = grpc_stubs.get(dotted) or grpc_stubs.get(_py_attr_tail(node.func.value))
                if svc:
                    sites.append(
                        ContractSite(
                            contract_id=grpc_contract_id(svc, _to_pascal_case(meth)),
                            kind="grpc",
                            role="consumer",
                            repo=repo,
                            rel=rel,
                            line=int(node.lineno),
                            raw=f"{svc}Stub.{meth}",
                        )
                    )
            if meth in ("unary_unary", "unary_stream", "stream_unary", "stream_stream"):
                path_str = _py_str_const(node.args[0] if node.args else _py_kwarg(node, "method"))
                if path_str:
                    pm = re.match(
                        r"^/(?:[a-z][\w.]*\.)?([A-Z][A-Za-z0-9_]*)/([A-Z][A-Za-z0-9_]*)$",
                        path_str,
                    )
                    if pm:
                        sites.append(
                            ContractSite(
                                contract_id=grpc_contract_id(pm.group(1), pm.group(2)),
                                kind="grpc",
                                role="consumer",
                                repo=repo,
                                rel=rel,
                                line=int(node.lineno),
                                raw=path_str,
                            )
                        )

        # Topic providers & consumers (`publish`/`produce`/`emit` vs `subscribe`/`consume`/`on`).
        if "topic" in kinds:
            verb = _py_attr_tail(node.func).lower()
            if verb in _TOPIC_PROVIDERS or verb in _TOPIC_CONSUMERS:
                topic_expr = _py_kwarg(node, "topic", "channel", "event", "subject")
                if topic_expr is None and node.args:
                    topic_expr = node.args[0]
                topic = _py_str_const(topic_expr)
                if topic and _is_valid_topic_name(topic):
                    safe_topic = _scrub_text(topic.strip(), redaction)
                    role = "provider" if verb in _TOPIC_PROVIDERS else "consumer"
                    sites.append(
                        ContractSite(
                            contract_id=topic_contract_id(safe_topic),
                            kind="topic",
                            role=role,
                            repo=repo,
                            rel=rel,
                            line=int(node.lineno),
                            raw=f"{verb}({safe_topic!r})",
                        )
                    )

    return sites


# ----------------------------------------------------------- JS / TS
# Strictly disjoint alternations per quote delimiter (`[^"\\\n]` vs `\\.`)
# so unclosed strings with escapes never trigger exponential backtracking.
_JS_QUOTED_STR = (
    r'(?:"(?P<dq>(?:[^"\\\n]|\\.)+)"'
    r"|'(?P<sq>(?:[^'\\\n]|\\.)+)'"
    r"|`(?P<bq>(?:[^`\\\n]|\\.)+)`)"
)


def _js_quoted_value(m: re.Match[str]) -> str:
    val = m.group("dq")
    if val is not None:
        return val
    val = m.group("sq")
    if val is not None:
        return val
    return m.group("bq") or ""


_JS_PROVIDER_RE = re.compile(
    r"\b(?:[A-Za-z_$][\w$]*(?:App|Router|Server)|app|router|server|hono|fastify)"
    r"\.(get|post|put|patch|delete|all)\s*\(\s*"
    + _JS_QUOTED_STR
)
_JS_FETCH_RE = re.compile(r"\bfetch\s*\(\s*" + _JS_QUOTED_STR)
_JS_FETCH_METHOD_RE = re.compile(
    r"""\bmethod\s*:\s*['"`](GET|POST|PUT|PATCH|DELETE)['"`]""",
    re.IGNORECASE,
)
_JS_CONSUMER_RE = re.compile(
    r"\b(?:axios|client|httpClient|apiClient|[A-Za-z_$][\w$]*Client)"
    r"\.(get|post|put|patch|delete)\s*\(\s*"
    + _JS_QUOTED_STR
)
_JS_GRPC_BIND_RE = re.compile(
    r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*new\s+"
    r"(?:[A-Za-z_$][\w$]*\.)*([A-Z]\w*?)(?:Client|Stub)\s*\("
)
_JS_GRPC_CHAIN_RE = re.compile(
    r"\bnew\s+(?:[A-Za-z_$][\w$]*\.)*([A-Z]\w*?)(?:Client|Stub)\s*\([^)]{0,512}\)"
    r"\.([A-Za-z_]\w*)\s*\("
)
_JS_TOPIC_RE = re.compile(
    r"\b(publish|produce|emit|subscribe|consume|on)\s*\(\s*"
    r"(?P<q>['\"`])(?P<topic>[^'\"`\n]+)(?P=q)"
)
_JS_ENV_DOT_SET_RE = re.compile(
    r"\bprocess\.env\.([A-Za-z_][A-Za-z0-9_]*)\b[ \t]*=(?!=)"
)
_JS_ENV_IDX_SET_RE = re.compile(
    r"""\bprocess\.env\[\s*(['"])([A-Za-z_][A-Za-z0-9_]*)\1\s*\][ \t]*=(?!=)"""
)
_JS_ENV_DOT_GET_RE = re.compile(
    r"\bprocess\.env\.([A-Za-z_][A-Za-z0-9_]*)\b(?![ \t]*=(?!=))"
)
_JS_ENV_IDX_GET_RE = re.compile(
    r"""\bprocess\.env\[\s*(['"])([A-Za-z_][A-Za-z0-9_]*)\1\s*\](?![ \t]*=(?!=))"""
)


def _extract_js(
    repo: str,
    rel: str,
    source: str,
    kinds: frozenset[str],
    *,
    redaction: Any = None,
) -> list[ContractSite]:
    clean = _strip_c_comments(source, allow_single_quote=True, allow_backtick=True)
    sites: list[ContractSite] = []

    if "http" in kinds:
        if "." in clean:
            for m in _JS_PROVIDER_RE.finditer(clean):
                method = m.group(1)
                raw_path = _js_quoted_value(m)
                norm = normalize_http_path(raw_path, redaction=redaction)
                if norm:
                    safe_path = _scrub_text(raw_path, redaction)
                    sites.append(
                        ContractSite(
                            contract_id=http_contract_id(method, norm),
                            kind="http",
                            role="provider",
                            repo=repo,
                            rel=rel,
                            line=_line_of(clean, m.start()),
                            raw=f".{method}({safe_path!r})",
                        )
                    )
        if "fetch" in clean:
            for m in _JS_FETCH_RE.finditer(clean):
                raw_url = _js_quoted_value(m)
                norm = normalize_http_path(raw_url, redaction=redaction)
                if not norm:
                    continue
                paren_idx = clean.find("(", m.start())
                call_body = _extract_balanced_parens(clean, paren_idx, limit=500) if paren_idx != -1 else ""
                mm = _JS_FETCH_METHOD_RE.search(call_body)
                method = mm.group(1).upper() if mm else "GET"
                safe_url = _scrub_text(raw_url, redaction)
                sites.append(
                    ContractSite(
                        contract_id=http_contract_id(method, norm),
                        kind="http",
                        role="consumer",
                        repo=repo,
                        rel=rel,
                        line=_line_of(clean, m.start()),
                        raw=f"fetch({safe_url!r}, {method})",
                    )
                )
        if "." in clean:
            for m in _JS_CONSUMER_RE.finditer(clean):
                method = m.group(1)
                raw_url = _js_quoted_value(m)
                norm = normalize_http_path(raw_url, redaction=redaction)
                if norm:
                    safe_url = _scrub_text(raw_url, redaction)
                    sites.append(
                        ContractSite(
                            contract_id=http_contract_id(method, norm),
                            kind="http",
                            role="consumer",
                            repo=repo,
                            rel=rel,
                            line=_line_of(clean, m.start()),
                            raw=f".{method}({safe_url!r})",
                        )
                    )

    if "grpc" in kinds:
        if "new" in clean:
            stubs: dict[str, str] = {}
            for m in _JS_GRPC_BIND_RE.finditer(clean):
                stubs[m.group(1)] = m.group(2)
            for var, svc in stubs.items():
                call_re = re.compile(rf"\b{re.escape(var)}\.([A-Za-z_]\w*)\s*\(")
                for cm in call_re.finditer(clean):
                    meth = cm.group(1)
                    if meth in _NON_RPC_METHODS or meth.startswith("_"):
                        continue
                    sites.append(
                        ContractSite(
                            contract_id=grpc_contract_id(svc, _to_pascal_case(meth)),
                            kind="grpc",
                            role="consumer",
                            repo=repo,
                            rel=rel,
                            line=_line_of(clean, cm.start()),
                            raw=f"{svc}Client.{meth}",
                        )
                    )
            for m in _JS_GRPC_CHAIN_RE.finditer(clean):
                svc, meth = m.group(1), m.group(2)
                if meth not in _NON_RPC_METHODS:
                    sites.append(
                        ContractSite(
                            contract_id=grpc_contract_id(svc, _to_pascal_case(meth)),
                            kind="grpc",
                            role="consumer",
                            repo=repo,
                            rel=rel,
                            line=_line_of(clean, m.start()),
                            raw=f"{svc}Client.{meth}",
                        )
                    )
        if "/" in clean:
            sites.extend(_extract_grpc_full_paths(repo, rel, clean))

    if "graphql" in kinds and "{" in clean:
        for lit, start_line in _iter_string_literals(clean, allow_single=True, allow_backtick=True):
            sites.extend(_extract_graphql_operations(repo, rel, lit, base_line=start_line))

    if "topic" in kinds:
        for m in _JS_TOPIC_RE.finditer(clean):
            verb = m.group(1)
            topic = m.group("topic").strip()
            if not _is_valid_topic_name(topic):
                continue
            safe_topic = _scrub_text(topic, redaction)
            role = "provider" if verb in _TOPIC_PROVIDERS else "consumer"
            sites.append(
                ContractSite(
                    contract_id=topic_contract_id(safe_topic),
                    kind="topic",
                    role=role,
                    repo=repo,
                    rel=rel,
                    line=_line_of(clean, m.start()),
                    raw=f"{verb}({safe_topic!r})",
                )
            )

    if "env" in kinds and "process.env" in clean:
        for m in _JS_ENV_DOT_SET_RE.finditer(clean):
            key = m.group(1)
            if key not in _JS_ENV_SKIP_PROPS:
                sites.append(
                    ContractSite(
                        contract_id=env_contract_id(key),
                        kind="env",
                        role="provider",
                        repo=repo,
                        rel=rel,
                        line=_line_of(clean, m.start()),
                        raw=f"process.env.{key} = ...",
                    )
                )
        for m in _JS_ENV_IDX_SET_RE.finditer(clean):
            key = m.group(2)
            sites.append(
                ContractSite(
                    contract_id=env_contract_id(key),
                    kind="env",
                    role="provider",
                    repo=repo,
                    rel=rel,
                    line=_line_of(clean, m.start()),
                    raw=f'process.env["{key}"] = ...',
                )
            )
        for m in _JS_ENV_DOT_GET_RE.finditer(clean):
            key = m.group(1)
            if key not in _JS_ENV_SKIP_PROPS:
                sites.append(
                    ContractSite(
                        contract_id=env_contract_id(key),
                        kind="env",
                        role="consumer",
                        repo=repo,
                        rel=rel,
                        line=_line_of(clean, m.start()),
                        raw=f"process.env.{key}",
                    )
                )
        for m in _JS_ENV_IDX_GET_RE.finditer(clean):
            key = m.group(2)
            sites.append(
                ContractSite(
                    contract_id=env_contract_id(key),
                    kind="env",
                    role="consumer",
                    repo=repo,
                    rel=rel,
                    line=_line_of(clean, m.start()),
                    raw=f'process.env["{key}"]',
                )
            )

    return sites


# ----------------------------------------------------------- Go
_GO_HANDLEFUNC_RE = re.compile(
    r'\b(?:[A-Za-z_]\w*\.)?HandleFunc\s*\(\s*"([^"\n]+)"'
)
_GO_ROUTE_UPPER_RE = re.compile(
    r'\b[A-Za-z_]\w*\.(GET|POST|PUT|PATCH|DELETE|ANY|Any)\s*\(\s*"([^"\n]+)"'
)
_GO_CHI_ROUTE_RE = re.compile(
    r'\b([A-Za-z_]\w*)\.(Get|Post|Put|Patch|Delete)\s*\(\s*"([^"\n]+)"\s*,'
)
_GO_HTTP_CONSUMER_RE = re.compile(
    r'\bhttp\.(Get|Post)\s*\(\s*"([^"\n]+)"'
)
_GO_CLIENT_CONSUMER_RE = re.compile(
    r'\b(?:client|[A-Za-z_]\w*Client)\.(Get|Post|Put|Patch|Delete)\s*\(\s*"([^"\n]+)"'
)
_GO_NEWREQ_RE = re.compile(
    r'\bhttp\.NewRequest(?:WithContext)?\s*\([^;\n]{0,256}?'
    r'(?:"(GET|POST|PUT|PATCH|DELETE)"|http\.Method(Get|Post|Put|Patch|Delete))'
    r'\s*,\s*"([^"\n]+)"'
)
_GO_GORILLA_METHODS_RE = re.compile(r'\.Methods\(\s*"(GET|POST|PUT|PATCH|DELETE)"', re.IGNORECASE)
_GO_GRPC_BIND_RE = re.compile(
    r"\b([A-Za-z_]\w*)\s*:?=\s*(?:[A-Za-z_]\w*\.)?New([A-Z]\w*?)Client\s*\("
)
_GO_TOPIC_RE = re.compile(
    r'\b([Pp]ublish|[Pp]roduce|[Ee]mit|[Ss]ubscribe|[Cc]onsume|[Oo]n)\s*\('
    r'\s*(?:[A-Za-z_]\w*\s*,\s*)?"([^"\n]+)"'
)
_GO_SETENV_RE = re.compile(r'\bos\.Setenv\s*\(\s*"([A-Za-z_][A-Za-z0-9_]*)"')
_GO_GETENV_RE = re.compile(r'\bos\.(?:Getenv|LookupEnv)\s*\(\s*"([A-Za-z_][A-Za-z0-9_]*)"')


def _extract_go(
    repo: str,
    rel: str,
    source: str,
    kinds: frozenset[str],
    *,
    redaction: Any = None,
) -> list[ContractSite]:
    clean = _strip_c_comments(source, allow_single_quote=True, allow_backtick=True)
    sites: list[ContractSite] = []

    if "http" in kinds:
        for m in _GO_HANDLEFUNC_RE.finditer(clean):
            raw_pat = m.group(1).strip()
            line = _line_of(clean, m.start())
            # Go 1.22+ pattern: "GET /api/users/{id}"
            m122 = re.match(r"^(GET|POST|PUT|PATCH|DELETE)\s+(\S+)$", raw_pat)
            if m122:
                method = m122.group(1)
                raw_path = m122.group(2)
            else:
                line_end = clean.find("\n", m.end())
                tail = clean[m.end() : len(clean) if line_end == -1 else line_end]
                gm = _GO_GORILLA_METHODS_RE.search(tail)
                method = gm.group(1).upper() if gm else "ANY"
                raw_path = raw_pat
            norm = normalize_http_path(raw_path, redaction=redaction)
            if norm:
                safe_pat = _scrub_text(raw_pat, redaction)
                sites.append(
                    ContractSite(
                        contract_id=http_contract_id(method, norm),
                        kind="http",
                        role="provider",
                        repo=repo,
                        rel=rel,
                        line=line,
                        raw=f'HandleFunc("{safe_pat}")',
                    )
                )
        for m in _GO_ROUTE_UPPER_RE.finditer(clean):
            method, raw_path = m.group(1), m.group(2)
            norm = normalize_http_path(raw_path, redaction=redaction)
            if norm:
                safe_path = _scrub_text(raw_path, redaction)
                sites.append(
                    ContractSite(
                        contract_id=http_contract_id(method, norm),
                        kind="http",
                        role="provider",
                        repo=repo,
                        rel=rel,
                        line=_line_of(clean, m.start()),
                        raw=f'.{method}("{safe_path}")',
                    )
                )
        for m in _GO_CHI_ROUTE_RE.finditer(clean):
            recv, method, raw_path = m.group(1), m.group(2), m.group(3)
            if recv == "http" or recv.lower().endswith("client"):
                continue
            norm = normalize_http_path(raw_path, redaction=redaction)
            if norm:
                safe_path = _scrub_text(raw_path, redaction)
                sites.append(
                    ContractSite(
                        contract_id=http_contract_id(method, norm),
                        kind="http",
                        role="provider",
                        repo=repo,
                        rel=rel,
                        line=_line_of(clean, m.start()),
                        raw=f'{recv}.{method}("{safe_path}")',
                    )
                )
        for m in _GO_HTTP_CONSUMER_RE.finditer(clean):
            method, raw_url = m.group(1), m.group(2)
            norm = normalize_http_path(raw_url, redaction=redaction)
            if norm:
                safe_url = _scrub_text(raw_url, redaction)
                sites.append(
                    ContractSite(
                        contract_id=http_contract_id(method, norm),
                        kind="http",
                        role="consumer",
                        repo=repo,
                        rel=rel,
                        line=_line_of(clean, m.start()),
                        raw=f'http.{method}("{safe_url}")',
                    )
                )
        for m in _GO_CLIENT_CONSUMER_RE.finditer(clean):
            method, raw_url = m.group(1), m.group(2)
            norm = normalize_http_path(raw_url, redaction=redaction)
            if norm:
                safe_url = _scrub_text(raw_url, redaction)
                sites.append(
                    ContractSite(
                        contract_id=http_contract_id(method, norm),
                        kind="http",
                        role="consumer",
                        repo=repo,
                        rel=rel,
                        line=_line_of(clean, m.start()),
                        raw=f'client.{method}("{safe_url}")',
                    )
                )
        for m in _GO_NEWREQ_RE.finditer(clean):
            method = m.group(1) or m.group(2) or "GET"
            raw_url = m.group(3)
            norm = normalize_http_path(raw_url, redaction=redaction)
            if norm:
                safe_url = _scrub_text(raw_url, redaction)
                sites.append(
                    ContractSite(
                        contract_id=http_contract_id(method, norm),
                        kind="http",
                        role="consumer",
                        repo=repo,
                        rel=rel,
                        line=_line_of(clean, m.start()),
                        raw=f'http.NewRequest("{method.upper()}", "{safe_url}")',
                    )
                )

    if "grpc" in kinds:
        stubs: dict[str, str] = {}
        for m in _GO_GRPC_BIND_RE.finditer(clean):
            stubs[m.group(1)] = m.group(2)
        for var, svc in stubs.items():
            call_re = re.compile(rf"\b{re.escape(var)}\.([A-Z]\w*)\s*\(")
            for cm in call_re.finditer(clean):
                meth = cm.group(1)
                if meth in _NON_RPC_METHODS:
                    continue
                sites.append(
                    ContractSite(
                        contract_id=grpc_contract_id(svc, meth),
                        kind="grpc",
                        role="consumer",
                        repo=repo,
                        rel=rel,
                        line=_line_of(clean, cm.start()),
                        raw=f"{svc}Client.{meth}",
                    )
                )
        sites.extend(_extract_grpc_full_paths(repo, rel, clean))

    if "graphql" in kinds:
        for lit, start_line in _iter_string_literals(clean, allow_single=False, allow_backtick=True):
            sites.extend(_extract_graphql_operations(repo, rel, lit, base_line=start_line))

    if "topic" in kinds:
        for m in _GO_TOPIC_RE.finditer(clean):
            verb = m.group(1).lower()
            topic = m.group(2).strip()
            if not _is_valid_topic_name(topic):
                continue
            safe_topic = _scrub_text(topic, redaction)
            role = "provider" if verb in _TOPIC_PROVIDERS else "consumer"
            sites.append(
                ContractSite(
                    contract_id=topic_contract_id(safe_topic),
                    kind="topic",
                    role=role,
                    repo=repo,
                    rel=rel,
                    line=_line_of(clean, m.start()),
                    raw=f'{m.group(1)}("{safe_topic}")',
                )
            )

    if "env" in kinds:
        for m in _GO_SETENV_RE.finditer(clean):
            key = m.group(1)
            sites.append(
                ContractSite(
                    contract_id=env_contract_id(key),
                    kind="env",
                    role="provider",
                    repo=repo,
                    rel=rel,
                    line=_line_of(clean, m.start()),
                    raw=f'os.Setenv("{key}", ...)',
                )
            )
        for m in _GO_GETENV_RE.finditer(clean):
            key = m.group(1)
            sites.append(
                ContractSite(
                    contract_id=env_contract_id(key),
                    kind="env",
                    role="consumer",
                    repo=repo,
                    rel=rel,
                    line=_line_of(clean, m.start()),
                    raw=f'os.Getenv("{key}")',
                )
            )

    return sites


# ----------------------------------------------------------- Rust
_RS_ACTIX_ATTR_RE = re.compile(
    r'#\[\s*(?:actix_web::)?(get|post|put|patch|delete)\s*\(\s*"([^"\n]+)"\s*\)\s*\]'
)
_RS_AXUM_ROUTE_RE = re.compile(r'\.route\s*\(\s*"([^"\n]+)"\s*,')
_RS_AXUM_METHOD_RE = re.compile(r"\b(get|post|put|patch|delete)\s*\(")
_RS_HTTP_CLIENT_RE = re.compile(
    r'\b(?:client|[a-z_]\w*client|reqwest)\s*(?:\.|::)\s*(get|post|put|patch|delete)'
    r'\s*\(\s*(?:format!\s*\(\s*)?"([^"\n]+)"'
)
_RS_GRPC_BIND_RE = re.compile(
    r"\blet\s+(?:mut\s+)?([a-z_]\w*)\s*(?::[^=;\n{}]{1,256})?=\s*"
    r"(?:[a-z_]\w*::)*([A-Z]\w*?)Client::(?:connect|new|with_origin|from_shared)\s*\("
)
_RS_TOPIC_RE = re.compile(
    r'\b(publish|produce|emit|subscribe|consume|on)\s*\(\s*"([^"\n]+)"'
)
_RS_SET_VAR_RE = re.compile(r'\b(?:std::)?env::set_var\s*\(\s*"([A-Za-z_][A-Za-z0-9_]*)"')
_RS_GET_VAR_RE = re.compile(
    r'\b(?:(?:std::)?env::(?:var|var_os)|(?:option_)?env!)\s*\(\s*"([A-Za-z_][A-Za-z0-9_]*)"'
)


def _extract_rust(
    repo: str,
    rel: str,
    source: str,
    kinds: frozenset[str],
    *,
    redaction: Any = None,
) -> list[ContractSite]:
    # Never treat single quotes as strings in Rust (`'a` lifetimes).
    clean = _strip_c_comments(source, allow_single_quote=False, allow_backtick=False)
    sites: list[ContractSite] = []

    if "http" in kinds:
        for m in _RS_ACTIX_ATTR_RE.finditer(clean):
            method, raw_path = m.group(1), m.group(2)
            norm = normalize_http_path(raw_path, redaction=redaction)
            if norm:
                safe_path = _scrub_text(raw_path, redaction)
                sites.append(
                    ContractSite(
                        contract_id=http_contract_id(method, norm),
                        kind="http",
                        role="provider",
                        repo=repo,
                        rel=rel,
                        line=_line_of(clean, m.start()),
                        raw=f'#[{method}("{safe_path}")]',
                    )
                )
        for m in _RS_AXUM_ROUTE_RE.finditer(clean):
            raw_path = m.group(1)
            norm = normalize_http_path(raw_path, redaction=redaction)
            if not norm:
                continue
            safe_path = _scrub_text(raw_path, redaction)
            paren_idx = clean.find("(", m.start())
            call_body = _extract_balanced_parens(clean, paren_idx, limit=500) if paren_idx != -1 else ""
            # Only inspect handler expression after the first comma.
            handler_part = call_body.split(",", 1)[1] if "," in call_body else ""
            methods = [mm.group(1) for mm in _RS_AXUM_METHOD_RE.finditer(handler_part)]
            line = _line_of(clean, m.start())
            for method in methods:
                sites.append(
                    ContractSite(
                        contract_id=http_contract_id(method, norm),
                        kind="http",
                        role="provider",
                        repo=repo,
                        rel=rel,
                        line=line,
                        raw=f'.route("{safe_path}", {method}(...))',
                    )
                )
        for m in _RS_HTTP_CLIENT_RE.finditer(clean):
            method, raw_url = m.group(1), m.group(2)
            norm = normalize_http_path(raw_url, redaction=redaction)
            if norm:
                safe_url = _scrub_text(raw_url, redaction)
                sites.append(
                    ContractSite(
                        contract_id=http_contract_id(method, norm),
                        kind="http",
                        role="consumer",
                        repo=repo,
                        rel=rel,
                        line=_line_of(clean, m.start()),
                        raw=f'client.{method}("{safe_url}")',
                    )
                )

    if "grpc" in kinds:
        stubs: dict[str, str] = {}
        for m in _RS_GRPC_BIND_RE.finditer(clean):
            stubs[m.group(1)] = m.group(2)
        for var, svc in stubs.items():
            call_re = re.compile(rf"\b{re.escape(var)}\.([a-z_]\w*)\s*\(")
            for cm in call_re.finditer(clean):
                meth = cm.group(1)
                if meth in _NON_RPC_METHODS or meth.startswith("_"):
                    continue
                sites.append(
                    ContractSite(
                        contract_id=grpc_contract_id(svc, _to_pascal_case(meth)),
                        kind="grpc",
                        role="consumer",
                        repo=repo,
                        rel=rel,
                        line=_line_of(clean, cm.start()),
                        raw=f"{svc}Client.{meth}",
                    )
                )
        sites.extend(_extract_grpc_full_paths(repo, rel, clean))

    if "graphql" in kinds:
        for lit, start_line in _iter_string_literals(clean, allow_single=False, allow_backtick=False):
            sites.extend(_extract_graphql_operations(repo, rel, lit, base_line=start_line))

    if "topic" in kinds:
        for m in _RS_TOPIC_RE.finditer(clean):
            verb = m.group(1)
            topic = m.group(2).strip()
            if not _is_valid_topic_name(topic):
                continue
            safe_topic = _scrub_text(topic, redaction)
            role = "provider" if verb in _TOPIC_PROVIDERS else "consumer"
            sites.append(
                ContractSite(
                    contract_id=topic_contract_id(safe_topic),
                    kind="topic",
                    role=role,
                    repo=repo,
                    rel=rel,
                    line=_line_of(clean, m.start()),
                    raw=f'{verb}("{safe_topic}")',
                )
            )

    if "env" in kinds:
        for m in _RS_SET_VAR_RE.finditer(clean):
            key = m.group(1)
            sites.append(
                ContractSite(
                    contract_id=env_contract_id(key),
                    kind="env",
                    role="provider",
                    repo=repo,
                    rel=rel,
                    line=_line_of(clean, m.start()),
                    raw=f'std::env::set_var("{key}", ...)',
                )
            )
        for m in _RS_GET_VAR_RE.finditer(clean):
            key = m.group(1)
            sites.append(
                ContractSite(
                    contract_id=env_contract_id(key),
                    kind="env",
                    role="consumer",
                    repo=repo,
                    rel=rel,
                    line=_line_of(clean, m.start()),
                    raw=f'std::env::var("{key}")',
                )
            )

    return sites


# ----------------------------------------------------------- repo scanning
def _extract_file_sites(
    repo: str,
    rel: str,
    text: str,
    kinds: frozenset[str],
    *,
    redaction: Any = None,
) -> list[ContractSite]:
    sites: list[ContractSite]
    if _is_env_template(rel):
        sites = _extract_env_template(repo, rel, text) if "env" in kinds else []
    else:
        suffix = Path(rel).suffix.lower()
        if suffix == ".py":
            sites = _extract_python(repo, rel, text, kinds, redaction=redaction)
        elif suffix in _JS_EXTS:
            sites = _extract_js(repo, rel, text, kinds, redaction=redaction)
        elif suffix == ".go":
            sites = _extract_go(repo, rel, text, kinds, redaction=redaction)
        elif suffix == ".rs":
            sites = _extract_rust(repo, rel, text, kinds, redaction=redaction)
        elif suffix == ".proto":
            sites = _extract_proto(repo, rel, text) if "grpc" in kinds else []
        elif suffix in _GQL_EXTS:
            if "graphql" not in kinds:
                sites = []
            else:
                sites = (
                    _extract_graphql_schema_providers(repo, rel, text)
                    + _extract_graphql_operations(repo, rel, text, base_line=1)
                )
        else:
            sites = []
    return [_scrub_site(s, redaction) for s in sites]


def _parse_kinds(kinds: Sequence[str]) -> frozenset[str]:
    if not kinds:
        return frozenset(ALL_KINDS)
    chosen: set[str] = set()
    for item in kinds:
        for part in str(item).split(","):
            k = part.strip().lower()
            if not k:
                continue
            if k not in ALL_KINDS:
                raise ValueError(
                    f"unknown contract kind {k!r} (expected one of: {', '.join(ALL_KINDS)})"
                )
            chosen.add(k)
    return frozenset(chosen) if chosen else frozenset(ALL_KINDS)


def _unique_label(preferred: str, used: set[str]) -> str:
    base = preferred or "repo"
    if base not in used:
        used.add(base)
        return base
    idx = 2
    while f"{base}#{idx}" in used:
        idx += 1
    label = f"{base}#{idx}"
    used.add(label)
    return label


def _collect_workspaces(
    ws: Workspace,
    *,
    extra_repos: Sequence[str | Path],
    include_aliases: bool,
) -> list[tuple[str, Workspace]]:
    """Resolve primary workspace, configured aliases, and extra repos,
    deduplicated by resolved root directory (keeping only outermost roots so
    nested subdirectories are never double-scanned as separate repos)."""
    primary_root = ws.root.resolve()
    entries: list[tuple[Path, str | None, Workspace]] = [
        (primary_root, ws.alias or primary_root.name or ws.workspace_id, ws)
    ]

    def _add_path(target: Path, preferred_label: str | None = None) -> None:
        try:
            resolved = target.expanduser().resolve()
        except OSError:
            return
        if not resolved.is_dir():
            return
        # Skip if equal to or nested inside an already-included repository root.
        if any(resolved == root or resolved.is_relative_to(root) for root, _, _ in entries):
            return
        try:
            other = resolve_workspace(str(resolved))
        except WorkspaceError:
            return
        other_root = other.root.resolve()
        if any(other_root == root or other_root.is_relative_to(root) for root, _, _ in entries):
            return
        new_entry = (other_root, preferred_label or other_root.name or other.workspace_id, other)
        # If this new root encloses one or more previously collected inner roots,
        # keep only the outermost root (replacing the first enclosed slot in place).
        enclosed = [i for i, (root, _, _) in enumerate(entries) if root.is_relative_to(other_root)]
        if enclosed:
            first_idx = enclosed[0]
            entries[first_idx] = new_entry
            for idx in reversed(enclosed[1:]):
                entries.pop(idx)
        else:
            entries.append(new_entry)

    if include_aliases:
        for alias_name, raw_target in sorted(ws.config.aliases.items()):
            p = Path(raw_target).expanduser()
            if not p.is_absolute():
                p = ws.root / p
            _add_path(p, preferred_label=alias_name)

    for entry in extra_repos:
        raw_str = str(entry).strip()
        if not raw_str:
            continue
        p = Path(raw_str).expanduser()
        if not p.exists() and raw_str in ws.config.aliases:
            aliased = Path(ws.config.aliases[raw_str]).expanduser()
            p = aliased if aliased.is_absolute() else (ws.root / aliased)
            _add_path(p, preferred_label=raw_str)
            continue
        if not p.is_absolute():
            candidate = ws.root / p
            p = candidate if candidate.exists() else p
        _add_path(p)

    used_labels: set[str] = set()
    return [
        (_unique_label(preferred or root.name or repo_ws.workspace_id, used_labels), repo_ws)
        for root, preferred, repo_ws in entries
    ]


def _classify_status(
    providers: tuple[ContractSite, ...],
    consumers: tuple[ContractSite, ...],
) -> str:
    if providers and not consumers:
        return "orphan_provider"
    if consumers and not providers:
        return "orphan_consumer"
    if any(p.repo != c.repo for p in providers for c in consumers):
        return "cross_repo"
    return "matched"


def _match_sites(sites: list[ContractSite]) -> list[ContractMatch]:
    by_id: dict[str, dict[str, list[ContractSite]]] = {}
    kinds_by_id: dict[str, str] = {}
    seen_keys: set[tuple[str, str, str, str, int]] = set()

    for site in sites:
        dedup_key = (site.contract_id, site.role, site.repo, site.rel, site.line)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        slot = by_id.setdefault(site.contract_id, {"provider": [], "consumer": []})
        slot[site.role].append(site)
        kinds_by_id[site.contract_id] = site.kind

    matches: list[ContractMatch] = []
    for cid in sorted(by_id):
        provs = tuple(
            sorted(by_id[cid]["provider"], key=lambda s: (s.repo, s.rel, s.line, s.raw))
        )
        cons = tuple(
            sorted(by_id[cid]["consumer"], key=lambda s: (s.repo, s.rel, s.line, s.raw))
        )
        status = _classify_status(provs, cons)
        matches.append(
            ContractMatch(
                contract_id=cid,
                kind=kinds_by_id[cid],
                providers=provs,
                consumers=cons,
                status=status,
            )
        )

    status_rank = {s: i for i, s in enumerate(_STATUS_ORDER)}
    matches.sort(key=lambda m: (status_rank.get(m.status, 99), m.kind, m.contract_id))
    return matches


def _site_to_dict(s: ContractSite) -> dict[str, Any]:
    return {
        "contract_id": s.contract_id,
        "kind": s.kind,
        "role": s.role,
        "repo": s.repo,
        "rel": s.rel,
        "line": s.line,
        "raw": s.raw,
    }


def _match_to_dict(m: ContractMatch) -> dict[str, Any]:
    return {
        "contract_id": m.contract_id,
        "kind": m.kind,
        "status": m.status,
        "providers": [_site_to_dict(s) for s in m.providers],
        "consumers": [_site_to_dict(s) for s in m.consumers],
    }


def _summarize(contracts: Sequence[dict[str, Any]]) -> dict[str, Any]:
    matched = sum(1 for c in contracts if c["status"] == "matched")
    cross_repo = sum(1 for c in contracts if c["status"] == "cross_repo")
    orphan_provider = sum(1 for c in contracts if c["status"] == "orphan_provider")
    orphan_consumer = sum(1 for c in contracts if c["status"] == "orphan_consumer")
    by_kind: dict[str, int] = {}
    for c in contracts:
        k = str(c["kind"])
        by_kind[k] = by_kind.get(k, 0) + 1
    return {
        "total": len(contracts),
        "matched": matched,
        "cross_repo": cross_repo,
        "orphan_provider": orphan_provider,
        "orphan_consumer": orphan_consumer,
        "by_kind": dict(sorted(by_kind.items())),
    }


def scan_contracts(
    ws: Workspace,
    *,
    extra_repos: Sequence[str | Path] = (),
    kinds: Sequence[str] = (),
    include_aliases: bool = True,
) -> dict[str, Any]:
    """Scan ``ws``, configured aliases (if enabled), and ``extra_repos`` for
    API contracts and return a deterministic JSON-ready report dict."""
    active_kinds = _parse_kinds(kinds)
    policy = ws.config.redaction
    workspaces = _collect_workspaces(
        ws, extra_repos=extra_repos, include_aliases=include_aliases
    )

    repo_meta: list[dict[str, Any]] = []
    all_sites: list[ContractSite] = []

    for label, repo_ws in workspaces:
        files, capped, degraded = _iter_repo_files(repo_ws)
        scanned = 0
        for rel, resolved in files:
            text = _read_text_safe(resolved)
            if text is None:
                continue
            scanned += 1
            all_sites.extend(
                _extract_file_sites(label, rel, text, active_kinds, redaction=policy)
            )
        meta: dict[str, Any] = {
            "name": label,
            "workspace_id": repo_ws.workspace_id,
            "files_scanned": scanned,
            "capped": capped,
        }
        if degraded:
            meta["degraded"] = degraded  # additive: absent on a normal git listing
        repo_meta.append(meta)

    matches = _match_sites(all_sites)
    contracts = [_match_to_dict(m) for m in matches]
    payload = {
        "schema": SCHEMA,
        "repos": repo_meta,
        "summary": _summarize(contracts),
        "contracts": contracts,
    }
    return _scrub_payload(payload, policy)


def filter_contracts_payload(
    payload: dict[str, Any],
    *,
    only_orphans: bool = False,
    only_cross_repo: bool = False,
) -> dict[str, Any]:
    """Return a filtered copy of a ``scan_contracts`` payload."""
    if not only_orphans and not only_cross_repo:
        return payload
    contracts = list(payload.get("contracts") or ())
    if only_orphans:
        contracts = [
            c for c in contracts if c.get("status") in ("orphan_provider", "orphan_consumer")
        ]
    if only_cross_repo:
        contracts = [c for c in contracts if c.get("status") == "cross_repo"]
    return {
        "schema": payload.get("schema", SCHEMA),
        "repos": list(payload.get("repos") or ()),
        "summary": _summarize(contracts),
        "contracts": contracts,
    }


# ----------------------------------------------------------- formatting
_MAX_REPORT_PER_STATUS = 40
_MAX_SITES_PER_SIDE = 6


def format_contracts_report(
    payload: dict[str, Any],
    *,
    only_orphans: bool = False,
    only_cross_repo: bool = False,
) -> str:
    """Format a ``scan_contracts`` payload into terse human/agent-readable output."""
    view = filter_contracts_payload(
        payload,
        only_orphans=only_orphans,
        only_cross_repo=only_cross_repo,
    )
    repos = view.get("repos") or []
    repo_names = [r["name"] if isinstance(r, dict) else str(r) for r in repos]
    summary = view.get("summary") or {}
    contracts = list(view.get("contracts") or ())

    header_bits = [
        f"repos {len(repo_names)} ({', '.join(repo_names)})" if repo_names else "repos 0",
        f"total {summary.get('total', 0)}",
        f"cross_repo {summary.get('cross_repo', 0)}",
        f"matched {summary.get('matched', 0)}",
        f"orphan_provider {summary.get('orphan_provider', 0)}",
        f"orphan_consumer {summary.get('orphan_consumer', 0)}",
    ]
    lines: list[str] = [f"[ctx contracts · {' · '.join(header_bits)}]"]

    by_kind = summary.get("by_kind") or {}
    if by_kind:
        kind_parts = " · ".join(f"{k} {v}" for k, v in sorted(by_kind.items()))
        lines.append(f"  by kind: {kind_parts}")
    for r in repos:
        if isinstance(r, dict) and r.get("degraded"):
            lines.append(
                f"  degraded: {r.get('name')}: git file listing unavailable "
                f"({r['degraded']}); scanned via directory walk"
            )

    if not contracts:
        if only_orphans or only_cross_repo:
            lines.append("  no contracts matching filter")
        else:
            lines.append("  no API contracts detected")
        return "\n".join(lines)

    grouped: dict[str, list[dict[str, Any]]] = {s: [] for s in _STATUS_ORDER}
    for c in contracts:
        grouped.setdefault(str(c.get("status") or "matched"), []).append(c)

    for status in _STATUS_ORDER:
        rows = grouped.get(status) or []
        if not rows:
            continue
        lines.append(f"  {status} ({len(rows)}):")
        for c in rows[:_MAX_REPORT_PER_STATUS]:
            lines.append(f"    [{c['kind']}] {c['contract_id']}")
            for role_key, label in (("providers", "provider"), ("consumers", "consumer")):
                sites = c.get(role_key) or []
                for s in sites[:_MAX_SITES_PER_SIDE]:
                    lines.append(f"      {label}: {s['repo']}:{s['rel']}:{s['line']}")
                if len(sites) > _MAX_SITES_PER_SIDE:
                    lines.append(
                        f"      … +{len(sites) - _MAX_SITES_PER_SIDE} more {label}s"
                    )
        if len(rows) > _MAX_REPORT_PER_STATUS:
            lines.append(
                f"    … +{len(rows) - _MAX_REPORT_PER_STATUS} more in {status}"
            )

    return "\n".join(lines)
