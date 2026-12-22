#!/usr/bin/env python3
"""Deterministic fixture for the grep-vs-code experiment (receipt:
evals/agy-code-profile-2026-12-18.md; replay: evals/agy_code_profile.py).

usage: python3 evals/agy_code_fixture.py OUT_DIR [--seed N] [--truth TRUTH.json]

Builds a 42-module Python repository (4 packages plus tests and two top-level
modules) where answering two questions needs syntax, not lines:

T1  bare-expression call sites of charge(): 14 planted, plus decoys that a
    line grep cannot tell apart (multi-line arguments, docstring examples,
    recharge/surcharge/discharge, assignments, returns, conditions, yields,
    a test-helper definition).
T2  environment variables read through os.environ.get / os.getenv /
    environ[...] (aliases, keyword defaults, multi-line calls) and their
    defaults; decoys are writes, dict .get calls, comments, docstrings and an
    unused DEFAULTS dict.

The ground truth is computed from the generated files with `ast` and checked
against the planted specification; it is written only to --truth, outside the
workspace. Filler code is chosen by a seeded RNG so a seed reproduces the
tree byte for byte. `git init` only; nothing is committed.
"""
from __future__ import annotations

import argparse
import ast
import json
import pathlib
import random
import subprocess
import sys
import zlib

PACKAGES = {
    "billing": ["gateway", "invoices", "retry", "subscriptions", "wallet", "ledger", "taxes", "models"],
    "orders": ["checkout", "batch", "refunds", "fulfillment", "cart", "pricing", "models", "events"],
    "notifications": ["reminders", "webhooks", "digest", "templates", "handlers", "mailer", "sms", "queue"],
    "reporting": ["reconcile", "adjustments", "backfill", "stream", "exports", "cli", "charts", "summary"],
}
EXTRA = ["tests/__init__.py", "tests/helpers.py", "tests/test_billing.py", "tests/test_config.py",
         "settings.py", "manage.py"]

