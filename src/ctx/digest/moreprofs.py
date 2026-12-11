"""Additional deterministic digest profiles: Go test, Jest/Vitest,
compiler/linter diagnostics, and git diff (SPEC §9)."""

from __future__ import annotations

import re
from collections import Counter

from ctx.digest.base import DigestContext, Profile
from ctx.textutil import EVIDENCE_LINE_CHARS, clip_redacting, fmt_int

_GO_FAIL_RE = re.compile(r"^--- FAIL: (\S+)", re.MULTILINE)
_GO_PKG_RE = re.compile(r"^(ok|FAIL|---)\s", re.MULTILINE)


def _fail_item(node: str, cls: str | None, location: str | None, rank: int,
               stream: str, line: int):
    """One failing-test EvidenceItem, built the same way for every runner."""
    from ctx.evidence import EvidenceItem

    return EvidenceItem(
        id=node,
        kind="failing_test",
        severity="error",
        summary=f"fail: {node}",
        failure_class=cls or "TestFailure",
        location=location,
        causal_rank=rank,
        attributes={"stream": stream, "line": line},
    )


def _graph_of(profile, items):
    """The EvidenceGraph wrapper, identical across runners.

    Note the outcome vocabulary is the GRAPH's ("pass"/"fail"/...), not the
    run-outcome words used elsewhere -- getting that wrong once raised inside
    a fail-open caller and reported the census as merely empty.
    """
    from ctx.evidence import EvidenceGraph

    return EvidenceGraph(
        family=profile.version.split("/")[0],
        profile_version=profile.version,
        outcome="fail" if items else "pass",
        aggregate={"failing": len(items)},
        items=tuple(items),
        artifacts={},
    )


