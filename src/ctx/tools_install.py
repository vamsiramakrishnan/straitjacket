"""Unified tool installer (`ctx tools install` and `ctx tools status`).

Replaces the multi-package-manager manual dance for reaching full ctx
capability:
- `ast-grep` via pure wheel (`uv tool install ast-grep-cli` / `pip install ast-grep-cli`)
- `semgrep` in an isolated tool environment (`uv tool install semgrep` / `pipx install semgrep`)
  so it never conflicts with shared-venv OpenTelemetry/FastAPI dependencies
- Matching LSP servers and SCIP indexers detected from repository languages
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


@dataclass(frozen=True)
class ToolSpec:
    name: str
    category: str          # "core" | "semgrep" | "lsp" | "scip"
    language: str | None   # None for language-agnostic tools
    bins: tuple[str, ...]
    installers: tuple[tuple[str, tuple[str, ...]], ...]  # (required_mgr, argv)
    note: str = ""


TOOL_CATALOG: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="ast-grep",
        category="core",
        language=None,
        bins=("ast-grep", "sg"),
        installers=(
            ("uv", ("uv", "tool", "install", "ast-grep-cli")),
            ("pipx", ("pipx", "install", "ast-grep-cli")),
            ("python3", (sys.executable, "-P", "-m", "pip", "install", "ast-grep-cli")),
        ),
        note="enables ast.rewrite.preview / ast.rewrite.apply",
    ),
    ToolSpec(
        name="semgrep",
        category="semgrep",
        language=None,
        bins=("semgrep",),
        installers=(
            ("uv", ("uv", "tool", "install", "semgrep")),
            ("pipx", ("pipx", "install", "semgrep")),
        ),
        note="isolated env avoids OpenTelemetry/FastAPI conflicts",
    ),
    ToolSpec(
        name="pyright",
        category="lsp",
        language="python",
        bins=("basedpyright-langserver", "pyright-langserver"),
        installers=(
            ("uv", ("uv", "tool", "install", "basedpyright")),
            ("npm", ("npm", "install", "-g", "pyright")),
        ),
        note="Python LSP",
    ),
    ToolSpec(
        name="typescript-language-server",
        category="lsp",
        language="typescript",
        bins=("typescript-language-server",),
        installers=(
            ("npm", ("npm", "install", "-g", "typescript-language-server", "typescript")),
        ),
        note="TypeScript/JavaScript LSP",
    ),
    ToolSpec(
        name="gopls",
        category="lsp",
        language="go",
        bins=("gopls",),
        installers=(
            ("go", ("go", "install", "golang.org/x/tools/gopls@latest")),
        ),
        note="Go LSP",
    ),
    ToolSpec(
        name="rust-analyzer",
        category="lsp",
        language="rust",
        bins=("rust-analyzer",),
        installers=(
            ("rustup", ("rustup", "component", "add", "rust-analyzer")),
        ),
        note="Rust LSP & SCIP",
    ),
    ToolSpec(
        name="clangd",
        category="lsp",
        language="c",
        bins=("clangd",),
        installers=(
            ("brew", ("brew", "install", "llvm")),
        ),
        note="C/C++ LSP (or `sudo apt-get install -y clangd`)",
    ),
    ToolSpec(
        name="scip-python",
        category="scip",
        language="python",
        bins=("scip-python",),
        installers=(
            ("npm", ("npm", "install", "-g", "@sourcegraph/scip-python")),
        ),
        note="Python SCIP indexer",
    ),
    ToolSpec(
        name="scip-typescript",
        category="scip",
        language="typescript",
        bins=("scip-typescript",),
        installers=(
            ("npm", ("npm", "install", "-g", "@sourcegraph/scip-typescript")),
        ),
        note="TypeScript SCIP indexer",
    ),
    ToolSpec(
        name="scip-go",
        category="scip",
        language="go",
        bins=("scip-go",),
        installers=(
            ("go", ("go", "install", "github.com/sourcegraph/scip-go/cmd/scip-go@latest")),
        ),
        note="Go SCIP indexer",
    ),
)

_EXT_TO_LANG: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "typescript",
    ".jsx": "typescript",
    ".mjs": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".c": "c",
    ".h": "c",
    ".cpp": "c",
    ".cc": "c",
    ".hpp": "c",
}

_SKIP_DIRS = {".git", "node_modules", "target", "dist", "build", ".venv", "venv", "__pycache__", ".ctx"}


def detect_repo_languages(workspace_root: Path, *, max_files: int = 2000) -> set[str]:
    """Detect programming languages present in ``workspace_root``."""
    langs: set[str] = set()
    if not workspace_root.is_dir():
        return langs
    seen = 0
    for dirpath, dirnames, filenames in os.walk(workspace_root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")]
        for fname in filenames:
            seen += 1
            ext = os.path.splitext(fname)[1].lower()
            lang = _EXT_TO_LANG.get(ext)
            if lang:
                langs.add(lang)
            if seen >= max_files:
                return langs
    return langs


def find_tool_binary(spec: ToolSpec, which: Callable[[str], str | None] = shutil.which) -> str | None:
    for b in spec.bins:
        found = which(b)
        if found:
            return found
    return None


def pick_installer(spec: ToolSpec, which: Callable[[str], str | None] = shutil.which) -> tuple[str, ...] | None:
    for mgr, argv in spec.installers:
        if mgr == "python3" or which(mgr):
            return argv
    return None


def select_tools(
    workspace_root: Path,
    *,
    install_all: bool = False,
    auto: bool = False,
    lsp: bool = False,
    scip: bool = False,
    semgrep: bool = False,
    ast_grep: bool = False,
) -> list[ToolSpec]:
    """Select the subset of tools requested by CLI flags."""
    if install_all:
        return list(TOOL_CATALOG)
    explicit = any((lsp, scip, semgrep, ast_grep))
    if not explicit:
        auto = True
    langs = detect_repo_languages(workspace_root) if (auto or lsp or scip) else set()
    selected: list[ToolSpec] = []
    for spec in TOOL_CATALOG:
        if auto:
            if spec.language is None or spec.language in langs:
                selected.append(spec)
            continue
        if ast_grep and spec.name == "ast-grep":
            selected.append(spec)
        elif semgrep and spec.category == "semgrep":
            selected.append(spec)
        elif lsp and spec.category == "lsp" and (not langs or spec.language in langs):
            selected.append(spec)
        elif scip and spec.category == "scip" and (not langs or spec.language in langs):
            selected.append(spec)
    return selected


def render_status_table(
    specs: list[ToolSpec] | tuple[ToolSpec, ...] = TOOL_CATALOG,
    *,
    which: Callable[[str], str | None] = shutil.which,
) -> str:
    rows: list[str] = []
    header = f"{'TOOL':<28} {'CATEGORY':<10} {'STATUS':<12} {'PATH / HINT'}"
    rows.append(header)
    rows.append("-" * len(header))
    for spec in specs:
        found = find_tool_binary(spec, which=which)
        if found:
            rows.append(f"{spec.name:<28} {spec.category:<10} {'installed':<12} {found}")
        else:
            argv = pick_installer(spec, which=which)
            hint = " ".join(argv) if argv else (spec.note or "manual install required")
            rows.append(f"{spec.name:<28} {spec.category:<10} {'missing':<12} {hint}")
    return "\n".join(rows)


def install_tools(
    specs: list[ToolSpec],
    *,
    dry_run: bool = False,
    which: Callable[[str], str | None] = shutil.which,
    runner: Callable[[tuple[str, ...]], int] | None = None,
) -> tuple[int, list[str]]:
    """Install missing tools from ``specs``. Returns ``(exit_code, log_lines)``."""
    lines: list[str] = []
    failures = 0

    def _default_run(argv: tuple[str, ...]) -> int:
        proc = subprocess.run(list(argv), check=False)
        return proc.returncode

    run_fn = runner or _default_run
    for spec in specs:
        existing = find_tool_binary(spec, which=which)
        if existing:
            lines.append(f"[ok]   {spec.name}: already installed ({existing})")
            continue
        argv = pick_installer(spec, which=which)
        if argv is None:
            lines.append(f"[skip] {spec.name}: no supported package manager found ({spec.note})")
            continue
        cmd_str = " ".join(argv)
        if dry_run:
            lines.append(f"[plan] {spec.name}: {cmd_str}")
            continue
        lines.append(f"[run]  {spec.name}: {cmd_str}")
        rc = run_fn(argv)
        if rc == 0:
            lines.append(f"[ok]   {spec.name}: installed")
        else:
            failures += 1
            lines.append(f"[fail] {spec.name}: command exited with {rc}")
    return (1 if failures else 0), lines