# ---------------------------------------------------------------- plants
# path -> list of (imports, code block). Imports are full import lines.
PLANTS: dict[str, list[tuple[list[str], str]]] = {
    "billing/gateway.py": [
        (["import os"], '''
TIMEOUT = float(os.environ.get("PAYMENTS_TIMEOUT", "30"))


class Gateway:
    """Card gateway client."""

    def __init__(self, session):
        self.session = session

    def charge(self, amount, currency="EUR", **options):
        """Charge ``amount`` and return a receipt.

        Example::

            gateway.charge(order.total)

        The receipt carries the provider reference.
        """
        return self.session.post("/charges", amount=amount, currency=currency, **options)
'''),
    ],
    "billing/invoices.py": [
        ([], '''
def settle_invoices(gateway, invoices):
    """Settle every open invoice."""
    settled = 0
    for invoice in invoices:
        if invoice.status != "open":
            continue
        gateway.charge(invoice.total)
        settled += 1
    return settled


def settle_one(gateway, invoice, config):
    batch = config.get("BATCH_SIZE", 100)
    receipt = gateway.charge(invoice.total)
    invoice.receipt = receipt
    return batch
'''),
    ],
    "billing/retry.py": [
        (["import os"], '''
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "3"))
BACKOFF = float(os.getenv("RETRY_BACKOFF", "0.5"))


class RetryingBiller:
    """Retries a declined card a bounded number of times."""

    def __init__(self, gateway, audit):
        self.gateway = gateway
        self.audit = audit

    def retry(self, amount, currency="EUR"):
        self.gateway.charge(
            amount,
            currency=currency,
        )
        self.audit.append(amount)

    def maybe_retry(self, order, retry):
        if retry: self.gateway.charge(order.total)
        return retry

    def charge_now(self, amount):
        return self.gateway.charge(amount)
'''),
    ],
    "billing/subscriptions.py": [
        ([], '''
def renew(subscription, charge):
    """Renew one subscription period."""
    try:
        charge(subscription.amount)
    except TimeoutError:
        subscription.mark_pending()
    return subscription
'''),
    ],
    "billing/wallet.py": [
        (["import os"], '''
REGION = os.getenv("REGION", default="us-east-1")


def top_up(wallet, fees, order):
    """Top up a prepaid wallet; recharge and surcharge are not card charges."""
    wallet.recharge(10)
    fees.surcharge(order)
    return wallet.balance
'''),
    ],
    "orders/checkout.py": [
        (["import os"], '''
def finalize(order, billing_client, lock):
    """Finalize a checkout.

    Example: os.getenv("DEBUG_MODE", "0") enables tracing in development.
    """
    timeout = int(os.getenv("PAYMENTS_TIMEOUT", "30"))
    with lock:
        billing_client.charge(order.total)
        order.status = "paid"
    return timeout


def authorize(order, billing_client):
    if billing_client.charge(order.total):
        order.status = "authorized"
    return order.status
'''),
    ],
    "orders/batch.py": [
        (["import os"], '''
CACHE_TTL = int(os.environ.get("CACHE_TTL", "300"))


def process_batch(orders, charge):
    """Charge each order in a batch and return the order ids."""
    def _one(order):
        charge(order.total)
        return order.id
    return [_one(o) for o in orders]


def collect_receipts(orders, charge):
    results = []
    for order in orders:
        results.append(
            charge(order.total)
        )
    return results
'''),
    ],
    "orders/refunds.py": [
        (["import os"], '''
FLAGS = os.getenv("FEATURE_FLAGS", "")


class Rebiller:
    """Re-bills an order after a partial refund."""

    def __init__(self, payments):
        self.payments = payments

    def rebill(self, order):
        self.payments.charge(
            order.total)
        return order

    def rebill_with_receipt(self, order):
        receipt = (
            self.payments.charge(order.total)
        )
        return receipt
'''),
    ],
    "orders/fulfillment.py": [
        (["import os"], '''
SHIP_REGION = os.environ.get("REGION", "us-east-1")


def ship_all(orders, payments):
    """Ship every order, charging the ones that were not prepaid."""
    for o in orders:
        if o.prepaid:
            continue
        else:
            payments.charge(o.total)


def expected_revenue(orders, payments):
    total = sum(
        payments.charge(o.total) for o in orders
    )
    return total
'''),
    ],
    "notifications/reminders.py": [
        (["import os"], '''
MAX_RETRIES = int(os.environ.get("MAX_RETRIES", "3"))
BACKOFF = float(os.environ.get("RETRY_BACKOFF",
    "1.0"))


def send_reminder(user, billing):
    """Send an overdue reminder and collect the balance once."""
    while user.overdue:
        # billing.charge(user.balance) is retried by the worker on failure
        billing.charge(user.balance)
        user.overdue = False
    return user
'''),
    ],
    "notifications/webhooks.py": [
        (["import logging", "import os"], '''
log = logging.getLogger(__name__)
LEVEL = os.getenv("LOG_LEVEL", "INFO")


async def on_payment_failed(event, gateway, headers):
    """Retry the card once when the provider reports a soft decline."""
    request_id = headers.get("X_REQUEST_ID", "none")
    if event.soft_decline:
        gateway.charge(event.amount, idempotency_key=event.id)
    else:
        log.info("skipping charge(%s) for %s", event.id, request_id)
'''),
    ],
    "notifications/digest.py": [
        (["import os as _os"], '''
DIGEST_TTL = int(_os.getenv("CACHE_TTL", "600"))


def close_period(accounts, gateway):
    """Close the billing period.

    Call charge(amount) before closing the period so the digest is final.
    """
    for account in accounts:
        for line in account.lines:
            gateway.charge(line.amount); account.touch()
    return len(accounts)
'''),
    ],
    "notifications/templates.py": [
        ([], '''
HELP = "gateway.charge(order) is called nightly for every open order"
SUBJECT = "Your card will be charged"
'''),
    ],
    "notifications/handlers.py": [
        ([], '''
def register(callbacks, gateway):
    """Register the payment handlers."""
    handlers = {"charge": gateway.charge}
    callbacks.append(lambda o: gateway.charge(o))
    return handlers
'''),
    ],
    "notifications/mailer.py": [
        (["import os"], '''
SMTP_HOST = os.environ.get("SMTP_HOST", "localhost")
'''),
    ],
    "reporting/reconcile.py": [
        (["import os"], '''
def reconcile(ledger, gateway):
    """Charge every ledger entry that was never charged."""
    dsn = os.environ["DATABASE_URL"]
    missing = [e for e in ledger if not e.charged]
    for entry in missing:
        gateway.charge(entry.amount)
    return dsn, len(missing)


def verify(ledger, gateway):
    for entry in ledger:
        assert gateway.charge(entry.amount)
'''),
    ],
    "reporting/adjustments.py": [
        ([], '''
def apply_adjustments(adjustments, gateway):
    """Apply debit adjustments as card charges."""
    for adj in adjustments:
        if adj.kind == "debit":
            gateway.charge(
                adj.amount, reason=adj.reason
            )


def dry_run(adjustments, gateway):
    ok = gateway.charge(adjustments[0].amount) is not None
    return ok
'''),
    ],
    "reporting/backfill.py": [
        (["import os"], '''
RETRIES = int(os.getenv("MAX_RETRIES", "3"))


class Backfill:
    """Backfills charges that the nightly job missed."""

    def __init__(self, gateway):
        self.gateway = gateway
        self.done = 0

    def charge(self, amount):
        return self.gateway.charge(amount)

    def run(self, rows):
        for row in rows:
            try:
                self.charge(row.amount)
            finally:
                self.done += 1

    def preview(self, rows):
        print(self.charge(rows[0].amount))
'''),
    ],
    "reporting/stream.py": [
        ([], '''
def stream_charges(items, gateway):
    """Yield one receipt per item."""
    for item in items:
        yield gateway.charge(item.amount)
'''),
    ],
    "reporting/exports.py": [
        (["import os", "from os import environ"], '''
EXPORT_TIMEOUT = float(os.environ.get(
    "PAYMENTS_TIMEOUT",
    "45",
))
BUCKET = environ["REPORT_BUCKET"]
'''),
    ],
    "reporting/cli.py": [
        (["from os import environ"], '''
# set SENTRY_DSN to enable error reporting in the CLI


def main(batch, discharge):
    """Entry point for the reporting CLI."""
    level = environ.get("LOG_LEVEL", "WARNING")
    discharge(batch)
    return level
'''),
    ],
    "tests/helpers.py": [
        ([], '''
class FakeReceipt:
    def __init__(self, amount, currency):
        self.amount = amount
        self.currency = currency


def charge(amount, currency="EUR"):
    """Test double for Gateway.charge."""
    return FakeReceipt(amount, currency)
'''),
    ],
    "tests/test_billing.py": [
        (["from tests.helpers import charge"], '''
def test_receipt_amount():
    receipt = charge(5)
    assert receipt.amount == 5


def test_currency():
    assert charge(7).currency == "EUR"
'''),
    ],
    "tests/test_config.py": [
        (["import os"], '''
def test_log_level(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    os.environ["TZ"] = "UTC"
    assert monkeypatch is not None
'''),
    ],
    "settings.py": [
        (["import os"], '''
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
DATABASE_URL = os.environ["DATABASE_URL"]
# Documentation only; nothing reads this mapping.
DEFAULTS = {"PAYMENTS_TIMEOUT": "60", "LOG_LEVEL": "ERROR"}
'''),
    ],
    "manage.py": [
        (["import os"], '''
FEATURE_FLAGS = os.environ.get("FEATURE_FLAGS", "")


def child_env():
    env = {"PYTHONPATH": "src"}
    return env.get("PYTHONPATH", "")
'''),
    ],
}