class GoTestProfile(Profile):
    """v2 (SWE-bench multilingual mine, gin-4003): v1 named only the first
    failure; the failing census is the work queue, and the innermost
    non-test .go frame in the failure block names the implicated product
    file — gold-anchored replay flagged its omission as a digest-dropped
    defect."""

    version = "gotest/v2"

    def extract(self, ctx: DigestContext):
        """Fact-tier extraction (see Profile.extract).

        `go test` prints `--- FAIL: TestX` followed by indented
        `file_test.go:12: message` lines; the FIRST of those is the assertion
        that failed, which is the coordinate a fix lands on.
        """
        items = []
        for view in (ctx.stdout, ctx.stderr):
            lines = view.text_lines
            for i, ln in enumerate(lines, start=1):
                m = re.match(r"^\s*--- FAIL: (?P<name>\S+)", ln)
                if not m:
                    continue
                # BACKWARDS. `go test` prints the assertion under `=== RUN`
                # and the `--- FAIL:` banner AFTER it, so scanning forward
                # from the banner finds the next test's output or nothing.
                location = None
                for j in range(i - 2, max(-1, i - 42), -1):
                    if j < 0:
                        break
                    if re.match(r"^\s*(---|===)\s", lines[j]):
                        break  # crossed into the previous test's block
                    loc = re.match(
                        r"^\s+(?P<file>[\w./-]+\.go):(?P<line>\d+):", lines[j]
                    )
                    if loc:
                        location = f"{loc.group('file')}:{loc.group('line')}"
                items.append(
                    _fail_item(m.group("name"), "TestFailure", location,
                               len(items), view.name, i)
                )
        return _graph_of(self, items)

    def detect(self, ctx: DigestContext) -> str | None:
        argv = ctx.manifest["argv"]
        if len(argv) >= 2 and argv[0] == "go" and argv[1] == "test":
            return "argv invokes go test"
        head = ctx.stdout.text[:4000]
        if "--- FAIL:" in head or ("=== RUN" in head and "--- PASS:" in ctx.stdout.text):
            return "stdout contains go test markers"
        return None

    def render(self, ctx: DigestContext) -> str:
        text = ctx.stdout.text
        lines = text.splitlines()
        fails = _GO_FAIL_RE.findall(text)
        passes = len(re.findall(r"^--- PASS: ", text, re.MULTILINE))
        pkg_ok = len(re.findall(r"^ok\s", text, re.MULTILINE))
        pkg_fail = len(re.findall(r"^FAIL\s", text, re.MULTILINE))
        # Non-verbose go test prints no --- PASS lines: a passed count is
        # only knowable (and only claimed exact) when verbose markers show.
        verbose = "=== RUN" in text or passes > 0
        passed_part = f"passed {fmt_int(passes)} · " if verbose else ""
        summary = [
            "summary:",
            f"  tests (exact): {passed_part}failed {fmt_int(len(fails))}"
            f" · packages ok {pkg_ok} · packages failed {pkg_fail}",
        ]
        shown = 1
        cap = len(fails) if getattr(ctx, "dense", False) else 10
        listed = 0
        first_fail_i = None
        for i, line in enumerate(lines, start=1):
            m = re.match(r"^--- FAIL: (\S+)", line)
            if m:
                if first_fail_i is None:
                    first_fail_i = i
                if listed < cap:
                    summary.append(f"  failing: {m.group(1)} · stdout:L{i}")
                    shown += 1
                listed += 1
        if listed > cap:
            summary.append(f"  … {fmt_int(listed - cap)} more failing tests")
        if first_fail_i is not None:
            # First detail line of the first failure block.
            for j in range(first_fail_i, min(first_fail_i + 8, len(lines))):
                if re.match(r"^\s+\S", lines[j]):
                    summary.append(
                        f"  first failure stdout:L{j + 1}: {clip_redacting(lines[j].strip(), EVIDENCE_LINE_CHARS)}"
                    )
                    shown += 1
                    break
            # Implicated frame: the first .go:line reference that is repo
            # code — not the test file, not a dependency from the module
            # cache, not GOROOT/runtime/testing. That frame names the
            # product file under test (gin-4003: gin.go:693 rode testify's
            # Error Trace while every earlier frame was scaffolding).
            _SCAFFOLD = ("/pkg/mod/", "/go/src/", "/usr/local/go", "/libexec/go")
            for j in range(first_fail_i, len(lines)):
                fm = re.search(r"(\S+?\.go):(\d+)", lines[j])
                if not fm:
                    continue
                p = fm.group(1)
                if p.endswith("_test.go") or any(s in p for s in _SCAFFOLD):
                    continue
                summary.append(
                    f"  implicated frame stdout:L{j + 1}: {p.rsplit('/', 1)[-1]}:{fm.group(2)}"
                )
                shown += 1
                break
        rid = "run:PENDING"
        suggestions = [f"ctx search {rid} 'FAIL' --context 4"]
        if fails:
            suggestions.insert(0, f"ctx search {rid} '{fails[0]}' --context 6")
        return "\n".join(
            ctx.header_lines() + summary + self.coverage_lines(ctx, shown) + self.next_lines(ctx, suggestions)
        )


_CARGO_RESULT_RE = re.compile(
    r"^test result: (?P<status>ok|FAILED)\. (?P<passed>\d+) passed; (?P<failed>\d+) failed; "
    r"(?P<ignored>\d+) ignored; (?P<measured>\d+) measured; (?P<filtered>\d+) filtered out",
    re.MULTILINE,
)
_CARGO_FAILED_RE = re.compile(r"^test (\S+) \.\.\. FAILED$")
_CARGO_PANIC_RE = re.compile(r"panicked at (?P<loc>\S+?:\d+:\d+)")


