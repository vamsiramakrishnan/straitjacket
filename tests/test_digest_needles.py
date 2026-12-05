"""Gate `digest-needle`: planted needles survive (or are addressed in) the bounded digest.

Model-free property test over the PostToolUse emission gate (ctx.hook._emission_gate):
a Bash result of 2x / 10x / 100x the cap is planted with one needle at the head, middle
or tail, as a quiet token (`ZZNEEDLE-...`) or a signal (`ERROR: needle-...`), or as a
6-line Python traceback. Contract per case:

* head/tail needles are visible; a signal needle is visible at any position with its real
  `L<n>` coordinate;
* a quiet middle needle is absent but the digest names the omitted span containing it and
  a `ctx get run:<id>#stdout --lines a:b` handle;
* the stored stream equals the input byte for byte, and `ctx get --lines` returns the
  needle at its real line number;
* the digest is deterministic, including across a fresh state home.

The model-in-the-loop counterparts are evals/headroom_needle_v2.py and
evals/field_needle.py; this file is the floor (1.0) those studies are held to.

Scale: every cell of the 3 sizes x 3 positions x 3 kinds matrix runs, and the cap is read
from the hook rather than hard-coded. Runs are cached per module so the summary test does
not pay twice.
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys

import pytest

MULTS = (2, 10, 100)
POSITIONS = ("head", "middle", "tail")
KINDS = ("quiet", "signal", "trace")

TRACE = (
    "Traceback (most recent call last):",
    '  File "/app/svc.py", line 41, in f',
    "    return g(x)",
    '  File "/app/svc.py", line 17, in g',
    "    raise ValueError(x)",
    "ValueError: needle-{seed}",
)

_OMITTED = re.compile(r"omitted stdout:L(\d+)-L(\d+) \(([\d,]+) lines\)")
_RUN = re.compile(r"run:([0-9a-f]{12})")

CASES = [(m, p, k) for m in MULTS for k in KINDS for p in POSITIONS]


def _cap() -> int:
    from ctx import hook

    return hook._MAX_TOOL_OUTPUT_BYTES_DEFAULT


def build(mult: int, position: str, kind: str, *, utf8: bool = False) -> tuple[str, dict]:
    """Deterministic filler of about mult*cap bytes with one needle planted.

    Returns (text, info) where info has the needle's 1-based line numbers (`lines`), the
    needle strings (`needles`), and the total line count `n`.
    """
    seed = f"{mult}-{position}-{kind}"
    if utf8:
        def filler(i: int) -> str:
            return f"é漢字 frame {i:06d} ok"
    else:
        def filler(i: int) -> str:
            return f"frame {i:06d} ok"

    width = len(filler(1).encode("utf-8")) + 1
    n = _cap() * mult // width
    lines = [filler(i) for i in range(1, n + 1)]
    span = len(TRACE) if kind == "trace" else 1
    first = {"head": 2, "middle": n // 2, "tail": n - span}[position]
    if kind == "quiet":
        planted = [f"ZZNEEDLE-{seed}"]
    elif kind == "signal":
        planted = [f"ERROR: needle-{seed}"]
    else:
        planted = [t.format(seed=seed) for t in TRACE]
    lines[first - 1:first - 1 + span] = planted
    text = "\n".join(lines) + "\n"
    return text, {"n": n, "first": first, "needles": planted,
                  "lines": list(range(first, first + span))}


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    root = tmp_path_factory.mktemp("digest-needles")
    mp = pytest.MonkeyPatch()
    mp.setenv("HOME", str(root / "home"))
    mp.setenv("CTX_STATE_HOME", str(root / "state"))
    mp.delenv("CTX_CONVERSATION_ID", raising=False)
    mp.delenv("CTX_TURN_ID", raising=False)
    ws = root / "proj"
    ws.mkdir()
    (ws / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "."], cwd=ws, check=True)
    yield {"ws": ws, "cache": {}}
    mp.undo()


def _run_post(ws, text: str) -> dict:
    from ctx import hook

    payload = {"tool_name": "Bash", "cwd": str(ws), "tool_response": {"stdout": text, "stderr": ""}}
    stdin, stdout = sys.stdin, sys.stdout
    sys.stdin = io.StringIO(json.dumps(payload))
    sys.stdout = io.StringIO()
    try:
        hook.main_post_tool_use("claude-code")
        out = sys.stdout.getvalue()
    finally:
        sys.stdin, sys.stdout = stdin, stdout
    return json.loads(out)


def _digest(result: dict) -> str:
    uto = result["hookSpecificOutput"]["updatedToolOutput"]
    assert isinstance(uto, dict) and uto.get("stderr") == ""
    return uto["stdout"]


def _probe(env, mult: int, position: str, kind: str, utf8: bool = False) -> dict:
    key = (mult, position, kind, utf8)
    if key not in env["cache"]:
        text, info = build(mult, position, kind, utf8=utf8)
        digest = _digest(_run_post(env["ws"], text))
        env["cache"][key] = {"text": text, "digest": digest, **info}
    return env["cache"][key]


def _stored_and_window(env, digest: str, line: int):
    from ctx.retrieval import Selector, get
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    rid = _RUN.search(digest)[1]
    wsp = resolve_workspace(str(env["ws"]))
    store = Store(wsp.workspace_id)
    try:
        manifest = store.get_manifest(rid)
        blob = store.get_blob(str(manifest["streams"]["stdout"]["blob"]).removeprefix("sha256:"))
        window = get(store, wsp, f"run:{rid}#stdout", Selector(lines=(max(1, line - 1), line + 1)))
    finally:
        store.close()
    return rid, blob, window


def _check(env, mult, position, kind):
    c = _probe(env, mult, position, kind)
    digest, text = c["digest"], c["text"]
    n_bytes = len(text.encode("utf-8"))
    assert n_bytes >= mult * _cap() - 64
    # 1. bounded: far smaller than the input and under the cap.
    out_bytes = len(digest.encode("utf-8"))
    assert out_bytes < _cap() and out_bytes * 4 < n_bytes

    exact = {"quiet": position != "middle", "signal": True, "trace": True}[kind]
    shown = [f"L{ln}: {t}" for ln, t in zip(c["lines"], c["needles"])]
    if kind == "trace":
        shown = shown[:2]  # the digest excerpts the Traceback header and first frame
    handle_ok = True
    if exact:
        for s in shown:
            assert s in digest, s
    else:
        needle = c["needles"][0]
        assert needle not in digest
        m = _OMITTED.search(digest)
        assert m, digest
        a, b, count = int(m[1]), int(m[2]), int(m[3].replace(",", ""))
        assert count == b - a + 1 and a <= c["first"] <= b
        # Head, omitted span and tail tile the stream: no line is neither shown nor addressed.
        heads = [int(x) for x in re.findall(r"^\s+head stdout:L(\d+):", digest, re.M)]
        tails = [int(x) for x in re.findall(r"^\s+tail stdout:L(\d+):", digest, re.M)]
        assert heads == list(range(1, a)) and len(heads) >= 1
        assert tails == list(range(b + 1, c["n"] + 1)) and len(tails) >= 1
        rid = _RUN.search(digest)[1]
        handle_ok = f"ctx get run:{rid}#stdout --lines {a}:{b}" in digest
        assert handle_ok

    rid, blob, window = _stored_and_window(env, digest, c["first"])
    # 5. the stream is stored whole, and the line-addressed read returns the needle at its index.
    roundtrip = blob == text.encode("utf-8")
    assert roundtrip
    body = window.splitlines()[2:]
    lo = max(1, c["first"] - 1)
    assert body[c["first"] - lo] == f"L{c['first']}: {c['needles'][0]}"
    # Measured, not assumed: did every expected needle line appear verbatim in the digest?
    survived = all(s in digest for s in shown)
    return c, exact, handle_ok, roundtrip, survived


@pytest.mark.parametrize("mult,position,kind", CASES, ids=lambda v: str(v))
def test_planted_needle(env, mult, position, kind):
    _check(env, mult, position, kind)


@pytest.mark.parametrize("mult,position", [(m, p) for m in MULTS for p in POSITIONS], ids=str)
@pytest.mark.xfail(
    strict=True,
    reason="strong-error regex lacks a '<Name>Error:' alternative, so the decisive 'ValueError: ...' "
           "line is never ranked or excerpted (only the Traceback header and a frame are shown, "
           "and no omitted-span handle is emitted): src/ctx/digest/text.py:55 (_STRONG_ERR_RE); "
           "excerpt window in src/ctx/digest/evidence_map.py via DigestBase.evidence_map "
           "(src/ctx/digest/base.py:320)",
)
def test_traceback_exception_line_is_shown(env, mult, position):
    c = _probe(env, mult, position, "trace")
    last = f"L{c['lines'][-1]}: {c['needles'][-1]}"
    assert last in c["digest"]


def test_digest_is_deterministic(env, tmp_path, monkeypatch):
    """Same state home: byte-identical (the run id is content-addressed there). Fresh state
    home and workspace: identical once the run id, which is scoped to the store, is masked."""
    cases = [(2, p, k) for p in POSITIONS for k in KINDS]
    first = {c: _probe(env, *c)["digest"] for c in cases}
    for c in cases:
        assert _digest(_run_post(env["ws"], build(*c)[0])) == first[c], c

    ws2 = tmp_path / "proj2"
    ws2.mkdir()
    (ws2 / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "."], cwd=ws2, check=True)
    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state2"))

    def mask(d: str) -> str:
        return _RUN.sub("run:<id>", d)

    for c in cases:
        again = _digest(_run_post(ws2, build(*c)[0]))
        assert mask(again) == mask(first[c]), c


def test_multibyte_filler_keeps_byte_size_and_needle(env):
    text, info = build(2, "middle", "signal", utf8=True)
    assert len(text.encode("utf-8")) >= 2 * _cap() - 64 and len(text) < len(text.encode("utf-8"))
    c = _probe(env, 2, "middle", "signal", utf8=True)
    assert f"L{info['first']}: ERROR: needle-2-middle-signal" in c["digest"]
    assert "�" not in c["digest"]
    assert c["digest"].encode("utf-8").decode("utf-8") == c["digest"]
    _rid, blob, _w = _stored_and_window(env, c["digest"], info["first"])
    assert blob == text.encode("utf-8")


def test_single_long_line_straddling_the_cap_with_multibyte_char(env):
    cap = _cap()
    # A 3-byte char starts one byte before the cap boundary, so a byte-wise cut would split it.
    text = "a" * (cap - 1) + "漢" + "é" * ((3 * cap - cap - 4) // 2) + "b" * 4
    assert len(text.encode("utf-8")) >= 3 * cap - 1
    assert "\n" not in text
    digest = _digest(_run_post(env["ws"], text))
    assert "�" not in digest
    assert digest.encode("utf-8").decode("utf-8") == digest
    assert len(digest.encode("utf-8")) < cap
    _rid, blob, _w = _stored_and_window(env, digest, 1)
    assert blob == text.encode("utf-8")
    assert blob.decode("utf-8") == text


def test_needle_probe_receipt(env):
    rows = []
    for mult, position, kind in CASES:
        c, exact, handle_ok, roundtrip, survived = _check(env, mult, position, kind)
        rows.append((mult, position, kind, exact, handle_ok, roundtrip, survived))
    n = len(rows)
    visible = [r for r in rows if r[3]]
    addressed = [r for r in rows if not r[3]]
    ht = sum(1 for r in visible if r[6])  # needle line text present in the digest
    oa = sum(1 for r in addressed if r[4])
    rt = sum(1 for r in rows if r[5])
    assert ht == len(visible) and oa == len(addressed) and rt == n  # each count is measured
    line = (f"needle-probe: n={n} head/tail={ht}/{len(visible)} "
            f"omitted-addressed={oa}/{len(addressed)} roundtrip={rt}/{n}")
    print(line)  # visible with -s; no file is written