# What the plants must produce (checked against the AST truth).
EXPECT_T1 = {"billing": 4, "orders": 4, "notifications": 3, "reporting": 3}
EXPECT_T2 = {
    "PAYMENTS_TIMEOUT": {"30", "45"}, "LOG_LEVEL": {"INFO", "WARNING"}, "REGION": {"us-east-1"},
    "DATABASE_URL": {None}, "CACHE_TTL": {"300", "600"}, "MAX_RETRIES": {"3"},
    "SMTP_HOST": {"localhost"}, "FEATURE_FLAGS": {""}, "REPORT_BUCKET": {None},
    "RETRY_BACKOFF": {"0.5", "1.0"},
}

README = """# ledgerline

Billing, orders, notifications and reporting services.

Configuration is read from the environment, for example `PAYMENTS_TIMEOUT`
(default 30), `LOG_LEVEL`, `SENTRY_DSN` and `DATABASE_URL`.

Charging a card: `gateway.charge(order.total)`; wallets use `wallet.recharge(n)`.
"""

# ---------------------------------------------------------------- filler
NOUNS = ["account", "invoice", "order", "customer", "payment", "refund", "voucher", "address",
         "parcel", "ticket", "report", "batch", "period", "statement", "merchant", "card"]
FIELDS = ["id", "name", "status", "total", "currency", "created_at", "region", "owner", "note", "kind"]
VERBS = ["normalize", "validate", "summarize", "format", "merge", "split", "index", "group", "score", "load"]