class CargoTestProfile(Profile):
    """Rust test harness (``cargo test`` / bare libtest binaries).

    Measured motivation (evals/coverage-corpus-2026-07-19.md): 150 tests with
    6 failures under text/v1 compressed 26× but named exactly one failing
    test — the spec3 lesson (a test digest without a failing census starves
    the fix loop) replayed on a second runner. Detection is anchored on the
    ``test result:`` shape, never argv alone, so ``cargo test`` runs that die
    in the compiler correctly fall through to lint/build profiles.
    """

    version = "cargotest/v1"

    def extract(self, ctx: DigestContext):
        """Fact-tier extraction (see Profile.extract). Cargo prints the
        failing test names in one block and the panic locations in another,
        so the panics are collected first and paired by order."""
        panics: list[str] = []
        names: list[tuple[str, str, int]] = []
        for view in (ctx.stdout, ctx.stderr):
            for i, ln in enumerate(view.text_lines, start=1):
                fm = _CARGO_FAILED_RE.match(ln.strip())
                if fm:
                    names.append((fm.group(1), view.name, i))
                pm = _CARGO_PANIC_RE.search(ln)
                if pm:
                    loc = pm.group("loc")
                    # `file:line:col` -> `file:line`; the fact table's
                    # location grammar is file:line.
                    parts = loc.rsplit(":", 1)
                    panics.append(parts[0] if len(parts) == 2 else loc)
        items = [
            _fail_item(name, "panic", panics[k] if k < len(panics) else None,
                       k, stream, line)
            for k, (name, stream, line) in enumerate(names)
        ]
        return _graph_of(self, items)

    def detect(self, ctx: DigestContext) -> str | None:
        combined = ctx.stdout.text + "\n" + ctx.stderr.text
        if not _CARGO_RESULT_RE.search(combined):
            return None
        if not re.search(r"^running \d+ tests?$", combined, re.MULTILINE):
            return None
        argv = ctx.manifest["argv"]
        if argv and argv[0].rsplit("/", 1)[-1] == "cargo":
            return "argv is cargo with libtest result lines"
        return "libtest 'running N tests' + 'test result:' shape"

    def render(self, ctx: DigestContext) -> str:
        combined = ctx.stdout.text + "\n" + ctx.stderr.text
        passed = failed = ignored = 0
        suites_ok = suites_failed = 0
        for m in _CARGO_RESULT_RE.finditer(combined):
            passed += int(m.group("passed"))
            failed += int(m.group("failed"))
            ignored += int(m.group("ignored"))
            if m.group("status") == "ok":
                suites_ok += 1
            else:
                suites_failed += 1
        summary = [
            "summary:",
            f"  tests (exact): passed {fmt_int(passed)} · failed {fmt_int(failed)}"
            f" · ignored {fmt_int(ignored)} · suites ok {suites_ok} · failed {suites_failed}",
        ]
        shown = 1

        # Failing-test census: one line per failure with real coordinates —
        # the census is the work queue (rtk-corpus lesson: structure at equal
        # budget, and per-item addresses for the repair loop).
        cap = failed if getattr(ctx, "dense", False) else 10
        listed = 0
        for view in (ctx.stdout, ctx.stderr):
            for i, ln in enumerate(view.text_lines, start=1):
                fm = _CARGO_FAILED_RE.match(ln)
                if fm:
                    if listed < cap:
                        summary.append(f"  failing: {fm.group(1)} · {view.name}:L{i}")
                        shown += 1
                    listed += 1
        if listed > cap:
            summary.append(f"  … {fmt_int(listed - cap)} more failing tests (complete list in 'failures:' section)")

        # First panic region inline: location + message line, anticipatory.
        for view in (ctx.stdout, ctx.stderr):
            done = False
            for i, ln in enumerate(view.text_lines, start=1):
                pm = _CARGO_PANIC_RE.search(ln)
                if pm:
                    msg = ""
                    rest = ln.split(pm.group(0), 1)[1].lstrip(": ").strip()
                    nxt = view.text_lines[i] if i < len(view.text_lines) else ""
                    msg = rest or nxt.strip()
                    summary.append(
                        f"  first panic {view.name}:L{i}: {pm.group('loc')}: {clip_redacting(msg, 140)}"
                    )
                    shown += 1
                    done = True
                    break
            if done:
                break

        rid = "run:PENDING"
        suggestions = [f"ctx search {rid} 'FAILED' --context 0"]
        if failed:
            suggestions.insert(0, f"ctx search {rid} 'panicked at' --context 4")
        return "\n".join(
            ctx.header_lines()
            + summary
            + self.coverage_lines(ctx, shown)
            + self.next_lines(ctx, suggestions)
        )


_UNITTEST_RAN_RE = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)
# OK may carry metadata: `OK (skipped=1)`, `OK (expected failures=2)`.
_UNITTEST_VERDICT_RE = re.compile(
    r"^(?:OK(?: \([^)]+\))?|FAILED \((?P<detail>[^)]+)\))\s*$", re.MULTILINE
)
_UNITTEST_FAIL_RE = re.compile(r"^(FAIL|ERROR): (\S+) \(([\w.]+)\)")


