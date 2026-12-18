"""One catalog of skills and MCP-backed SDKs, reachable only through search.

The hierarchical surface hides every skill but the kernel (``ctx-harness``)
and every MCP server but ctx's own. What it hides must still be findable, so
this module indexes, in one place:

- the host skill roots ``ctx.surface.skill_roots`` reports (claude, codex,
  antigravity, agents, repo);
- quarantined originals under ``<catalog>/skills/<origin>--<name>/SKILL.md``;
- generated SDK skill cards under ``<catalog>/sdk/skills/*/SKILL.md``, merged
  with the ``ctx.sdk.server/v1`` records in ``<catalog>/sdk/servers/*.json``
  into ``kind="mcp_sdk"`` cards that carry the import line and tool list.

Ranking is BM25 over name, summary, terms and (for SDK cards) tool names and
descriptions; ties break on the id, so one query over one tree always gives
one answer. Ids are ``<origin>:<scope>:<name>``; when two files claim one id,
the earlier root wins and the loser is reported on the kept card as
``shadowed`` — never silently dropped.

Stdlib only. Nothing here runs a server, reads an MCP ``env`` value (records
carry env KEYS only), or writes anything.
"""

from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path
from typing import Any, Iterable

CARD_SCHEMA = "ctx.skill/v1"
SERVER_SCHEMA = "ctx.sdk.server/v1"

#: Bytes read from a SKILL.md to index its frontmatter; the body is read only
#: on ``load``, and capped there too.
_HEAD_BYTES = 16 * 1024
_BODY_BYTES = 256 * 1024
_RECORD_BYTES = 1024 * 1024
_MAX_CARDS = 4000
_MAX_FILES_LISTED = 40
_SUMMARY_CHARS = 200
_MAX_TERMS = 64

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    "a an and are as at be by for from how if in into is it its of on or that the "
    "this to use used uses using when which with without you your do does not".split()
)


class SkillCatalogError(ValueError):
    """A typed, user-facing catalog failure (unknown id, ambiguous name, ...)."""