def _filler_function(rng: random.Random) -> str:
    noun, verb = rng.choice(NOUNS), rng.choice(VERBS)
    f1, f2 = rng.sample(FIELDS, 2)
    kind = rng.randrange(4)
    if kind == 0:
        return f'''
def {verb}_{noun}({noun}, *, strict=False):
    """{verb.capitalize()} one {noun} record."""
    if {noun} is None:
        return None
    value = dict({noun})
    value["{f1}"] = str(value.get("{f1}", "")).strip()
    if strict and not value["{f1}"]:
        raise ValueError("{noun} needs {f1}")
    return value
'''
    if kind == 1:
        return f'''
def {verb}_{noun}s(items, key="{f1}"):
    """{verb.capitalize()} {noun}s by ``key``."""
    buckets = {{}}
    for item in items:
        buckets.setdefault(item.get(key), []).append(item)
    return {{k: len(v) for k, v in sorted(buckets.items(), key=lambda kv: str(kv[0]))}}
'''
    if kind == 2:
        cls = noun.capitalize() + verb.capitalize() + "er"
        return f'''
class {cls}:
    """Keeps a small in-memory view of {noun}s."""

    def __init__(self):
        self._items = []

    def add(self, {noun}):
        self._items.append({noun})
        return len(self._items)

    def by_{f2}(self, wanted):
        return [x for x in self._items if x.get("{f2}") == wanted]
'''
    return f'''
def {verb}_{noun}_{f2}(rows, limit=50):
    """Return at most ``limit`` {f2} values from {noun} rows."""
    out = []
    for row in rows[:limit]:
        if "{f2}" in row:
            out.append(row["{f2}"])
    return out
'''


def build_module(path: str, seed: int) -> str:
    rng = random.Random(seed * 1_000_003 + zlib.crc32(path.encode()))
    plants = PLANTS.get(path, [])
    imports: list[str] = []
    for imps, _ in plants:
        for line in imps:
            if line not in imports:
                imports.append(line)
    blocks = [_filler_function(rng) for _ in range(rng.randrange(3, 7))]
    for _, code in plants:
        blocks.insert(rng.randrange(1, len(blocks) + 1), code)
    name = path.rsplit("/", 1)[-1][:-3]
    head = f'"""{name.replace("_", " ").capitalize()} module."""\n'
    if imports:
        head += "\n" + "\n".join(imports) + "\n"
    body = "\n\n".join(b.strip("\n") + "\n" for b in blocks)
    return head + "\n\n" + body.replace("\n\n\n\n", "\n\n\n")


# ---------------------------------------------------------------- truth
def _is_charge_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    f = node.func
    return (isinstance(f, ast.Name) and f.id == "charge") or (isinstance(f, ast.Attribute) and f.attr == "charge")


def truth_t1(root: pathlib.Path) -> list[dict]:
    sites = []
    for p in sorted(root.rglob("*.py")):
        rel = p.relative_to(root).as_posix()
        tree = ast.parse(p.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Expr) and _is_charge_call(node.value):
                sites.append({"path": rel, "line": node.lineno, "end_line": node.end_lineno,
                              "package": rel.split("/", 1)[0] if "/" in rel else "(top level)"})
    return sorted(sites, key=lambda s: (s["path"], s["line"]))


