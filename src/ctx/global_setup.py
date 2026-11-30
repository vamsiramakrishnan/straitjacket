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
import shutil
import sys
from pathlib import Path

from ctx.installer import _template_dir, install_antigravity_statusline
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

_GLOBAL_SKILL_MD = """---
name: ctx-harness
description: >-
  Default context sidecar (straitjacket / ctx) for coding, repository exploration,
  symbol/LSP navigation, refactoring, testing, builds, log/file analysis, and
  shell command execution across every project.
---

# ctx-harness (straitjacket)

Use `ctx` as the default context sidecar for all codebase exploration, shell
commands, builds, tests, and edits:

- **Explore in 1 round**: `ctx pack`, `ctx ask`, `ctx map`, `ctx callers`, `ctx impact`
- **Lossless command capture**: `ctx run <cmd>`, `ctx seq ...`, `ctx py ...`
- **Bounded retrieval**: `ctx search <query>`, `ctx get <ref>`, `ctx stats`
- **Semantic & AST ops**: `ctx lsp ...`, `ctx plan ...`, `ctx edit ...`
- **Health & tools**: `ctx doctor --antigravity`, `ctx tools status`
"""


def _read_json_obj(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_json_obj(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _install_global_hooks(exe: str, home: Path, *, dry_run: bool = False) -> str:
    hooks_path = home / ".gemini" / "config" / "hooks.json"
    tpl_path = _template_dir("antigravity", sentinel="hooks.json") / "hooks.json"
    rendered_text = (
        tpl_path.read_text(encoding="utf-8")
        .replace("{{CTX_EXECUTABLE}}", exe)
        .replace("{{CTX_EXE}}", exe)
    )
    template_hooks = json.loads(rendered_text)

    existing = _read_json_obj(hooks_path)
    merged = dict(existing)
    # Merge hook event arrays without duplicating ctx-harness entries.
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
        cur = list(new_hooks.get(event, [])) if isinstance(new_hooks.get(event), list) else []
        # Remove any stale ctx-harness entries before appending fresh ones.
        cur = [e for e in cur if "ctx" not in json.dumps(e) or "hook" not in json.dumps(e)]
        cur.extend(entries)
        new_hooks[event] = cur
    merged["hooks"] = new_hooks

    if not dry_run:
        _write_json_obj(hooks_path, merged)
    return f"global hooks: {hooks_path}" + (" (dry-run)" if dry_run else " (updated)")


def _install_global_mcp(exe: str, home: Path, *, dry_run: bool = False) -> str:
    mcp_path = home / ".gemini" / "antigravity-cli" / "mcp_config.json"
    existing = _read_json_obj(mcp_path)
    servers = existing.get("mcpServers") if isinstance(existing.get("mcpServers"), dict) else {}
    servers = dict(servers)
    servers["ctx"] = {"command": exe, "args": ["mcp"]}
    existing["mcpServers"] = servers
    if not dry_run:
        _write_json_obj(mcp_path, existing)
    return f"global mcp: {mcp_path}" + (" (dry-run)" if dry_run else " (updated)")


def _install_global_config(home: Path, *, dry_run: bool = False) -> str:
    cfg_path = Path(global_config_path()) if home == Path.home() else (home / ".config" / "ctx" / "config.toml")
    if cfg_path.is_file():
        text = cfg_path.read_text(encoding="utf-8")
        if "[store]" in text:
            if "ledgers" not in text:
                text = text.replace("[store]", '[store]\nledgers = "private"', 1)
        else:
            if text and not text.endswith("\n"):
                text += "\n"
            text += '\n[store]\nledgers = "private"\n'
    else:
        text = '# Global ctx-harness configuration (written by `ctx setup --global`)\n[store]\nledgers = "private"\n'
    if not dry_run:
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(text, encoding="utf-8")
    return f"global config: {cfg_path} (ledgers = private)" + (" (dry-run)" if dry_run else "")


def _install_global_skill(home: Path, *, dry_run: bool = False) -> str:
    skill_path = home / ".gemini" / "skills" / "ctx-harness" / "SKILL.md"
    if not dry_run:
        skill_path.parent.mkdir(parents=True, exist_ok=True)
        skill_path.write_text(_GLOBAL_SKILL_MD, encoding="utf-8")
    return f"global skill: {skill_path}" + (" (dry-run)" if dry_run else " (synced)")


def install_global(
    exe: str | None = None,
    *,
    home: Path | None = None,
    dry_run: bool = False,
) -> list[str]:
    """Install user-global hooks, MCP config, statusLine, private-ledger default,
    and global skill bundle."""
    resolved_exe = exe or shutil.which("ctx") or "ctx"
    target_home = home or Path.home()
    lines: list[str] = []
    lines.append(_install_global_hooks(resolved_exe, target_home, dry_run=dry_run))
    lines.append(_install_global_mcp(resolved_exe, target_home, dry_run=dry_run))
    settings_path = target_home / ".gemini" / "antigravity-cli" / "settings.json"
    if dry_run:
        lines.append(f"global statusline: {settings_path} (dry-run)")
    else:
        lines.append(install_antigravity_statusline(resolved_exe, settings_path=settings_path))
    lines.append(_install_global_config(target_home, dry_run=dry_run))
    lines.append(_install_global_skill(target_home, dry_run=dry_run))
    lines.append("next: run `ctx tools install --auto` to install ast-grep, semgrep, LSPs, and SCIP indexers")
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
    exclude_path.write_text(existing + chunk, encoding="utf-8")
    return f"git exclude: {exclude_path} (+{len(missing)} entries)"