# ------------------------------------------------------------------ paths
def catalog_home() -> Path:
    """``$CTX_CATALOG_HOME``, else ``$XDG_DATA_HOME/ctx/catalog``, else
    ``~/.local/share/ctx/catalog``."""
    explicit = os.environ.get("CTX_CATALOG_HOME", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "ctx" / "catalog"
    return Path.home() / ".local" / "share" / "ctx" / "catalog"


# ------------------------------------------------------------ frontmatter
def _unquote(value: str) -> str:
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        inner = v[1:-1]
        return inner.replace("''", "'") if v[0] == "'" else inner.replace('\\"', '"')
    return v


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """(top-level scalar keys, body) of a ``---``-fenced YAML-ish header.

    Handles ``key: value``, quoted values, and ``>``/``|`` block scalars
    (folded to one line / kept with newlines). Nested mappings and lists are
    skipped — the catalog needs only ``name`` and ``description``. A file
    with no header is all body.
    """
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end == -1:
        return {}, text
    head = text[3:end].strip("\n")
    after = text[end + 4:]
    body = after.split("\n", 1)[1] if "\n" in after else ""
    meta: dict[str, str] = {}
    lines = head.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line.strip() or line.lstrip().startswith("#") or line[:1] in " \t-":
            continue
        key, sep, rest = line.partition(":")
        if not sep or not _IDENT_RE.match(key.strip().replace("-", "_")):
            continue
        key = key.strip()
        rest = rest.strip()
        if rest[:1] in (">", "|"):
            block: list[str] = []
            while i < len(lines) and (not lines[i].strip() or lines[i][:1] in " \t"):
                block.append(lines[i].strip())
                i += 1
            if rest[0] == ">":
                meta[key] = " ".join(b for b in block if b)
            else:
                meta[key] = "\n".join(block).strip("\n")
        elif rest:
            meta[key] = _unquote(rest)
        else:
            # a nested mapping or list: skip its indented lines
            while i < len(lines) and (not lines[i].strip() or lines[i][:1] in " \t-"):
                i += 1
    return meta, body


# ------------------------------------------------------------------ terms
def _stem(word: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    return word


def tokens(text: str) -> list[str]:
    """Lower-cased, stop-word-free, lightly stemmed word tokens."""
    return [_stem(t) for t in _TOKEN_RE.findall(text.lower()) if t not in _STOP]


def _unique(seq: Iterable[str], cap: int) -> list[str]:
    seen: dict[str, None] = {}
    for item in seq:
        if item not in seen:
            seen[item] = None
            if len(seen) >= cap:
                break
    return list(seen)


def _masked(text: str) -> str:
    """Secrets replaced by their markers BEFORE the text is case-folded into
    terms or clipped into a summary: a lower-cased or cut credential no
    longer matches the emission pass (textutil.redact_before_transform)."""
    from ctx.textutil import redact_before_transform

    return redact_before_transform(text, cap=len(text) + 1)


def _summary(text: str) -> str:
    from ctx.textutil import clip_redacting

    flat = " ".join(text.split())
    if len(flat) <= _SUMMARY_CHARS:
        return flat
    return clip_redacting(flat, _SUMMARY_CHARS - 1).rstrip() + "…"


# ------------------------------------------------------------------ roots
def _host_roots(workspace: Path, home: Path | None) -> list[tuple[str, str, Path]]:
    """``ctx.surface.skill_roots`` as (origin, scope, path) — imported lazily
    so this module never pays for surface.py unless an index is built."""
    try:
        from ctx import surface
    except ImportError:  # pragma: no cover - surface.py ships with ctx
        return []
    fn = getattr(surface, "skill_roots", None)
    if fn is None:
        return []
    out = []
    for root in fn(Path(workspace), home):
        out.append((str(root.host), str(root.scope), Path(root.path)))
    return out


def _read_head(path: Path, limit: int) -> str | None:
    try:
        with path.open("rb") as fh:
            data = fh.read(limit)
    except OSError:
        return None
    return data.decode("utf-8", "replace")


def _skill_dirs(root: Path) -> list[Path]:
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    return [p for p in entries if not p.name.startswith(".") and (p / "SKILL.md").is_file()]


def _skill_card(path: Path, origin: str, scope: str, *, dir_name: str) -> dict[str, Any] | None:
    text = _read_head(path, _HEAD_BYTES)
    if text is None:
        return None
    meta, _body = parse_frontmatter(text)
    name = (meta.get("name") or dir_name).strip()
    if not _NAME_RE.match(name):
        name = dir_name
    if not _NAME_RE.match(name):
        return None
    description = _masked(meta.get("description", ""))
    extra = _masked(" ".join(meta.get(k, "") for k in ("keywords", "tags", "when_to_use")))
    return {
        "schema": CARD_SCHEMA,
        "id": f"{origin}:{scope}:{name}",
        "name": name,
        "kind": "skill",
        "origin": origin,
        "scope": scope,
        "path": str(path),
        "summary": _summary(description),
        "terms": _unique(tokens(description + " " + extra), _MAX_TERMS),
    }


def _load_record(path: Path) -> dict[str, Any] | None:
    """A ``ctx.sdk.server/v1`` record, or None when it is not one. Fails
    closed: an unknown schema, a bad name, or a module outside ``ctx_sdk``
    is skipped, never guessed at."""
    try:
        if path.stat().st_size > _RECORD_BYTES:
            return None
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("schema") != SERVER_SCHEMA:
        return None
    name = doc.get("name")
    module = doc.get("module")
    if not isinstance(name, str) or not _NAME_RE.match(name):
        return None
    if not isinstance(module, str) or not module.startswith("ctx_sdk."):
        return None
    leaf = module[len("ctx_sdk."):]
    if not _IDENT_RE.match(leaf):
        return None
    tools = doc.get("tools")
    doc["tools"] = [t for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)] if isinstance(tools, list) else []
    return doc


def _sdk_card(record: dict[str, Any], record_path: Path, skill_md: Path | None) -> dict[str, Any]:
    server = record["name"]
    leaf = record["module"][len("ctx_sdk."):]
    tools = record["tools"]
    name = f"mcp-{server}"
    description = ""
    path = record_path
    if skill_md is not None:
        text = _read_head(skill_md, _HEAD_BYTES) or ""
        meta, _ = parse_frontmatter(text)
        description = meta.get("description", "")
        path = skill_md
    if not description:
        description = (
            f"Python SDK for the {server} MCP server ({len(tools)} tools): "
            + ", ".join(str(t["name"]) for t in tools[:12])
        )
    description = _masked(description)
    tool_text = _masked(" ".join(
        f"{t['name']} {t.get('description') or ''} {' '.join(map(str, t.get('terms') or []))}"
        for t in tools
    ))
    return {
        "schema": CARD_SCHEMA,
        "id": f"generated:catalog:{name}",
        "name": name,
        "kind": "mcp_sdk",
        "origin": "generated",
        "scope": "catalog",
        "path": str(path),
        "summary": _summary(description),
        "terms": _unique(tokens(description + " " + tool_text), _MAX_TERMS),
        "server": server,
        "sdk_import": f"from ctx_sdk import {leaf}",
        "tools": [str(t["name"]) for t in tools],
        "_record": str(record_path),
        "_tool_text": tool_text,
    }


def _sources(workspace: Path, home: Path | None):
    """Yield candidate cards in precedence order (earlier wins an id)."""
    for origin, scope, root in _host_roots(workspace, home):
        for d in _skill_dirs(root):
            card = _skill_card(d / "SKILL.md", origin, scope, dir_name=d.name)
            if card:
                yield card
    cat = catalog_home()
    for d in _skill_dirs(cat / "skills"):
        card = _skill_card(d / "SKILL.md", "catalog", "catalog", dir_name=d.name.split("--", 1)[-1])
        if card:
            card["quarantined_from"] = d.name.split("--", 1)[0] if "--" in d.name else None
            yield card
    sdk = cat / "sdk"
    records: dict[str, tuple[dict[str, Any], Path]] = {}
    servers = sdk / "servers"
    try:
        record_files = sorted(servers.glob("*.json"))
    except OSError:
        record_files = []
    for rp in record_files:
        rec = _load_record(rp)
        if rec is not None and rec["name"] not in records:
            records[rec["name"]] = (rec, rp)
    for d in _skill_dirs(sdk / "skills"):
        server = d.name[4:] if d.name.startswith("mcp-") else None
        if server in records:
            rec, rp = records.pop(server)
            yield _sdk_card(rec, rp, d / "SKILL.md")
        else:
            card = _skill_card(d / "SKILL.md", "generated", "catalog", dir_name=d.name)
            if card:
                yield card
    for server in sorted(records):
        rec, rp = records[server]
        yield _sdk_card(rec, rp, None)


def build_index(workspace, home: Path | None = None) -> list[dict[str, Any]]:
    """Every card, deduplicated by id in precedence order, sorted by id.

    A card that won an id over other files lists their paths in
    ``shadowed`` so duplicates are visible rather than silently dropped.
    """
    kept: dict[str, dict[str, Any]] = {}
    for card in _sources(Path(workspace), home):
        prior = kept.get(card["id"])
        if prior is not None:
            prior.setdefault("shadowed", []).append(card["path"])
            continue
        if len(kept) >= _MAX_CARDS:
            break
        kept[card["id"]] = card
    return [kept[k] for k in sorted(kept)]


def public_card(card: dict[str, Any]) -> dict[str, Any]:
    """The card without index-private fields (leading underscore)."""
    return {k: v for k, v in card.items() if not k.startswith("_")}


# ---------------------------------------------------------------- ranking
def _doc_tokens(card: dict[str, Any]) -> list[str]:
    name = tokens(card["name"].replace("-", " ").replace("_", " "))
    doc = name * 3 + tokens(card["summary"]) + list(card.get("terms") or [])
    if card.get("kind") == "mcp_sdk":
        doc += [t for tool in card.get("tools") or [] for t in tokens(tool.replace("_", " "))] * 2
        doc += tokens(card.get("_tool_text") or "")
    return doc


def rank(cards: list[dict[str, Any]], query: str, limit: int = 8) -> list[dict[str, Any]]:
    """BM25 (k1=1.2, b=0.75) over the cards; score desc, then id asc.
    Cards scoring zero are not results."""
    q = _unique(tokens(query), 32)
    if not q:
        raise SkillCatalogError("skill search needs a query with at least one word")
    docs = [_doc_tokens(c) for c in cards]
    n = len(docs)
    if n == 0:
        return []
    avg = sum(len(d) for d in docs) / n or 1.0
    df = {t: sum(1 for d in docs if t in d) for t in q}
    k1, b = 1.2, 0.75
    scored = []
    for card, doc in zip(cards, docs):
        score = 0.0
        length = len(doc) or 1
        for t in q:
            tf = doc.count(t)
            if not tf:
                continue
            idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
            score += idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * length / avg))
        if score > 0:
            scored.append((round(score, 4), card))
    scored.sort(key=lambda sc: (-sc[0], sc[1]["id"]))
    out = []
    for score, card in scored[: max(0, int(limit))]:
        row = public_card(card)
        row["score"] = score
        out.append(row)
    return out


