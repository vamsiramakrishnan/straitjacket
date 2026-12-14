#!/usr/bin/env python3
"""Validate ctx-harness release artifacts outside the source checkout.

Editable installs can borrow templates and contrib files from the repository,
so the normal acceptance suite cannot prove that a release artifact is
self-contained. This check verifies the source distribution's release inputs,
then extracts the wheel into an empty directory and exercises only the
installed package.
"""

from __future__ import annotations

import email.parser
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import tarfile
import venv
import zipfile
from pathlib import Path


REQUIRED_FILES = {
    "ctx/data/native-hooks/bridge.mjs",
    "ctx/data/native-hooks/hermes.py",
    "ctx/data/native-hooks/omp.mjs",
    "ctx/data/native-hooks/opencode.mjs",
    "ctx/data/native-hooks/dsh.mjs",
    "ctx/_prompt_safety.py",
    "ctx/acp.py",
    "ctx/daemon.py",
    "ctx/containers.py",
    "ctx/deliverables.py",
    "ctx/digest/cfgprof.py",
    "ctx/digest/commprof.py",
    "ctx/digest/containerprof.py",
    "ctx/digest/markupprof.py",
    "ctx/digest/mdprof.py",
    "ctx/digest/nbprof.py",
    "ctx/digest/textoutline.py",
    "ctx/residence.py",
    "ctx/config_edit.py",
    "ctx/host_config.py",
    "ctx/sdk.py",
    "ctx/toolresult.py",
    "ctx/tooltelemetry.py",
    "ctx/toolviews.py",
    "ctx/toolrepair.py",
    "ctx/mcp_edits.py",
    "ctx/edit_delta.py",
    "ctx/read_delta.py",
    "ctx/explore_lsp.py",
    "ctx/global_setup.py",
    "ctx/tools_install.py",
    "ctx/commands/tools.py",
    "ctx/api_contracts.py",
    "ctx/commands/contracts.py",
    "ctx/wire.py",
    "ctx/commands/semantic.py",
    "ctx/semantic/__init__.py",
    "ctx/semantic/contract.py",
    "ctx/semantic/evidence.py",
    "ctx/semantic/engine.py",
    "ctx/semantic/worker.py",
    "ctx/semantic/hosts.py",
    "ctx/task_runtime.py",
    "ctx/accounting.py",
    "ctx/evidence_access.py",
    "ctx/evidence_ops.py",
    "ctx/commands/tasks.py",
    "ctx/controllers/investigation.py",
    "ctx/controllers/investigation_contract.py",
    "ctx/data/antigravity/plugin.json",
    "ctx/data/antigravity/hooks.json",
    "ctx/data/codex/config.toml",
    "ctx/data/codex/hooks.json",
    "ctx/data/ctx_agy.py",
    "ctx/data/model-catalog.json",
    "ctx/data/model-prices.json",
    "ctx/prefix-manifest.json",
    "ctx/THIRD_PARTY_NOTICES.md",
}

REQUIRED_SDIST_FILES = {
    "LICENSE",
    "THIRD_PARTY_NOTICES.md",
    "README.md",
    "pyproject.toml",
    "contrib/ctx-agy/ctx_agy.py",
    "plugins/antigravity/hooks.json",
    "plugins/antigravity/plugin.json",
    "plugins/codex/config.toml",
    "plugins/codex/hooks.json",
    "src/ctx/__init__.py",
    "src/ctx/data/model-catalog.json",
    "src/ctx/data/model-prices.json",
    "src/ctx/prefix-manifest.json",
}