class UnittestProfile(Profile):
    """Python unittest runner shape — vanilla unittest and Django's
    ``runtests.py``. Measured motivation (SWE-bench mine, 2026-07-19):
    Django failure floods fell to text/v1 with no failing census; SPEC §9
    lists unittest as a required row. Same lesson, third runner: the
    census is the work queue."""

    version = "unittest/v1"

    def detect(self, ctx: DigestContext) -> str | None:
        combined = ctx.stdout.text + "\n" + ctx.stderr.text
        if not _UNITTEST_RAN_RE.search(combined):
            return None
        if not _UNITTEST_VERDICT_RE.search(combined):
            return None
        return "unittest 'Ran N tests' + OK/FAILED verdict shape"

    def extract(self, ctx: DigestContext):
        """Fact-tier extraction (see Profile.extract).

        The render path already finds every failing test and its innermost
        traceback frame; the fact tier needs the same two things in typed
        form -- an identity and a `file:line` the JOIN can land on. This
        reuses the render path's own regexes so the census and the digest
        cannot disagree about what failed.
        """
        from ctx.evidence import EvidenceGraph, EvidenceItem

        items: list[EvidenceItem] = []
        for view in (ctx.stdout, ctx.stderr):
            lines = view.text_lines
            for i, ln in enumerate(lines, start=1):
                fm = _UNITTEST_FAIL_RE.match(ln)
                if not fm:
                    continue
                kind_word, test, cls = fm.group(1), fm.group(2), fm.group(3)
                # Python 3.11+ prints `FAIL: test_x (mod.Class.test_x)` --
                # the method is already in the parens -- while older versions
                # print `(mod.Class)`. Appending unconditionally gave
                # `mod.Class.test_x.test_x` as the identity.
                node = cls if cls.split(".")[-1] == test else f"{cls}.{test}"
                # The INNERMOST frame is the file a fix lands in -- the same
                # choice the renderer makes, and the same one the pytest
                # extractor makes with its deepest locus.
                location = exc = None
                for j in range(i, min(i + 60, len(lines))):
                    fr = re.match(r'^\s+File "(?P<file>[^"]+)", line (?P<line>\d+)', lines[j])
                    if fr:
                        # A traceback carries the ABSOLUTE path; every other
                        # row in the fact table is repo-relative, and a JOIN
                        # against the corpus only lands if this one is too.
                        # An address, not a label: a file outside the
                        # workspace has no repo-relative form, and the
                        # basename fallback would emit `repo:test_x.py` for
                        # something that resolves to nothing. No location
                        # beats a location that lies.
                        rel = None
                        try:
                            rel = ctx.ws.rel_if_inside(fr.group("file"))
                        except Exception:
                            rel = None
                        location = f"{rel}:{fr.group('line')}" if rel else None
                    em = re.match(r"^(?P<cls>\w+(?:\.\w+)*(?:Error|Exception))\b", lines[j])
                    if em:
                        exc = em.group("cls")
                        break
                items.append(
                    EvidenceItem(
                        id=node,
                        kind="failing_test",
                        severity="error",
                        summary=f"{kind_word.lower()}: {node}",
                        failure_class=exc or kind_word.title(),
                        location=location,
                        causal_rank=len(items),
                        attributes={"stream": view.name, "line": i},
                    )
                )
        # The EvidenceGraph vocabulary is ("pass","fail","error","warning",
        # "unknown") -- not the run-outcome words used elsewhere. Getting it
        # wrong raised inside a fail-open caller, which reported the census
        # as merely EMPTY: a broken extractor and a clean run looked
        # identical from outside.
        outcome = "fail" if items else "pass"
        return EvidenceGraph(
            family="unittest",
            profile_version=self.version,
            outcome=outcome,
            aggregate={"failing": len(items)},
            items=tuple(items),
            artifacts={},
        )

    def render(self, ctx: DigestContext) -> str:
        combined = ctx.stdout.text + "\n" + ctx.stderr.text
        ran = sum(int(m.group(1)) for m in _UNITTEST_RAN_RE.finditer(combined))
        failures = errors = 0
        for m in _UNITTEST_VERDICT_RE.finditer(combined):
            for part in (m.group("detail") or "").split(","):
                k, _, v = part.strip().partition("=")
                if k == "failures":
                    failures += int(v or 0)
                elif k == "errors":
                    errors += int(v or 0)
        summary = [
            "summary:",
            f"  tests (exact): ran {fmt_int(ran)} · failures {fmt_int(failures)}"
            f" · errors {fmt_int(errors)}",
        ]
        shown = 1
        cap = (failures + errors) if getattr(ctx, "dense", False) else 10
        listed = 0
        for view in (ctx.stdout, ctx.stderr):
            for i, ln in enumerate(view.text_lines, start=1):
                fm = _UNITTEST_FAIL_RE.match(ln)
                if fm:
                    if listed < cap:
                        summary.append(
                            f"  {fm.group(1).lower()}: {fm.group(3)}.{fm.group(2)}"
                            f" · {view.name}:L{i}"
                        )
                        shown += 1
                    listed += 1
        if listed > cap:
            summary.append(f"  … {fmt_int(listed - cap)} more failing tests")
        # First failure region: the exception line AND the innermost
        # traceback frame. The frame names the file the fix lands in —
        # measured directly (SWE-bench django-13568: census-only rendering
        # dropped the gold file the traceback carried; gold-anchored replay
        # flagged it as the first digest-dropped defect).
        for view in (ctx.stdout, ctx.stderr):
            lines = view.text_lines
            for i, ln in enumerate(lines, start=1):
                if _UNITTEST_FAIL_RE.match(ln):
                    frame_j = exc_j = None
                    for j in range(i, min(i + 60, len(lines))):
                        if re.match(r'^\s+File "', lines[j]):
                            frame_j = j  # keep the LAST = innermost frame
                        if re.match(r"^\w+(\.\w+)*(Error|Exception)\b", lines[j]):
                            exc_j = j
                            break
                    if frame_j is not None:
                        summary.append(
                            f"  innermost frame {view.name}:L{frame_j + 1}: {clip_redacting(lines[frame_j].strip(), EVIDENCE_LINE_CHARS)}"
                        )
                        shown += 1
                    if exc_j is not None:
                        summary.append(
                            f"  first failure {view.name}:L{exc_j + 1}: {clip_redacting(lines[exc_j].strip(), EVIDENCE_LINE_CHARS)}"
                        )
                        shown += 1
                    break
            else:
                continue
            break
        rid = "run:PENDING"
        suggestions = [f"ctx search {rid} 'FAIL' 'ERROR' --context 0"]
        if failures or errors:
            suggestions.insert(0, f"ctx search {rid} 'Traceback' --context 6")
        return "\n".join(
            ctx.header_lines()
            + summary
            + self.coverage_lines(ctx, shown)
            + self.next_lines(ctx, suggestions)
        )


