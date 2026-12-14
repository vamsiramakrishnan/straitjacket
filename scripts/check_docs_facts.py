#!/usr/bin/env python3
"""Fail CI when documentation facts drift from the source of truth.

The docs repeatedly stated product and evaluation numbers by hand. Several
drifted out of sync with the code or their committed machine records. This
guard derives each checked fact from its authoritative source and asserts the
front-door prose agrees.

Authoritative sources:
  - product version   -> Hatch's configured version source
  - ctx ask intents   -> src/ctx/ask.py  INTENTS dict (counted via AST)
  - test total        -> tests/**/*.py   test functions (counted via AST)
  - MUST traceability -> spec/ACCEPTANCE.md ids vs spec/acceptance-map.json
  - evaluation claims -> committed JSON records plus deterministic replays

The test total was named above as one of the three drifting facts but was
never actually asserted, so it drifted furthest: the README said 1,159 while
the tree held 1,573. Counting is by AST rather than by running pytest, so the
check stays pure-stdlib and costs milliseconds.

The core check is stdlib-only. Exact field-receipt token replay additionally
uses pinned ``tiktoken`` in CI; without it, the corpus and live straitjacket arm
are still replayed and a local notice names the skipped token assertion.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sys
import tempfile
import tomllib
from pathlib import Path

_NUMBER_WORDS = {
    1: "one", 2: "two", 3: "three", 4: "four", 5: "five",
    6: "six", 7: "seven", 8: "eight", 9: "nine", 10: "ten",
}


def _read(root: Path, rel: str) -> str:
    return (root / rel).read_text(encoding="utf-8")


def _json(root: Path, rel: str) -> dict:
    return json.loads(_read(root, rel))


def product_version(root: Path) -> str:
    data = tomllib.loads(_read(root, "pyproject.toml"))
    static = data["project"].get("version")
    if static:
        return str(static)

    version_path = data.get("tool", {}).get("hatch", {}).get("version", {}).get("path")
    if not version_path:
        raise RuntimeError("pyproject.toml declares no static or Hatch version source")
    tree = ast.parse(_read(root, str(version_path)))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets):
                if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                    return node.value.value
    raise RuntimeError(f"could not read __version__ from {version_path}")


def intent_count(root: Path) -> int:
    """Count keys in the INTENTS dict in src/ctx/ask.py, via AST (not regex)."""
    tree = ast.parse(_read(root, "src/ctx/ask.py"))
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id == "INTENTS" and isinstance(node.value, ast.Dict):
                return len(node.value.keys)
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict):
            if any(isinstance(t, ast.Name) and t.id == "INTENTS" for t in node.targets):
                return len(node.value.keys)
    raise RuntimeError("could not find the INTENTS dict in src/ctx/ask.py")


def _test_defs(root: Path):
    """Yield (posix path relative to root, dotted-free node suffix) per test.

    The one walk behind both the README's test total and the acceptance map's
    node check, so the two cannot disagree about what counts as a test:
    module-level `def test_*` plus methods named `test_*` inside `class Test*`,
    which is what pytest collects by default. The suffix is `name` or
    `Class::name`, the tail of a pytest node id.
    """
    for path in sorted((root / "tests").rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        rel = path.relative_to(root).as_posix()
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("test_"):
                    yield rel, node.name
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                for sub in node.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if sub.name.startswith("test_"):
                            yield rel, f"{node.name}::{sub.name}"


def test_count(root: Path) -> int:
    """Count test functions across tests/ via AST.

    Parametrised cases expand at run time and are deliberately NOT multiplied
    out — the figure the README states is "tests written", and a stable
    definition matters more than matching a pytest tally that moves with
    every id.
    """
    return sum(1 for _ in _test_defs(root))


def test_nodes(root: Path) -> set[str]:
    """Every pytest node id (minus parametrisation) the tests/ tree defines."""
    return {f"{rel}::{suffix}" for rel, suffix in _test_defs(root)}


# Any list item (marker -, *, +, `1.` or `1)`, any indentation) or table row that carries the word MUST.
_MUST_ITEM = re.compile(r"^\s*(?:(?:[-*+]|\d+[.)])\s|\|).*\bMUST\b")
# The one shape the spec documents: `- [A-XXX-n] MUST`, flush left, single spaces.
_ID_BULLET = re.compile(r"^- \[(A-[A-Z]+-\d+)\] MUST\b")
_NODE_ID = re.compile(r"^tests/[\w./-]+\.py::(?:Test\w*::)?test_\w+$")


def acceptance_ids(root: Path) -> tuple[list[str], list[str]]:
    """Ids of spec/ACCEPTANCE.md's MUST bullets, plus problems with the ids.

    Ids are append-only handles that spec/acceptance-map.json points at, so a
    bullet without one, or two bullets sharing one, would make the map
    ambiguous.
    """
    text = _read(root, "spec/ACCEPTANCE.md")
    ids: list[str] = []
    problems: list[str] = []
    for line in text.splitlines():
        if not _MUST_ITEM.match(line):
            continue
        strict = _ID_BULLET.match(line)
        if strict:
            ids.append(strict.group(1))
        else:
            problems.append(
                "spec/ACCEPTANCE.md: MUST bullet without an [A-XXX-n] id in the strict `- [A-XXX-n] MUST` form: "
                f"{line.strip()[:80]!r}"
            )
    if not ids:
        problems.append("spec/ACCEPTANCE.md: no `- [A-XXX-n] MUST` ids found; the gate would pass vacuously.")
    for dup in sorted({i for i in ids if ids.count(i) > 1}):
        problems.append(f"spec/ACCEPTANCE.md: id {dup} is used by more than one MUST bullet.")
    return ids, problems


def acceptance_failures(root: Path) -> list[str]:
    """Why spec/acceptance-map.json does not honestly cover ACCEPTANCE.md.

    Every MUST id lands in exactly one of `tests` (nodes that exist) or `gaps`
    (a stated reason). A MUST with neither is the failure this exists to
    prevent: the spec says "automated" and nothing says by what.
    """
    map_rel = "spec/acceptance-map.json"
    try:
        ids, failures = acceptance_ids(root)
    except OSError as exc:
        return [f"spec/ACCEPTANCE.md: unreadable: {exc}"]
    try:
        mapping = json.loads(_read(root, map_rel))
    except FileNotFoundError:
        return sorted(failures + [f"{map_rel}: missing; every MUST id needs a test or a stated gap."])
    except (OSError, ValueError) as exc:
        return sorted(failures + [f"{map_rel}: unreadable: {exc}"])
    tests = mapping.get("tests", {}) if isinstance(mapping, dict) else None
    gaps = mapping.get("gaps", {}) if isinstance(mapping, dict) else None
    if not isinstance(tests, dict) or not isinstance(gaps, dict):
        return sorted(failures + [f"{map_rel}: must be an object with 'tests' and 'gaps' objects."])

    known = set(ids)
    nodes = test_nodes(root)
    for ident in sorted(known):
        if ident not in tests and ident not in gaps:
            failures.append(f"{ident}: MUST is in neither tests nor gaps of {map_rel}.")
    for ident in sorted(set(tests) & set(gaps)):
        failures.append(f"{ident}: listed in both tests and gaps of {map_rel}; choose one.")
    for ident in sorted((set(tests) | set(gaps)) - known):
        failures.append(f"{ident}: in {map_rel} but no such MUST id in spec/ACCEPTANCE.md (stale).")
    for ident, listed in sorted(tests.items()):
        if not isinstance(listed, list) or not listed:
            failures.append(f"{ident}: tests entry must be a non-empty list of node ids.")
            continue
        for node in listed:
            if not isinstance(node, str) or not _NODE_ID.match(node):
                failures.append(
                    f"{ident}: malformed node id {node!r}; use tests/<file>.py::<test> "
                    "or tests/<file>.py::Test<Class>::<test> (parametrised cases map to the base name)."
                )
            elif node not in nodes:
                failures.append(f"{ident}: mapped test {node} does not exist.")
    for ident, reason in sorted(gaps.items()):
        if not isinstance(reason, str) or not reason.strip():
            failures.append(f"{ident}: gaps entry needs a non-empty reason.")
    return sorted(failures)


_TEST_CLAIM = re.compile(r"(\d[\d,]*)\s+(test functions|tests)\b", re.IGNORECASE)


def _stated_test_counts(text: str) -> list[tuple[str, str]]:
    """Every '<number> test functions' / '<number> tests' claim, as (n, noun).

    Anchored on a leading digit: a bare `[\\d,]*` also matches a lone comma
    (as in "…, tests…"), which reduces to an empty string once separators are
    stripped.

    Both nouns are matched, but only "test functions" is a claim this checker
    can honour — see the note in main() on why the bare noun is rejected.
    """
    return _TEST_CLAIM.findall(text)


def main() -> int:
    root = Path.cwd().resolve()
    failures: list[str] = []

    sys.path.insert(0, str(root / "src"))
    from ctx.capture import command_cap
    from ctx.config import StorePolicy

    limit = StorePolicy().max_capture_bytes
    if command_cap(None) != limit or command_cap(limit) != limit:
        failures.append("store and capture disagree on the default stream limit")
    size = f"{limit / (1 << 20):g} MiB"
    for page, claim in (
        ("README.md", f"default limit is {size} per stream"),
        ("PYPI.md", f"stream above {size} loses its middle"),
        ("docs/HOW-IT-WORKS.md", f"{size} per stream by default"),
        ("docs/CONFIGURATION.md", f"| `max_capture_bytes` | `{limit}` |"),
        ("docs/CONFIGURATION.md", f"{size} for stdout and {size} for stderr"),
    ):
        if claim not in _read(root, page):
            failures.append(f"{page} must document the capture default ({claim})")

    # 1. The top-level README status line must name the current version.
    version = product_version(root)
    readme = _read(root, "README.md")
    if f"v{version}" not in readme:
        failures.append(
            f"README.md does not mention the current version v{version} "
            f"(the package version is {version}); update the Status line."
        )

    # 2. Any doc that states an intent count must state the right one.
    intent_total = intent_count(root)
    word = _NUMBER_WORDS.get(intent_total, str(intent_total))
    # Match "<word> intents" or "<digit> intents", case-insensitive.
    claim = re.compile(r"\b(\w+)\s+intents\b", re.IGNORECASE)
    for rel in ("docs/CLI.md", "docs/ASK.md"):
        text = _read(root, rel)
        for stated in claim.findall(text):
            low = stated.lower()
            if low in _NUMBER_WORDS.values() or low.isdigit():
                ok = low == word or low == str(intent_total)
                if not ok:
                    failures.append(
                        f"{rel}: claims '{stated} intents' but ask.py ships "
                        f"{intent_total} ({word}). Update the count."
                    )

    # 3. Any stated test total must match what the tree actually holds.
    #
    # The docs must say "N test functions", not "N tests". Those are different
    # numbers — parametrised cases expand at collection, so pytest reports
    # more than the tree defines — and the bare noun invites whichever figure
    # was on screen that day. This is exactly how the README ended up carrying
    # two different stale counts (1,159 and 1,074) in three places. Only the
    # AST-countable claim is checkable without running pytest, so only the
    # AST-countable claim is allowed.
    tests = test_count(root)
    for stated, noun in _stated_test_counts(readme):
        if noun.lower() != "test functions":
            failures.append(
                f"README.md: says '{stated} {noun}', which nothing can verify "
                f"cheaply (pytest expands parametrised cases). Write "
                f"'{tests:,} test functions' — that figure is checked."
            )
        elif int(stated.replace(",", "")) != tests:
            failures.append(
                f"README.md: claims '{stated} test functions' but tests/ "
                f"defines {tests:,}. Update it."
            )

    # 3b. Every MUST in spec/ACCEPTANCE.md names its enforcing tests, or says
    # why it has none, in spec/acceptance-map.json.
    failures.extend(acceptance_failures(root))

    # 4. Front-door evidence claims must match their committed machine records,
    # and the field headline must still be reproducible with the current code.
    # These numbers previously diverged between the README, site, prose receipt,
    # and JSON record. The record is reviewable history; replay keeps it from
    # becoming a self-asserting source of truth.
    field = _json(root, "evals/field-needle-record.json")
    corpus = field["corpus"]
    sj = next(arm for arm in field["arms"] if arm["tool"].startswith("sj "))
    raw_tokens = int(corpus["raw_tokens_o200k"])
    visible_tokens = int(sj["out_tokens"])
    needle_line = int(corpus["quiet_needle_line"])
    quiet_needle_survived = bool(sj["quiet_needle_survived"])
    retrieval_address = bool(sj["retrieval_address"])
    ratio = round(raw_tokens / visible_tokens)
    field_token_replayed = False

    sys.path.insert(0, str(root))
    from evals.field_needle import (
        QUIET_NEEDLE_LINE,
        QUIET_NEEDLE_MARK,
        build_corpus,
        run_sj,
        token_counter,
    )

    raw = build_corpus()
    actual_corpus = {
        "lines": raw.count("\n"),
        "bytes": len(raw.encode("utf-8")),
        "sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
        "quiet_needle_line": QUIET_NEEDLE_LINE,
    }
    for key, actual in actual_corpus.items():
        if corpus.get(key) != actual:
            failures.append(
                f"evals/field-needle-record.json: corpus {key} is "
                f"{corpus.get(key)!r}, replay produced {actual!r}."
            )
    raw_lines = raw.splitlines()
    if (
        QUIET_NEEDLE_LINE > len(raw_lines)
        or QUIET_NEEDLE_MARK not in raw_lines[QUIET_NEEDLE_LINE - 1]
    ):
        failures.append(
            "evals/field_needle.py: the quiet needle is no longer present at "
            f"the declared line {QUIET_NEEDLE_LINE}."
        )

    try:
        token_count = token_counter()
    except (ImportError, ModuleNotFoundError) as exc:
        token_count = lambda _text: 0
        if os.environ.get("CTX_DOCS_REQUIRE_FIELD_TOKEN_REPLAY") == "1":
            failures.append(
                "field token replay is required but tiktoken is unavailable: "
                f"{exc}. Install the workflow-pinned tiktoken version."
            )
        else:
            print(
                "Documentation facts: note: tiktoken unavailable; replayed "
                "the corpus and straitjacket behavior but skipped exact token counts.",
                file=sys.stderr,
            )
    else:
        field_token_replayed = True
        replayed_raw_tokens = token_count(raw)
        if replayed_raw_tokens != raw_tokens:
            failures.append(
                "evals/field-needle-record.json: raw o200k_base tokens are "
                f"{raw_tokens:,}, replay produced {replayed_raw_tokens:,}."
            )

    previous_state_home = os.environ.get("CTX_STATE_HOME")
    try:
        with tempfile.TemporaryDirectory(prefix="ctx-docs-field-state-") as state_home:
            os.environ["CTX_STATE_HOME"] = state_home
            replayed_sj = run_sj(raw, token_count)
    except Exception as exc:
        replayed_sj = {}
        failures.append(
            "evals/field_needle.py: current straitjacket arm did not replay: "
            f"{type(exc).__name__}: {exc}"
        )
    finally:
        if previous_state_home is None:
            os.environ.pop("CTX_STATE_HOME", None)
        else:
            os.environ["CTX_STATE_HOME"] = previous_state_home

    for key in (
        "quiet_needle_survived",
        "loud_needle_survived",
        "retrieval_address",
    ):
        if key in replayed_sj and replayed_sj[key] != sj.get(key):
            failures.append(
                f"evals/field-needle-record.json: sj {key} is {sj.get(key)!r}, "
                f"current replay produced {replayed_sj[key]!r}."
            )
    if field_token_replayed and replayed_sj.get("out_tokens") != visible_tokens:
        failures.append(
            "evals/field-needle-record.json: sj out_tokens is "
            f"{visible_tokens:,}, current replay produced "
            f"{replayed_sj.get('out_tokens')!r}."
        )
    if not quiet_needle_survived:
        failures.append(
            "evals/field-needle-record.json: the straitjacket arm no longer "
            "supports the published claim that the quiet needle survives."
        )
    if not retrieval_address:
        failures.append(
            "evals/field-needle-record.json: the straitjacket arm no longer "
            "supports the published claim that the digest emits a retrieval address."
        )

    field_claims = (
        f"{raw_tokens:,}",
        f"{visible_tokens:,}",
        f"{needle_line:,}",
    )
    for rel in (
        "README.md",
        "docs/WHY-STRAITJACKET.md",
        "site/src/content/docs/docs.mdx",
    ):
        text = _read(root, rel)
        missing = [value for value in field_claims if value not in text]
        if missing:
            failures.append(
                f"{rel}: field-needle headline is missing record-derived "
                f"value(s) {', '.join(missing)}."
            )

    field_receipt = _read(root, "evals/field-needle-2026-07-20.md")
    expected_row_values = (
        f"| {visible_tokens:,} |",
        f"| {ratio:,}× |",
        "| **SURVIVED** | **yes** |",
    )
    if not all(value in field_receipt for value in expected_row_values):
        failures.append(
            "evals/field-needle-2026-07-20.md: straitjacket table does not "
            f"match the JSON record ({visible_tokens:,} tokens, {ratio:,}×)."
        )

    anchor_record = _json(root, "evals/anchor-drift-2026-08-20.json")
    from evals.anchor_drift import run as run_anchor_drift

    replayed_anchor = run_anchor_drift(
        seed=int(anchor_record["seed"]), files=int(anchor_record["files"])
    )
    if replayed_anchor != anchor_record:
        failures.append(
            "evals/anchor-drift-2026-08-20.json: record does not match the "
            "commit-pinned corpus and current resolver; rerun "
            "`python evals/anchor_drift.py --json` and review the receipt."
        )

    anchor = anchor_record["total"]
    anchored_wrong = int(anchor["anchored_wrong"])
    anchor_claims = (
        f"{int(anchor['cases']):,}",
        f"{int(anchor['relocated']):,}",
        f"{int(anchor['refused']):,}",
    )
    for rel in ("README.md", "docs/WHY-STRAITJACKET.md"):
        text = _read(root, rel)
        missing = [value for value in anchor_claims if value not in text]
        if missing:
            failures.append(
                f"{rel}: anchor-drift claim is missing record-derived "
                f"value(s) {', '.join(missing)}."
            )
        if anchored_wrong != 0:
            failures.append(
                f"{rel}: claims zero wrong-content resolutions, but the "
                f"anchor-drift record reports {anchored_wrong}."
            )
        elif not re.search(r"wrong content\s+zero\s+times", text, re.IGNORECASE):
            failures.append(
                f"{rel}: anchor-drift summary must state the record-derived "
                "zero wrong-content result."
            )

    if failures:
        print("Documentation fact-check failures:", file=sys.stderr)
        for f in failures:
            print(f"  - {f}", file=sys.stderr)
        return 1

    print(
        f"Documentation facts: PASS (version v{version}, "
        f"{intent_total} ctx ask intents, {tests:,} test functions, "
        f"field needle {raw_tokens:,}→{visible_tokens:,})"
    )
    return 0


def _check_module_count_claims(root=None) -> list[str]:
    """Fail if top-level or docs markdown claims a hardcoded module count that
    drifted away from ``src/ctx/``."""
    from pathlib import Path as _Path
    import re as _re

    repo = _Path(root) if root is not None else _Path(__file__).resolve().parent.parent
    top_count = sum(1 for p in (repo / "src" / "ctx").glob("*.py") if p.name != "__init__.py")
    all_count = sum(1 for _ in (repo / "src" / "ctx").rglob("*.py"))
    errors: list[str] = []
    targets = sorted([*repo.glob("*.md"), *(repo / "docs").rglob("*.md")])
    for path in targets:
        if path.name == "CHANGELOG.md":
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            if "src/ctx" not in line and path.name != "CONTRIBUTING.md":
                continue
            for m in _re.finditer(r"~?\b(\d+)\s+(?:top-level\s+|python\s+)?modules\b", line, _re.I):
                claimed = int(m.group(1))
                if claimed not in (top_count, all_count):
                    errors.append(
                        f"{path.relative_to(repo)}:{lineno}: claims {m.group(0)!r}, "
                        f"but src/ctx/ has {top_count} top-level modules ({all_count} .py files)"
                    )
    return errors


if __name__ == "__main__":
    mod_errors = _check_module_count_claims()
    if mod_errors:
        for err in mod_errors:
            print(f"Documentation facts: FAIL: {err}", file=sys.stderr)
        raise SystemExit(1)
    raise SystemExit(main())