def search(workspace, query: str, limit: int = 8, *, home: Path | None = None) -> list[dict[str, Any]]:
    """Top ``limit`` cards for ``query`` (deterministic; see :func:`rank`)."""
    return rank(build_index(workspace, home), query, limit)


# ------------------------------------------------------------------- load
def _resolve(cards: list[dict[str, Any]], skill_id: str) -> dict[str, Any]:
    by_id = {c["id"]: c for c in cards}
    if skill_id in by_id:
        return by_id[skill_id]
    named = [c for c in cards if c["name"] == skill_id]
    if len(named) == 1:
        return named[0]
    if len(named) > 1:
        raise SkillCatalogError(
            f"{skill_id!r} names {len(named)} skills; pass an id: "
            + ", ".join(c["id"] for c in named)
        )
    import difflib

    close = difflib.get_close_matches(skill_id, list(by_id) + [c["name"] for c in cards], n=3, cutoff=0.5)
    hint = f" (did you mean: {', '.join(close)}?)" if close else ""
    raise SkillCatalogError(f"unknown skill {skill_id!r}{hint}; find one with `ctx skill search <words>`")


_PY_TYPES = {"string": "str", "integer": "int", "number": "float", "boolean": "bool",
             "array": "list", "object": "dict", "null": "None"}