_JEST_SUMMARY_RE = re.compile(
    r"^(Tests|Test Suites):\s+(?P<body>.+)$", re.MULTILINE
)
_JEST_COUNT_RE = re.compile(r"(\d+) (failed|passed|skipped|todo|total)")
_JEST_FAIL_FILE_RE = re.compile(r"^\s*(?:FAIL|✕|×)\s+(.+)$", re.MULTILINE)


class JestProfile(Profile):
    version = "jest/v1"

    def extract(self, ctx: DigestContext):
        """Fact-tier extraction (see Profile.extract).

        Jest's summary names the failing FILE and not a line. The location is
        emitted as the file alone rather than fabricating `:1` -- the fact
        table's grammar wants file:line, so these are declared without a
        location instead of given a wrong one.
        """
        items = []
        for view in (ctx.stdout, ctx.stderr):
            for i, ln in enumerate(view.text_lines, start=1):
                fm = _JEST_FAIL_FILE_RE.match(ln)
                if not fm:
                    continue
                name = fm.group(1).strip()
                if not name or name.startswith("("):
                    continue
                items.append(
                    _fail_item(name, "TestFailure", None, len(items), view.name, i)
                )
        return _graph_of(self, items)

    def detect(self, ctx: DigestContext) -> str | None:
        joined = " ".join(ctx.manifest["argv"])
        combined = ctx.stdout.text + "\n" + ctx.stderr.text
        if _JEST_SUMMARY_RE.search(combined):
            if "jest" in joined or "vitest" in joined or "Test Suites:" in combined or "Test Files" in combined:
                return "jest/vitest summary lines present"
            return "test-runner summary lines present"
        return None

    def render(self, ctx: DigestContext) -> str:
        combined = ctx.stdout.text + "\n" + ctx.stderr.text
        summary = ["summary:"]
        for m in _JEST_SUMMARY_RE.finditer(combined):
            counts = dict((k, int(n)) for n, k in _JEST_COUNT_RE.findall(m.group("body")))
            label = m.group(1).lower()
            parts = " · ".join(f"{k} {fmt_int(v)}" for k, v in sorted(counts.items()))
            summary.append(f"  {label}: {parts}")
        shown = 0
        fail_names = _JEST_FAIL_FILE_RE.findall(combined)
        for name in list(dict.fromkeys(n.strip() for n in fail_names))[:3]:
            # Strip elapsed-time suffixes like "(12 ms)" — no timing noise.
            name = re.sub(r"\s*\(\d+\s*m?s\)\s*$", "", name)
            summary.append(f"  failing: {clip_redacting(name, 140)}")
            shown += 1
        rid = "run:PENDING"
        return "\n".join(
            ctx.header_lines()
            + summary
            + self.coverage_lines(ctx, shown or 1)
            + self.next_lines(ctx, [f"ctx search {rid} '●' 'FAIL' --context 4"])
        )