def _run(executable: Path, cwd: Path, *args: str, expected: int = 0) -> str:
    proc = subprocess.run(
        [str(executable), *args],
        cwd=cwd,
        env={
            **{k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
            "CTX_STATE_HOME": str(cwd / "state"),
        },
        text=True,
        capture_output=True,
        timeout=30,
    )
    if proc.returncode != expected:
        raise RuntimeError(
            f"{' '.join(args)} failed ({proc.returncode}):\n{proc.stdout}{proc.stderr}"
        )
    return proc.stdout


def check_recovery(ctx: Path, python: Path, cwd: Path) -> None:
    """Replay the README retrieval commands against an actual failed child."""
    child = (
        "import sys; print('stderr-only', file=sys.stderr); "
        "print('\\n'.join('AssertionError: retained' if i == 160 else str(i) "
        "for i in range(1, 501))); sys.exit(1)"
    )
    digest = _run(ctx, cwd, "run", "--", str(python), "-c", child, expected=3)
    handle = re.search(r"run:[0-9a-f]{12}\b", digest)
    if not handle:
        raise RuntimeError(f"missing capture handle in {digest!r}")
    readme = Path(__file__).resolve().parents[1].joinpath("README.md").read_text("utf-8")
    block = re.search(r"^run=run:[0-9a-f]+\n(.*?)\n```", readme, re.M | re.S)
    if not block:
        raise RuntimeError("missing README recovery example")
    search, get = [shlex.split(line) for line in block[1].splitlines()]
    for args, verb in ((search, "search"), (get, "get")):
        if args[:2] != ["ctx", verb]:
            raise RuntimeError(f"expected ctx {verb} in the README")
        result = _run(ctx, cwd, *(a.replace("$run", handle[0]) for a in args[1:]))
        if "L160: AssertionError: retained" not in result or "stderr-only" in result:
            raise RuntimeError(f"wrong {verb} evidence: {result!r}")
    if not all(f"L{i}: {i}" in result for i in (140, 180)) or any(
        f"L{i}:" in result for i in (139, 181)
    ):
        raise RuntimeError(f"wrong line range: {result!r}")


def _sdist_version(sdist: Path) -> str:
    if not sdist.is_file() or not sdist.name.endswith(".tar.gz"):
        raise ValueError(f"not a source distribution: {sdist}")
    with tarfile.open(sdist, "r:gz") as archive:
        members = [m for m in archive.getmembers() if m.isfile()]
        roots = {Path(m.name).parts[0] for m in members if Path(m.name).parts}
        if len(roots) != 1:
            raise RuntimeError(f"source distribution has unexpected roots: {sorted(roots)}")
        root = next(iter(roots))
        names = {
            Path(*Path(m.name).parts[1:]).as_posix()
            for m in members
            if len(Path(m.name).parts) > 1
        }
        missing = sorted(REQUIRED_SDIST_FILES - names)
        if missing:
            raise RuntimeError("source distribution is missing:\n  " + "\n  ".join(missing))
        pkg_info = archive.extractfile(f"{root}/PKG-INFO")
        if pkg_info is None:
            raise RuntimeError("source distribution has no PKG-INFO")
        metadata = email.parser.BytesParser().parsebytes(pkg_info.read())
        version = metadata["Version"]
        if not version:
            raise RuntimeError("source distribution PKG-INFO has no Version")
        return version


def check(wheel: Path, sdist: Path | None = None) -> None:
    if not wheel.is_file() or wheel.suffix != ".whl":
        raise ValueError(f"not a wheel: {wheel}")

    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        missing = sorted(REQUIRED_FILES - names)
        if missing:
            raise RuntimeError("wheel is missing:\n  " + "\n  ".join(missing))

        metadata_names = [n for n in names if n.endswith(".dist-info/METADATA")]
        if len(metadata_names) != 1:
            raise RuntimeError(f"expected one METADATA file, found {metadata_names}")
        metadata = email.parser.BytesParser().parsebytes(archive.read(metadata_names[0]))
        version = metadata["Version"]
        if not version:
            raise RuntimeError("wheel METADATA has no Version")

        if sdist is not None:
            sdist_version = _sdist_version(sdist)
            if sdist_version != version:
                raise RuntimeError(
                    f"artifact version mismatch: wheel={version}, sdist={sdist_version}"
                )

        with tempfile.TemporaryDirectory(prefix="ctx-wheel-smoke-") as temp:
            clean_root = Path(temp)
            venv_root = clean_root / "venv"
            venv.EnvBuilder(with_pip=True).create(venv_root)
            bin_dir = venv_root / ("Scripts" if os.name == "nt" else "bin")
            python = bin_dir / ("python.exe" if os.name == "nt" else "python")
            ctx = bin_dir / ("ctx.exe" if os.name == "nt" else "ctx")
            installed = subprocess.run(
                [str(python), "-m", "pip", "install", "--no-deps", str(wheel)],
                cwd=clean_root,
                text=True,
                capture_output=True,
                timeout=120,
            )
            if installed.returncode != 0:
                raise RuntimeError(f"wheel install failed:\n{installed.stderr}")

            check_recovery(ctx, python, clean_root)
            actual = _run(ctx, clean_root, "--version").strip()
            if actual != f"ctx {version}":
                raise RuntimeError(
                    f"runtime version mismatch: expected 'ctx {version}', got {actual!r}"
                )

            # The semantic SDK must work from the installed wheel with no
            # provider, source checkout, optional dependencies, or model call.
            _run(python, clean_root, "-c", """
import pathlib, sys
from ctx.semantic import prepare, inspect
from ctx.store import Store
from ctx.workspace import resolve_workspace
root = pathlib.Path('semantic-workspace')
root.mkdir()
(root / 'ctx.toml').write_text('version = 1\\n')
(root / 'evidence.py').write_text('answer = 42\\n')
ws = resolve_workspace(str(root))
store = Store(ws.workspace_id, state_root=root / 'state')
try:
    handle = prepare(ws, store, {'question': 'What is the answer?',
        'sources': ['repo:evidence.py'], 'worker': {'identity': 'smoke-no-model',
        'model': 'fixture', 'command': [sys.executable, '-c', 'raise AssertionError']}})
    _, report = inspect(ws, store, handle)
    assert report['totals']['calls'] == 0
    assert report['coverage']['selected_partitions'] == 1
    from ctx.task_runtime import TaskRuntime
    from ctx.controllers import investigation
    from ctx.plan_ops import OPS
    assert 'semantic.map' in OPS and 'evidence.read' in OPS
    rt = TaskRuntime.create(ws, store, goal='installed execution smoke')
    with rt.active():
        assert rt.perform('observe', 'fixture.observe', {}, lambda timeout: {'answer': 42})['answer'] == 42
    resumed = TaskRuntime(ws, store, rt.task_id)
    with resumed.active():
        assert resumed.perform('observe', 'fixture.observe', {}, lambda timeout: None)['answer'] == 42
finally:
    store.close()
""")

            _run(python, clean_root, "-c", """
import pathlib, shlex, sys
from ctx.host_config import plan_configuration
root = pathlib.Path('host-config-workspace').resolve()
(root / '.codex').mkdir(parents=True)
(root / '.codex/config.toml').write_text('# keep comment\\nmodel = "fixture"\\n')
(root / 'opencode.jsonc').write_text('{ // keep comment\\n "model": "fixture",\\n}')
def files():
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob('*') if p.is_file()}
before = files()
plan = plan_configuration(root, ['codex', 'opencode'], exe=shlex.join([sys.executable, '-m', 'ctx']))
assert not plan.blockers, plan.render()
assert files() == before
plan.apply()
assert not plan_configuration(root, ['codex', 'opencode'], exe=shlex.join([sys.executable, '-m', 'ctx'])).changes
remove = plan_configuration(root, ['codex', 'opencode'], remove=True)
assert not remove.blockers, remove.render()
remove.apply()
assert files() == before
""")

            for host in ("antigravity", "claude", "codex", "hermes", "omp", "opencode", "dsh"):
                rendered = _run(ctx, clean_root, "wrap", host, "--print-config")
                if not rendered.strip():
                    raise RuntimeError(f"{host} renderer returned no configuration")
                if host in ("hermes", "omp", "opencode", "dsh"):
                    json.loads(rendered)

            # Public tool runtime from the wheel, with no source checkout or
            # provider dependency. Status, stream identity and retrieval must
            # survive the same package boundary as an embedding application.
            _run(python, clean_root, "-c", """
import asyncio, json, os, pathlib, sys
from ctx.sdk import ToolSession
root = pathlib.Path('tool-sdk-workspace')
root.mkdir()
(root / 'ctx.toml').write_text('version=1\\n')
os.environ['CTX_STATE_HOME'] = str(root / 'state')
async def probe():
    session = ToolSession(root, durable=True, context_epoch='wheel-smoke')
    result = await session.run([sys.executable, '-c', "import sys; sys.stdout.write('installed-evidence'); sys.exit(4)"])
    assert result.command_exit_code == 4 and result.delivery == 'inline'
    assert result.stdout == 'installed-evidence' and result.stderr == ''
    assert 'installed-evidence' in await session.get(result.ref, start_line=1, end_line=1)
    compact = await session.run_model([sys.executable, '-c', "print('compact-evidence')"])
    assert 'exit=0' in compact and 'stdout:\\ncompact-evidence' in compact
    (root / 'source.py').write_text('answer = 42\\n')
    assert 'L1: answer = 42' in await session.navigate('source.py')
    resumed = ToolSession(root, task_id=session.task_id, context_epoch='wheel-smoke')
    assert 'reused: 1' in await resumed.navigate('source.py')
    resumed.set_context_epoch('wheel-smoke-reset')
    assert 'L1: answer = 42' in await resumed.navigate('source.py')
    from ctx.toolrepair import repair
    await session.export(root / 'evidence.tar')
asyncio.run(probe())
""")
            _run(python, clean_root, "-m", "ctx.data.ctx_agy", "--help")

            # Exercise the two Codex contracts that are easy to get subtly
            # wrong and otherwise fail only when the next Codex session starts.
            # The renderer must keep the executable separate from argv, and a
            # normal PreToolUse pass-through must not emit the rewrite-only
            # permissionDecision="allow" shape.
            probe_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            probe_env["PATH"] = str(bin_dir)
            config_probe = subprocess.run(
                [
                    str(python),
                    "-c",
                    "import pathlib, tomllib; "
                    "from ctx.installer import _ctx_executable, _render_codex_file; "
                    "d=tomllib.loads(_render_codex_file('config.toml', _ctx_executable())); "
                    "s=d['mcp_servers']['ctx-harness']; "
                    "assert pathlib.Path(s['command']).is_file(), s; "
                    "assert s['args'][-2:] == ['mcp', '--bounded-only'], s; "
                    "print(s['command'])",
                ],
                cwd=clean_root,
                env=probe_env,
                text=True,
                capture_output=True,
                timeout=30,
            )
            if config_probe.returncode != 0:
                raise RuntimeError(f"Codex MCP config probe failed:\n{config_probe.stderr}")

            hook_probe = subprocess.run(
                [str(ctx), "hook", "codex", "pre-tool-use"],
                cwd=clean_root,
                env=probe_env,
                input=json.dumps(
                    {
                        "cwd": str(clean_root),
                        "hook_event_name": "PreToolUse",
                        "tool_name": "Bash",
                        "tool_input": {"command": "echo hi"},
                    }
                ),
                text=True,
                capture_output=True,
                timeout=30,
            )
            if hook_probe.returncode != 0:
                raise RuntimeError(f"Codex PreToolUse probe failed:\n{hook_probe.stderr}")
            try:
                hook_output = json.loads(hook_probe.stdout)
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    f"Codex PreToolUse returned invalid JSON: {hook_probe.stdout!r}"
                ) from exc
            if hook_output != {}:
                raise RuntimeError(
                    "Codex pass-through emitted an unsupported decision: "
                    f"{hook_output!r}"
                )

            probe = subprocess.run(
                [
                    str(python),
                    "-c",
                    "from ctx.agysdk import shim_source; "
                    "p=shim_source(); assert p.is_file(), p; print(p)",
                ],
                cwd=clean_root,
                env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
                text=True,
                capture_output=True,
                timeout=30,
            )
            if probe.returncode != 0:
                raise RuntimeError(f"Antigravity shim probe failed:\n{probe.stderr}")

    artifacts = wheel.name if sdist is None else f"{wheel.name} + {sdist.name}"
    print(f"distribution OK: {artifacts} (ctx {version}, all host assets present)")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) not in (1, 2):
        print(
            "usage: python scripts/check_distribution.py path/to/*.whl [path/to/*.tar.gz]",
            file=sys.stderr,
        )
        return 2
    try:
        check(
            Path(args[0]).resolve(),
            Path(args[1]).resolve() if len(args) == 2 else None,
        )
    except (OSError, RuntimeError, ValueError, tarfile.TarError, zipfile.BadZipFile) as exc:
        print(f"distribution check failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