def _py_type(schema: Any) -> str:
    if not isinstance(schema, dict):
        return "Any"
    t = schema.get("type")
    if isinstance(t, list):
        names = [_PY_TYPES.get(x, "Any") for x in t if isinstance(x, str)]
        return " | ".join(names) if names else "Any"
    return _PY_TYPES.get(t, "Any") if isinstance(t, str) else "Any"


def tool_signature(module_leaf: str, tool: dict[str, Any]) -> str:
    """Use the generator's exact aliases and distinguish omission from JSON null."""
    from ctx.mcp_sdk import tool_params

    py_name = tool.get("py_name") if isinstance(tool.get("py_name"), str) else None
    py_name = py_name if py_name and _IDENT_RE.match(py_name) else re.sub(r"\W", "_", str(tool["name"]))
    params = [f"{name}: {annotation.replace('_Any', 'Any')}" + ("" if required else " = ...")
              for name, _, annotation, required, _ in tool_params(tool)]
    confirm = bool(tool.get("confirm_required", not tool.get("read_only", False)))
    if confirm:
        params.append("confirm=True")
    sig = f"{module_leaf}.{py_name}(" + (("*, " + ", ".join(params)) if params else "") + ")"
    kind = "mutation — confirm=True required" if confirm else "read-only"
    if tool.get("destructive"):
        kind += ", destructive"
    # Advertised hints only. Keep the complete schema in the SDK record, off
    # the resident prompt. Do not turn it into an unverified runtime type.
    output = tool.get("outputSchema")
    if isinstance(output, dict):
        fields = output.get("properties")
        if isinstance(fields, dict) and fields:
            keys = sorted(k for k in fields if _IDENT_RE.fullmatch(k) and len(k) <= 64)
            shown = [f"{key}: {_py_type(fields[key])}" for key in keys[:8]]
            if len(shown) < len(fields):
                shown.append("…")
            kind += ", declared output {" + ", ".join(shown) + "}"
        else:
            kind += f", declared output {_py_type(output)}"
    return f"{sig}  # {kind}"