# path:line:col: severity: message  (gcc/clang/tsc/eslint/ruff/mypy/rustc-ish)
_DIAG_RE = re.compile(
    r"^(?P<path>[^\s:][^:\n]*):(?P<line>\d+)(?::\d+)?[:\s-]+\s*(?P<sev>error|warning|note)\b",
    re.MULTILINE | re.IGNORECASE,
)
#: A diagnostic "path" that is a log timestamp's date and hour.
_TIMESTAMP_PATH_RE = re.compile(r"^\[?\d{4}-\d{2}-\d{2}[ T]\d{2}$")
_BUILD_CMDS = {"tsc", "eslint", "ruff", "mypy", "pyright", "flake8", "pylint",
               "gcc", "g++", "clang", "clang++", "rustc", "cargo", "javac", "make", "ninja"}


class BuildProfile(Profile):
    version = "build/v1"

    def detect(self, ctx: DigestContext) -> str | None:
        prog = (ctx.manifest["argv"] or [""])[0].rsplit("/", 1)[-1]
        combined = ctx.stdout.text + "\n" + ctx.stderr.text
        hits = len(_DIAG_RE.findall(combined[:200_000]))
        if prog in _BUILD_CMDS and hits:
            return f"argv is build/lint tool with {hits} diagnostics"
        if hits >= 3:
            return f"{hits} compiler-style path:line diagnostics"
        return None

    def render(self, ctx: DigestContext) -> str:
        summary = ["summary:"]
        shown = 0
        sev_counts: Counter[str] = Counter()
        by_file: Counter[str] = Counter()
        for view in (ctx.stdout, ctx.stderr):
            for m in _DIAG_RE.finditer(view.text):
                sev_counts[m.group("sev").lower()] += 1
                # A log line's "YYYY-MM-DD HH:MM:SS ERROR" has the shape
                # path:line: severity with the date and hour as the "path";
                # it is a timestamp, not a file.
                if not _TIMESTAMP_PATH_RE.match(m.group("path")):
                    by_file[m.group("path")] += 1
        summary.append(
            "  diagnostics (exact): "
            + (" · ".join(f"{k} {fmt_int(v)}" for k, v in sorted(sev_counts.items())) or "none parsed")
        )
        if by_file:
            summary.append("  top files:")
            for path, n in sorted(by_file.most_common(4)):
                summary.append(f"    {path}  {n}")
                shown += 1
        rid = "run:PENDING"
        emap = self.evidence_map(ctx, above=summary)
        if emap is not None:
            map_lines, map_next, r = emap
            total = ctx.stdout.lines + ctx.stderr.lines
            # Two exact counts in one digest name what each counts: this one
            # is lines shaped `<path>:<line>: <severity>`, the map's is
            # error-like lines.
            parsed = ctx.stdout.parsed_fully and ctx.stderr.parsed_fully
            summary[1] = summary[1].replace(
                "diagnostics (exact):",
                "path:line: severity lines (exact" + ("" if parsed else " in the parsed part") + "):", 1)
            return "\n".join(
                ctx.header_lines()
                + summary
                + map_lines
                + self.coverage_lines(ctx, (shown + r.windows) or 1,
                                      max(0, total - r.excerpt_lines))
                + self.next_lines(ctx, map_next)
            )
        for view in (ctx.stderr, ctx.stdout):
            for i, ln in enumerate(view.text_lines, start=1):
                dm = _DIAG_RE.match(ln)
                if dm and dm.group("sev").lower() == "error":
                    summary.append(f"  first error {view.name}:L{i}: {clip_redacting(ln.strip(), EVIDENCE_LINE_CHARS)}")
                    shown += 1
                    break
            else:
                continue
            break
        return "\n".join(
            ctx.header_lines()
            + summary
            + self.coverage_lines(ctx, shown or 1)
            + self.next_lines(ctx, [f"ctx search {rid} 'error' --context 2"])
        )


