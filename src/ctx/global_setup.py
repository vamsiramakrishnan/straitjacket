"""User-global setup (`ctx setup --global`) and repo git-exclude helpers.

Installs ctx-harness once per user across all repositories:
- Global Antigravity hooks (`~/.gemini/config/hooks.json`)
- Global Antigravity MCP config (`~/.gemini/antigravity-cli/mcp_config.json`)
- Global Antigravity statusLine (`~/.gemini/antigravity-cli/settings.json`)
- Global private-ledger default (`~/.config/ctx/config.toml` -> `[store] ledgers = "private"`)
- Global Antigravity skill (`~/.gemini/skills/ctx-harness/SKILL.md`)

Also provides `apply_git_exclude(workspace_root)` for `ctx setup --git-exclude`
so repo-scoped installs never dirty `git status` in external repositories.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
import tomllib
from pathlib import Path

from ctx.installer import _template_dir, install_antigravity_statusline
from ctx.launchform import UnsafeWrite, write_safely
from ctx.sessiondir import global_config_path

_GIT_EXCLUDE_MARKER = "# ctx-harness (added by ctx setup --git-exclude)"
_GIT_EXCLUDE_ENTRIES = (
    ".agents/plugins/ctx-harness/",
    "ctx.toml",
    ".ctxignore",
    ".ctx/",
    ".ctx-session-reads/",
    ".ctx-surface/",
)

_GLOBAL_SKILL_MARKER = "<!-- managed-by: ctx-setup-global -->"

_GLOBAL_SKILL_MD = """---
name: ctx-harness
description: >-
  Default context sidecar (straitjacket / ctx) for coding, repository exploration,
  symbol/LSP navigation, refactoring, testing, builds, log/file analysis, and
  shell command execution across every project.
---
<!-- managed-by: ctx-setup-global -->

# ctx-harness (straitjacket)

Use `ctx` as the default context sidecar for all codebase exploration, shell
commands, builds, tests, and edits:

- **Explore in 1 round**: `ctx pack`, `ctx ask`, `ctx map`, `ctx callers`, `ctx impact`
- **Lossless command capture**: `ctx run <cmd>`, `ctx seq ...`, `ctx py ...`
- **Bounded retrieval**: `ctx search <query>`, `ctx get <ref>`, `ctx stats`
- **Semantic & AST ops**: `ctx lsp ...`, `ctx plan ...`, `ctx edit ...`
- **Health & tools**: `ctx doctor --antigravity`, `ctx tools status`
"""

_STORE_HEADER_RE = re.compile(r"^\s*\[\s*store\s*\]\s*(?:#.*)?$")


class _UnreadableConfig(Exception):
    """Raised when an existing global config file cannot be parsed safely."""


def _symlink_refusal(path: Path, root: Path) -> str | None:
    """Return a refusal reason if ``path`` is a symlink or any parent directory
    between ``root`` and ``path`` is a symlink resolving outside ``root``."""
    if path.is_symlink():
        return f"{path} is a symlink"
    root_real = Path(os.path.realpath(root))
    try:
        rel = path.parent.relative_to(root)
    except ValueError:
        return None
    cur = Path(root)
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            target_real = Path(os.path.realpath(cur))
            try:
                target_real.relative_to(root_real)
            except ValueError:
                return f"{cur} is a symlink escaping {root}"
    return None


def _read_json_obj_strict(path: Path) -> dict:
    if not path.exists():
        return {}
    if not path.is_file():
        raise _UnreadableConfig(f"{path.name} is not a regular file")
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise _UnreadableConfig(
            f"{path.name} could not be read ({type(exc).__name__})"
        ) from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise _UnreadableConfig(
            f"{path.name} is not valid JSON (line {exc.lineno}, column {exc.colno}: {exc.msg})"
        ) from exc
    if not isinstance(data, dict):
        raise _UnreadableConfig(
            f"{path.name} contains a JSON {type(data).__name__}, not an object"
        )
    return data


def _write_json_obj(path: Path, data: dict, *, root: Path) -> None:
    write_safely(path, json.dumps(data, indent=2) + "\n", root=root)


def _substitute_placeholders(value, quoted_exe: str):
    """Recursively substitute ``{{CTX_EXECUTABLE}}`` / ``{{CTX_EXE}}`` inside
    decoded JSON string values so quotes/spaces in ``exe`` stay valid JSON and
    valid shell commands."""
    if isinstance(value, str):
        return (
            value.replace("{{CTX_EXECUTABLE}}", quoted_exe)
            .replace("{{CTX_EXE}}", quoted_exe)
        )
    if isinstance(value, list):
        return [_substitute_placeholders(item, quoted_exe) for item in value]
    if isinstance(value, dict):
        return {k: _substitute_placeholders(v, quoted_exe) for k, v in value.items()}
    return value


def _is_ctx_antigravity_command(command: object, exe: str = "") -> bool:
    """True only for ctx-owned ``<ctx> hook antigravity [<stage>]`` commands."""
    if not isinstance(command, str) or not command.strip():
        return False
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return False
    if any(t and all(c in "();<>|&" for c in t) for t in tokens):
        return False
    if len(tokens) >= 4 and tokens[-3:-1] == ["hook", "antigravity"] and not tokens[-1].startswith("-"):
        prefix = tokens[:-3]
    elif len(tokens) >= 3 and tokens[-2:] == ["hook", "antigravity"]:
        prefix = tokens[:-2]
    else:
        return False
    if len(prefix) == 1:
        base = os.path.basename(prefix[0])
        if base in ("ctx", "ctx.exe", "ctx-hook-native"):
            return True
        if exe and prefix[0] == exe:
            return True
        return False
    if prefix[1:] in (["-m", "ctx"], ["-P", "-m", "ctx"]):
        return os.path.basename(prefix[0]).startswith("python")
    return False


def _strip_ctx_antigravity_entries(entries: list, exe: str) -> list:
    """Remove only ctx-owned Antigravity hook entries, preserving unrelated user
    hooks (such as ``ctx-webhook-notify``)."""
    kept: list = []
    for entry in entries:
        if not isinstance(entry, dict):
            kept.append(entry)
            continue
        nested = entry.get("hooks")
        if isinstance(nested, list):
            if not nested:
                kept.append(entry)
                continue
            remaining = [
                h for h in nested
                if not (isinstance(h, dict) and _is_ctx_antigravity_command(h.get("command"), exe))
            ]
            if not remaining:
                continue
            if len(remaining) == len(nested):
                kept.append(entry)
            else:
                updated = dict(entry)
                updated["hooks"] = remaining
                kept.append(updated)
            continue
        if _is_ctx_antigravity_command(entry.get("command"), exe):
            continue
        kept.append(entry)
    return kept


def _install_global_hooks(exe: str, home: Path, *, dry_run: bool = False) -> str:
    hooks_path = home / ".gemini" / "config" / "hooks.json"
    why = _symlink_refusal(hooks_path, home)
    if why:
        return f"global hooks: refused {hooks_path} ({why}); did not modify"
    try:
        existing = _read_json_obj_strict(hooks_path)
    except _UnreadableConfig as exc:
        return f"global hooks: refused {hooks_path} ({exc}); did not modify"

    if "hooks" in existing and existing["hooks"] is not None and not isinstance(existing["hooks"], dict):
        return (
            f"global hooks: refused {hooks_path} "
            f"(its 'hooks' value is a JSON {type(existing['hooks']).__name__}, not an object); did not modify"
        )

    tpl_path = _template_dir("antigravity", sentinel="hooks.json") / "hooks.json"
    raw_template = json.loads(tpl_path.read_text(encoding="utf-8"))
    template_hooks = _substitute_placeholders(raw_template, shlex.quote(exe))

    merged = dict(existing)
    existing_hooks = merged.get("hooks") if isinstance(merged.get("hooks"), dict) else {}
    if isinstance(template_hooks.get("ctx-harness"), dict):
        tpl_map = template_hooks["ctx-harness"]
    elif isinstance(template_hooks.get("hooks"), dict):
        tpl_map = template_hooks["hooks"]
    else:
        tpl_map = template_hooks
    new_hooks = dict(existing_hooks)
    for event, entries in tpl_map.items():
        if not isinstance(entries, list):
            continue
        existing_event = new_hooks.get(event)
        if existing_event is not None and not isinstance(existing_event, list):
            return (
                f"global hooks: refused {hooks_path} "
                f"(its 'hooks.{event}' value is a JSON {type(existing_event).__name__}, not an array); did not modify"
            )
        cur = _strip_ctx_antigravity_entries(list(existing_event or []), exe)
        cur.extend(entries)
        new_hooks[event] = cur
    merged["hooks"] = new_hooks

    if not dry_run:
        try:
            _write_json_obj(hooks_path, merged, root=home)
        except UnsafeWrite as exc:
            return f"global hooks: refused {hooks_path} ({exc}); did not modify"
    return f"global hooks: {hooks_path}" + (" (dry-run)" if dry_run else " (updated)")


def _install_global_mcp(exe: str, home: Path, *, dry_run: bool = False) -> str:
    mcp_path = home / ".gemini" / "antigravity-cli" / "mcp_config.json"
    why = _symlink_refusal(mcp_path, home)
    if why:
        return f"global mcp: refused {mcp_path} ({why}); did not modify"
    try:
        existing = _read_json_obj_strict(mcp_path)
    except _UnreadableConfig as exc:
        return f"global mcp: refused {mcp_path} ({exc}); did not modify"

    if (
        "mcpServers" in existing
        and existing["mcpServers"] is not None
        and not isinstance(existing["mcpServers"], dict)
    ):
        return (
            f"global mcp: refused {mcp_path} "
            f"(its 'mcpServers' value is a JSON {type(existing['mcpServers']).__name__}, not an object); did not modify"
        )

    servers = dict(existing.get("mcpServers") or {})
    servers["ctx"] = {"command": exe, "args": ["mcp"]}
    existing["mcpServers"] = servers
    if not dry_run:
        try:
            _write_json_obj(mcp_path, existing, root=home)
        except UnsafeWrite as exc:
            return f"global mcp: refused {mcp_path} ({exc}); did not modify"
    return f"global mcp: {mcp_path}" + (" (dry-run)" if dry_run else " (updated)")


def _matches_expected_toml(candidate: str, expected: dict) -> bool:
    try:
        return tomllib.loads(candidate) == expected
    except tomllib.TOMLDecodeError:
        return False


def _update_store_ledgers_toml(text: str, parsed: dict) -> str | None:
    existing_store = parsed.get("store")
    expected = dict(parsed)
    expected["store"] = {
        **(existing_store if isinstance(existing_store, dict) else {}),
        "ledgers": "private",
    }

    if "store" not in parsed:
        prefix = text
        if prefix and not prefix.endswith("\n"):
            prefix += "\n"
        sep = "\n" if prefix else ""
        candidate = f'{prefix}{sep}[store]\nledgers = "private"\n'
        return candidate if _matches_expected_toml(candidate, expected) else None

    lines = text.splitlines(keepends=True)
    for idx, line in enumerate(lines):
        if _STORE_HEADER_RE.match(line.rstrip("\r\n")):
            nl = "\r\n" if line.endswith("\r\n") else "\n"
            if not line.endswith(("\n", "\r")):
                inserted = [line + nl, f'ledgers = "private"{nl}']
            else:
                inserted = [line, f'ledgers = "private"{nl}']
            candidate = "".join([*lines[:idx], *inserted, *lines[idx + 1:]])
            if _matches_expected_toml(candidate, expected):
                return candidate

    prefix = text
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    sep = "\n" if prefix else ""
    for candidate in (
        f'{prefix}{sep}[store]\nledgers = "private"\n',
        f'store.ledgers = "private"\n{text}',
    ):
        if _matches_expected_toml(candidate, expected):
            return candidate
    return None


def _install_global_config(home: Path, *, dry_run: bool = False) -> str:
    if home == Path.home():
        cfg_path = Path(global_config_path())
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        cfg_root = Path(xdg) if xdg else home
    else:
        cfg_path = home / ".config" / "ctx" / "config.toml"
        cfg_root = home

    why = _symlink_refusal(cfg_path, cfg_root)
    if why:
        return f"global config: refused {cfg_path} ({why}); did not modify"

    if cfg_path.exists():
        if not cfg_path.is_file():
            return f"global config: refused {cfg_path} (not a regular file); did not modify"
        try:
            text = cfg_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return f"global config: refused {cfg_path} (could not read: {type(exc).__name__}); did not modify"
        try:
            parsed = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            return f"global config: refused {cfg_path} (not valid TOML: {exc}); did not modify"

        store_tbl = parsed.get("store")
        if store_tbl is not None and not isinstance(store_tbl, dict):
            return f"global config: refused {cfg_path} ('store' is not a table); did not modify"
        if isinstance(store_tbl, dict) and "ledgers" in store_tbl:
            existing_val = store_tbl["ledgers"]
            if existing_val == "private":
                return f"global config: {cfg_path} (ledgers = private)" + (" (dry-run)" if dry_run else "")
            return (
                f"global config: {cfg_path} (ledgers = {existing_val}; left unchanged)"
                + (" (dry-run)" if dry_run else "")
            )

        updated_text = _update_store_ledgers_toml(text, parsed)
        if updated_text is None:
            return f"global config: refused {cfg_path} (could not safely merge [store]); did not modify"
        text = updated_text
    else:
        text = '# Global ctx-harness configuration (written by `ctx setup --global`)\n[store]\nledgers = "private"\n'

    if not dry_run:
        try:
            write_safely(cfg_path, text, root=cfg_root)
        except UnsafeWrite as exc:
            return f"global config: refused {cfg_path} ({exc}); did not modify"
    return f"global config: {cfg_path} (ledgers = private)" + (" (dry-run)" if dry_run else "")


def _install_global_skill(home: Path, *, dry_run: bool = False, force: bool = False) -> str:
    skill_path = home / ".gemini" / "skills" / "ctx-harness" / "SKILL.md"
    why = _symlink_refusal(skill_path, home)
    if why:
        return f"global skill: refused {skill_path} ({why}); did not modify"
    if skill_path.exists() and not skill_path.is_file():
        return f"global skill: refused {skill_path} (not a regular file); did not modify"
    if skill_path.is_file() and not force:
        try:
            existing = skill_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            existing = ""
        if _GLOBAL_SKILL_MARKER not in existing:
            return f"global skill: {skill_path} (preserved existing; pass --force to overwrite)"
    if not dry_run:
        try:
            write_safely(skill_path, _GLOBAL_SKILL_MD, root=home)
        except UnsafeWrite as exc:
            return f"global skill: refused {skill_path} ({exc}); did not modify"
    return f"global skill: {skill_path}" + (" (dry-run)" if dry_run else " (synced)")


def install_global(
    exe: str | None = None,
    *,
    home: Path | None = None,
    dry_run: bool = False,
    force: bool = False,
) -> list[str]:
    """Install user-global hooks, MCP config, statusLine, private-ledger default,
    and global skill bundle."""
    resolved_exe = exe or shutil.which("ctx") or "ctx"
    target_home = home or Path.home()
    lines: list[str] = []
    lines.append(_install_global_hooks(resolved_exe, target_home, dry_run=dry_run))
    lines.append(_install_global_mcp(resolved_exe, target_home, dry_run=dry_run))
    settings_path = target_home / ".gemini" / "antigravity-cli" / "settings.json"
    why = _symlink_refusal(settings_path, target_home)
    if why:
        lines.append(f"global statusline: refused {settings_path} ({why}); did not modify")
    elif dry_run:
        lines.append(f"global statusline: {settings_path} (dry-run)")
    else:
        lines.append(install_antigravity_statusline(resolved_exe, settings_path=settings_path))
    lines.append(_install_global_config(target_home, dry_run=dry_run))
    lines.append(_install_global_skill(target_home, dry_run=dry_run, force=force))
    lines.append("next: run `ctx tools install --auto` to install ast-grep, semgrep, LSPs, and SCIP indexers")
    return lines


#: User skill roots the hierarchical global setup empties (W1 SkillRoot hosts).
_HIERARCHICAL_GLOBAL_HOSTS = ("antigravity", "agents")


def quarantine_global_skills(*, home: Path | None = None, dry_run: bool = False) -> list[str]:
    """``ctx setup --global --hierarchical``: move every non-kernel skill in
    ``~/.gemini/skills`` and ``~/.agents/skills`` into the ctx catalog
    (``quarantine(mode="persistent")``), where they stay reachable through
    ``ctx skill search``. Reversible with ``ctx surface restore``."""
    from ctx import surface_quarantine as sq
    from ctx.surface import skill_roots

    target_home = home or Path.home()
    roots = [r for r in skill_roots(target_home, home=target_home)
             if r.scope == "user" and r.host in _HIERARCHICAL_GLOBAL_HOSTS]
    if dry_run:
        names = [f"{r.host}:{d.name}" for r in roots for d in sorted(Path(r.path).iterdir())
                 if d.is_dir() and (d / "SKILL.md").is_file() and d.name not in sq.KERNEL_SKILLS
                 and not d.name.startswith(".")]
        return [(f"hierarchical: would move {len(names)} skill(s) to {sq.catalog_home() / 'skills'}"
                 + (f" ({', '.join(names)})" if names else "") + " (dry-run)")]
    results = sq.quarantine(roots, mode="persistent")
    moved = [r for r in results if r["status"] == "moved"]
    lines = [(f"hierarchical: moved {len(moved)} skill(s) to {sq.catalog_home() / 'skills'} "
              f"(kept {', '.join(sorted(sq.KERNEL_SKILLS))}); ledger {sq.ledger_path()}")]
    lines += [line for line in sq.render([r for r in results if r["status"] != "moved"],
                                         verb="quarantine") if "nothing to" not in line]
    lines.append("undo: ctx surface restore")
    return lines


def _resolve_git_dir(workspace_root: Path) -> Path | None:
    dot_git = workspace_root / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            first = dot_git.read_text(encoding="utf-8").splitlines()[0].strip()
            if first.startswith("gitdir:"):
                raw = first.split(":", 1)[1].strip()
                p = Path(raw)
                return p if p.is_absolute() else (workspace_root / p).resolve()
        except (OSError, IndexError):
            return None
    return None


def apply_git_exclude(workspace_root: Path) -> str | None:
    """Append ctx-harness repo-local paths to ``.git/info/exclude`` so
    ``git status`` stays clean in external repositories."""
    git_dir = _resolve_git_dir(workspace_root)
    if git_dir is None:
        return None
    exclude_path = git_dir / "info" / "exclude"
    refusal = _symlink_refusal(exclude_path, git_dir)
    if refusal is not None:
        raise UnsafeWrite(refusal)
    exclude_path.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_path.read_text(encoding="utf-8") if exclude_path.is_file() else ""
    existing_lines = {line.strip() for line in existing.splitlines()}
    missing = [entry for entry in _GIT_EXCLUDE_ENTRIES if entry not in existing_lines]
    if not missing:
        return f"git exclude: {exclude_path} (already clean)"
    chunk = ""
    if existing and not existing.endswith("\n"):
        chunk += "\n"
    if _GIT_EXCLUDE_MARKER not in existing_lines:
        chunk += f"{_GIT_EXCLUDE_MARKER}\n"
    for entry in missing:
        chunk += f"{entry}\n"
    write_safely(exclude_path, existing + chunk, root=git_dir)
    return f"git exclude: {exclude_path} (+{len(missing)} entries)"