def _sdk_recipe(card: dict[str, Any]) -> str:
    leaf = card["sdk_import"].rsplit(" ", 1)[-1]
    rec = _load_record(Path(card["_record"])) or {"tools": []}
    lines = [
        card["sdk_import"],
        f"# run inside `ctx py '<script>'`; tools of {card['server']}:",
    ]
    lines += [tool_signature(leaf, t) for t in rec["tools"]]
    keys = [k for k in rec.get("env_keys") or [] if isinstance(k, str)]
    if keys:
        lines.append("# env keys (values resolved at call time, never stored): " + ", ".join(keys))
    return "\n".join(lines)


def _resource_files(skill_md: Path) -> list[str]:
    base = skill_md.parent
    out: list[str] = []
    try:
        for p in sorted(base.rglob("*")):
            if len(out) >= _MAX_FILES_LISTED:
                break
            if p.is_file() and p.name != "SKILL.md" and not any(
                part.startswith(".") for part in p.relative_to(base).parts
            ):
                out.append(str(p.relative_to(base)))
    except OSError:
        pass
    return out


def load(workspace, skill_id: str, *, home: Path | None = None) -> dict[str, Any]:
    """``{"card", "body", "recipe", "files"}`` for one id (or unique name)."""
    if not isinstance(skill_id, str) or not skill_id.strip():
        raise SkillCatalogError("skill load needs an id from `ctx skill search`")
    card = _resolve(build_index(workspace, home), skill_id.strip())
    path = Path(card["path"])
    body = ""
    files: list[str] = []
    if path.name == "SKILL.md":
        text = _read_head(path, _BODY_BYTES)
        if text is None:
            raise SkillCatalogError(f"cannot read {path}")
        _meta, body = parse_frontmatter(text)
        files = _resource_files(path)
    recipe = _sdk_recipe(card) if card.get("kind") == "mcp_sdk" else None
    if card.get("kind") == "mcp_sdk" and not body.strip():
        body = card["summary"]
    return {"card": public_card(card), "body": body.strip("\n"), "recipe": recipe, "files": files}


# -------------------------------------------------------------- rendering
def render_search(query: str, results: list[dict[str, Any]], total: int) -> str:
    head = f"[ctx skill search {query!r} · {len(results)} of {total} cards]"
    if not results:
        return head + "\nno match; try other words, or `ctx skill list`"
    lines = [head]
    for i, r in enumerate(results, 1):
        extra = f" · {r['sdk_import']}" if r.get("kind") == "mcp_sdk" else ""
        lines.append(f"{i}. {r['id']}  ({r['kind']}, {r['score']}){extra}")
        if r.get("summary"):
            lines.append(f"   {r['summary']}")
    lines += ["next:", f"  ctx skill load {results[0]['id']}"]
    return "\n".join(lines)


def render_load(doc: dict[str, Any]) -> str:
    card = doc["card"]
    lines = [f"[ctx skill load {card['id']} · {card['kind']} · {card['path']}]"]
    if card.get("shadowed"):
        lines.append("shadowed: " + ", ".join(card["shadowed"]))
    if doc.get("recipe"):
        lines += ["recipe:", doc["recipe"], ""]
    if doc.get("body"):
        lines += [doc["body"]]
    if doc.get("files"):
        lines += ["", "files (read on demand): " + ", ".join(doc["files"])]
    return "\n".join(lines)


def rest_of(doc: dict[str, Any]) -> str:
    """Where the remainder of a clipped ``load`` lives (shown only when the
    result budget actually cut it)."""
    return f"read {doc['card']['path']} by explicit line ranges"


def render_list(cards: list[dict[str, Any]]) -> str:
    from ctx.textutil import clip_redacting

    lines = [f"[ctx skill list · {len(cards)} cards · catalog {catalog_home()}]"]
    for c in cards:
        lines.append(f"{c['id']}  ({c['kind']})  {clip_redacting(c['summary'], 80)}")
        for s in c.get("shadowed") or []:
            lines.append(f"  shadowed: {s}")
    return "\n".join(lines)