class GitDiffProfile(Profile):
    version = "gitdiff/v1"

    def detect(self, ctx: DigestContext) -> str | None:
        argv = ctx.manifest["argv"]
        if argv and argv[0].rsplit("/", 1)[-1] == "git" and any(
            a in ("diff", "show", "log") for a in argv[1:3]
        ):
            return "argv invokes git diff/show/log"
        if ctx.stdout.text.startswith("diff --git "):
            return "stdout is unified diff"
        return None

    def render(self, ctx: DigestContext) -> str:
        text = ctx.stdout.text
        raw_lines = text.splitlines()
        adds = 0
        dels = 0
        file_spans: list[tuple[str, int, int, int, int]] = []
        current_path: str | None = None
        start_ln = 1
        f_adds = 0
        f_dels = 0
        for lineno, ln in enumerate(raw_lines, start=1):
            m = re.match(r"^diff --git a/(\S+) b/\S+", ln)
            if m:
                if current_path is not None:
                    file_spans.append((current_path, start_ln, lineno - 1, f_adds, f_dels))
                current_path = m.group(1)
                start_ln = lineno
                f_adds = 0
                f_dels = 0
            elif current_path is not None:
                if ln.startswith("+") and not ln.startswith("+++"):
                    f_adds += 1
                    adds += 1
                elif ln.startswith("-") and not ln.startswith("---"):
                    f_dels += 1
                    dels += 1
            else:
                if ln.startswith("+") and not ln.startswith("+++"):
                    adds += 1
                elif ln.startswith("-") and not ln.startswith("---"):
                    dels += 1
        if current_path is not None:
            file_spans.append((current_path, start_ln, len(raw_lines), f_adds, f_dels))

        commits = re.findall(r"^commit ([0-9a-f]{7,40})", text, re.MULTILINE)
        summary = ["summary:"]
        if commits:
            summary.append(f"  commits (exact): {fmt_int(len(commits))} · first {commits[0][:12]} · last {commits[-1][:12]}")
        if file_spans:
            summary.append(f"  files changed (exact): {fmt_int(len(file_spans))} · +{fmt_int(adds)} · -{fmt_int(dels)}")
            if len(file_spans) <= 24:
                summary.append(f"  files (exact, {len(file_spans)}/{len(file_spans)} shown):")
                for path, s_ln, e_ln, fa, fd in file_spans:
                    safe_path = clip_redacting(" ".join(path.split()), 120)
                    summary.append(f"    L{s_ln}-L{e_ln}: {safe_path} (+{fa}/-{fd})")
            else:
                ranked = sorted(file_spans, key=lambda row: (-(row[3] + row[4]), row[0]))[:16]
                summary.append("  largest changes:")
                for path, s_ln, e_ln, fa, fd in ranked:
                    safe_path = clip_redacting(" ".join(path.split()), 120)
                    summary.append(f"    L{s_ln}-L{e_ln}: {safe_path} (+{fa}/-{fd})")
                summary.append(f"    … +{fmt_int(len(file_spans) - 16)} more files")
        elif not commits:
            summary.append("  no diff hunks or commits parsed")
        rid = "run:PENDING"
        next_cmds = (
            [
                f"ctx get {rid}#stdout --lines {file_spans[0][1]}:{file_spans[0][2]}",
                f"ctx search {rid} 'diff --git' --context 0",
            ]
            if file_spans
            else [f"ctx search {rid} 'diff --git' --context 0"]
        )
        return "\n".join(
            ctx.header_lines()
            + summary
            + self.coverage_lines(ctx, min(len(file_spans), 24) or 1)
            + self.next_lines(ctx, next_cmds)
        )
