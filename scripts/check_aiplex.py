"""Verify the local ctx, Anvil and AIPlex path. ANVIL_BUNDLE adds the payments example."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path


def binary(name: str) -> str:
    path = shutil.which(os.environ.get(name.upper() + "_BIN", name))
    if not path:
        raise SystemExit(f"Set {name.upper()}_BIN or install {name} on PATH.")
    return os.path.abspath(path)


def check(home: Path) -> dict:
    aiplex, ctx, anvil = map(binary, ("aiplex", "ctx", "anvil"))
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "ANVIL_BIN": anvil,
           "CTX_CATALOG_HOME": str(home / "catalog"), "CTX_STATE_HOME": str(home / "state"),
           "CTX_PRIVATE_LEDGERS_ALL": "1"}
    workspace = home / "workspace"
    (workspace / ".claude").mkdir(parents=True)
    (workspace / ".claude/settings.local.json").write_text('{"enableAllProjectMcpServers":true}')
    (workspace / "ctx.toml").write_text("version = 1\n")
    server = {"command": aiplex, "args": ["mcp", "serve"], "env_mode": "allowlist"}
    (workspace / ".mcp.json").write_text(json.dumps({"mcpServers": {"aiplex": server}}))

    def run(*args: str, deny: bool = False) -> str:
        p = subprocess.run(args, cwd=workspace, env=env, capture_output=True, text=True, timeout=120)
        if deny:
            if p.returncode == 0 or "QUOTA_BUDGET_EXHAUSTED" not in p.stdout + p.stderr:
                raise RuntimeError("expected QUOTA_BUDGET_EXHAUSTED on the second mock request")
        else:
            if p.returncode and "sdk-build" in args:
                raise RuntimeError((p.stdout + p.stderr)[-800:])
            p.check_returncode()
        return p.stdout

    def balance() -> dict:
        # Require the actual SDK result, even if ctx emits a digest.
        out = run(ctx, "py", """from ctx_sdk import aiplex
import json
b = aiplex.my_budgets()
if b["principal_display"] != "developer@localhost":
    raise RuntimeError("unexpected AIPlex principal")
print("receipt=" + json.dumps({item["id"]: item["remaining"] for item in b["budgets"]}))
""")
        for line in out.splitlines():
            if line.startswith("receipt="):
                return json.loads(line[8:])
        raise RuntimeError("ctx py did not return a budget receipt")

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = str(sock.getsockname()[1])
    try:
        run(aiplex, "dev", "--detach", "--port", port, "--no-console", "--no-default-origins", "--quota")
        run(aiplex, "budgets", "create", "local-check", "--user", "developer@localhost",
            "--unit", "requests", "--amount", "1", "--window", "rolling", "--hours", "1")
        row, = json.loads(run(ctx, "skill", "sdk-build", "--server", "aiplex", "--anvil", "require", "--json"))
        if row.get("status") != "built" or row.get("provenance") != "anvil":
            raise RuntimeError("AIPlex inspection SDK was not fully adopted by Anvil")
        before = balance()
        modules = {row["module"]: row["tools"]}
        if bundle := os.environ.get("ANVIL_BUNDLE"):
            # Add a second real server to a live catalog. Only inspect this
            # local bundle. Business calls belong on the managed route.
            # The MCP stdio transport deliberately filters inherited variables.
            # Explicitly select the local fixture mode for both discovery probes.
            payments = {"command": "env", "args": ["ANVIL_ENV=dev", anvil, "serve", "mcp",
                                                   str(Path(bundle).resolve()), "--fleet"],
                        "env_mode": "allowlist"}
            (workspace / ".mcp.json").write_text(json.dumps({"mcpServers": {
                "aiplex": server, "payments": payments}}))
            added, = json.loads(run(ctx, "skill", "sdk-build", "--server", "payments", "--anvil",
                                    "require", "--json"))
            if added.get("status") != "built" or added.get("provenance") != "anvil":
                raise RuntimeError(f"second server adoption failed: {added.get('reason')}")
            modules[added["module"]] = added["tools"]
            probe = run(ctx, "py", """from ctx_sdk import aiplex, payments
print('combined=', aiplex.my_budgets.__name__, payments.payments_get_payment.__name__)
""")
            if "combined= my_budgets payments_get_payment" not in probe or balance() != before:
                raise RuntimeError("adding the payments SDK changed the original budget client")
        run(aiplex, "dev", "try")
        after = balance()
        run(aiplex, "dev", "try", deny=True)
        denied = balance()
        if (before.get("local-check"), after.get("local-check")) != ("1", "0") or denied != after:
            raise RuntimeError("unexpected balance transition or denied attempt consumed budget")
        return {"tools": row["tools"], "modules": modules, "provenance": row["provenance"], "before": before,
                "after": after, "after_denial": denied, "denial": "QUOTA_BUDGET_EXHAUSTED"}
    finally:
        run(aiplex, "dev", "stop")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="ctx-aiplex-") as tmp:
        print(json.dumps(check(Path(tmp)), sort_keys=True))