def truth_t2(root: pathlib.Path) -> dict:
    reads: dict[str, list[dict]] = {}
    for p in sorted(root.rglob("*.py")):
        rel = p.relative_to(root).as_posix()
        tree = ast.parse(p.read_text())
        os_names, environ_names, getenv_names = set(), set(), set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    if a.name == "os":
                        os_names.add(a.asname or "os")
            elif isinstance(node, ast.ImportFrom) and node.module == "os":
                for a in node.names:
                    if a.name == "environ":
                        environ_names.add(a.asname or "environ")
                    if a.name == "getenv":
                        getenv_names.add(a.asname or "getenv")

        def is_environ(n, environ_names=environ_names, os_names=os_names):
            return (isinstance(n, ast.Name) and n.id in environ_names) or (
                isinstance(n, ast.Attribute) and n.attr == "environ"
                and isinstance(n.value, ast.Name) and n.value.id in os_names)

        def add(name_node, default_node, has_default, node, rel=rel):
            if not (isinstance(name_node, ast.Constant) and isinstance(name_node.value, str)):
                return
            default = ast.literal_eval(default_node) if has_default else None
            reads.setdefault(name_node.value, []).append(
                {"path": rel, "line": node.lineno, "default": default})

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                f = node.func
                getenv = (isinstance(f, ast.Name) and f.id in getenv_names) or (
                    isinstance(f, ast.Attribute) and f.attr == "getenv"
                    and isinstance(f.value, ast.Name) and f.value.id in os_names)
                env_get = isinstance(f, ast.Attribute) and f.attr == "get" and is_environ(f.value)
                if (getenv or env_get) and node.args:
                    dflt = node.args[1] if len(node.args) > 1 else next(
                        (k.value for k in node.keywords if k.arg == "default"), None)
                    add(node.args[0], dflt, dflt is not None, node)
            elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and is_environ(node.value):
                add(node.slice, None, False, node)
    out = {}
    for var, sites in sorted(reads.items()):
        defaults = sorted({json.dumps(s["default"]) for s in sites})
        out[var] = {"sites": sites, "defaults": [json.loads(d) for d in defaults]}
    disagree = sorted(v for v, d in out.items() if len([x for x in d["defaults"] if x is not None]) > 1)
    return {"variables": out, "disagree": disagree}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--seed", type=int, default=20261218)
    ap.add_argument("--truth")
    ns = ap.parse_args()
    root = pathlib.Path(ns.out)
    if root.exists():
        print(f"refusing: {root} exists", file=sys.stderr)
        return 2
    files = []
    for pkg, mods in PACKAGES.items():
        files.append(f"{pkg}/__init__.py")
        files += [f"{pkg}/{m}.py" for m in mods]
    files += EXTRA
    for rel in files:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if rel.endswith("__init__.py") and rel not in PLANTS:
            p.write_text(f'"""{rel.split("/")[0]} package."""\n')
        else:
            p.write_text(build_module(rel, ns.seed))
    (root / "README.md").write_text(README)
    t1 = truth_t1(root)
    t2 = truth_t2(root)
    counts: dict[str, int] = {}
    for s in t1:
        counts[s["package"]] = counts.get(s["package"], 0) + 1
    got_t2 = {v: set(d["defaults"]) for v, d in t2["variables"].items()}
    problems = []
    if counts != EXPECT_T1:
        problems.append(f"T1 counts {counts} != {EXPECT_T1}")
    if got_t2 != EXPECT_T2:
        problems.append(f"T2 {got_t2} != {EXPECT_T2}")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    truth = {"seed": ns.seed, "files": len(files), "files_list": sorted(files), "t1": {"sites": t1, "counts": counts},
             "t2": t2, "problems": problems}
    if ns.truth:
        pathlib.Path(ns.truth).write_text(json.dumps(truth, indent=1) + "\n")
    print(json.dumps({"files": len(files), "t1_sites": len(t1), "t1_counts": counts,
                      "t2_vars": len(t2["variables"]), "t2_disagree": t2["disagree"],
                      "problems": problems}))
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
