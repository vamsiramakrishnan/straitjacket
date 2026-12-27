"""``ctx decide``: one yes/no, choice or score question about a text (stdin
or a workspace file), answered by the hosted decision model (``[decider]``,
see :mod:`ctx.decider`).

Exit codes: 0 yes (or, for ``--choice``/``--score``, an answer), 1 no, 2
the decider is not ``on``, the input or flags are unusable, or the request
failed (timeout, HTTP error, missing key, malformed answer). From a
``ctx py`` script::

    import subprocess
    r = subprocess.run(["ctx", "decide", "Did the deploy fail?"], input=log,
                       capture_output=True, text=True)
    if r.returncode == 0: ...      # yes; r.stdout is "yes p=0.93"
"""

from __future__ import annotations

import sys

MAX_CHOICES = 32
MAX_LEVELS = 10
_LEVEL_SHOWN_CHARS = 80


def _fail(msg: str) -> int:
    print(f"ctx decide: {msg}", file=sys.stderr)
    return 2


def _questions(ns) -> tuple[dict, list[str] | None] | str:
    """``({"q": question}, levels or None)``, or an error message."""
    question = " ".join(str(ns.question or "").split())
    if not question:
        return "the question is empty"
    choices = getattr(ns, "choice", None) or []
    levels = getattr(ns, "score", None) or []
    if choices and levels:
        return "use --choice or --score, not both"
    if choices:
        if not 2 <= len(choices) <= MAX_CHOICES:
            return f"--choice takes 2 to {MAX_CHOICES} options (got {len(choices)})"
        criteria: dict[str, str] = {}
        for item in choices:
            cid, _, desc = str(item).partition("=")
            cid = cid.strip()
            if not cid or len(cid) > 128:
                return "a --choice id must be 1 to 128 characters (ID or ID=DESCRIPTION)"
            if cid in criteria:
                return f"--choice {cid!r} is given twice"
            criteria[cid] = desc.strip()
        return {"q": {"type": "choice", "instructions": question, "criteria": criteria}}, None
    if levels:
        if not 2 <= len(levels) <= MAX_LEVELS:
            return f"--score takes 2 to {MAX_LEVELS} levels, lowest first (got {len(levels)})"
        clean = [" ".join(str(v).split()) for v in levels]
        if any(not v for v in clean):
            return "a --score level is empty"
        return {"q": {"type": "score", "instructions": question, "criteria": clean}}, clean
    return {"q": {"type": "noul", "instructions": question}}, None


def _last(data: bytes, limit: int) -> bytes:
    """The last ``limit`` bytes of ``data``; none at all when ``limit`` is 0."""
    from ctx import bounds

    n = bounds.count(limit)
    return data[max(0, len(data) - n):] if n else b""


def _read_tail(fh, limit: int) -> tuple[bytes, int]:
    """(the last ``limit`` bytes of ``fh``, the total byte count)."""
    tail = b""
    total = 0
    while True:
        chunk = fh.read(1 << 16)
        if not chunk:
            break
        total += len(chunk)
        tail = _last(tail + chunk, limit)
    return tail, total


def _input(ws, ns, limit: int) -> tuple[bytes, int] | str:
    """(the input's tail bytes, its total size), or an error message."""
    path = getattr(ns, "file", None)
    if path:
        from ctx.workspace import PathEscapeError, WorkspaceError

        try:
            full = ws.confine(str(path), must_exist=True)
        except PathEscapeError as exc:
            return f"{exc}; to ask about a file outside the workspace, pipe it: " \
                   "ctx decide QUESTION < FILE"
        except WorkspaceError as exc:
            return str(exc)
        from ctx.read_delta import is_secret_or_internal_rel

        asked = ws.relativize_as_asked(str(path))
        candidates = (asked, ws.relativize(full))
        for candidate in candidates:
            if ws.is_ignored(candidate):
                return f"path is excluded by policy: {candidate}"
        if not full.is_file():
            return f"not a file: {asked}"
        for candidate in candidates:
            # The secret-path rules the guard applies to reads, which no
            # .ctxignore negation lifts: this file would leave the machine.
            if is_secret_or_internal_rel(candidate):
                return f"path is secret-bearing or ctx's own state, never sent: {candidate}"
        try:
            with open(full, "rb") as fh:
                return _read_tail(fh, limit)
        except OSError as exc:
            return f"cannot read {asked}: {exc.strerror or type(exc).__name__}"
    stdin = sys.stdin
    if stdin is None:
        return "give the text on stdin or with --file PATH"
    try:
        if stdin.isatty():
            return "give the text on stdin or with --file PATH"
    except (AttributeError, ValueError, OSError):
        pass
    buf = getattr(stdin, "buffer", None)
    if buf is not None:
        return _read_tail(buf, limit)
    text = stdin.read()
    data = text.encode("utf-8", "replace") if isinstance(text, str) else bytes(text or b"")
    return _last(data, limit), len(data)


def _p(value) -> str:
    return "unknown" if value is None else f"{float(value):.2f}"


def cmd_decide(ws, ns) -> int:
    import json

    if getattr(ns, "session_report", False):
        from ctx.session_shadow import report

        print(report(ws))
        return 0

    from ctx.config import user_config_path
    from ctx.decider import CONTEXT_CHARS, DeciderError, DeciderOff, ask

    built = _questions(ns)
    if isinstance(built, str):
        return _fail(built)
    questions, levels = built
    pol = ws.config.decider
    if pol.mode != "on":
        path = user_config_path() or "<account home>/.config/ctx/config.toml"
        state = "off" if pol.mode == "off" else "in shadow mode (it records, never answers)"
        return _fail(f'the decider is {state}; turn it on with [decider] mode = "on" in {path}')
    # Read CONTEXT_CHARS past what is sent, so a secret straddling the cut
    # (a long token, a private key's body) is judged with its start.
    got = _input(ws, ns, int(pol.max_input_bytes) + CONTEXT_CHARS)
    if isinstance(got, str):
        return _fail(got)
    data, total = got
    text = data.decode("utf-8", "replace")
    if not text.strip():
        return _fail("no input: give the text on stdin or with --file PATH")
    try:
        decision = ask(ws, pol, text, questions, op="decide")
    except DeciderOff:
        return _fail("the decider is off")
    except DeciderError as exc:
        return _fail(str(exc))
    if total > pol.max_input_bytes:
        print(f"ctx decide: the input is {total} bytes; at most its last {pol.max_input_bytes} "
              "were sent (the tail; [decider] max_input_bytes)", file=sys.stderr)
    answer = decision.answers["q"]
    p_yes = answer.get("p")
    code = 0 if answer["type"] != "noul" or float(p_yes) >= 0.5 else 1
    if getattr(ns, "as_json", False):
        print(json.dumps(answer, sort_keys=True, separators=(",", ":")))
        return code
    if answer["type"] == "noul":
        print(f"{'yes' if code == 0 else 'no'} p={_p(p_yes)}")
    elif answer["type"] == "choice":
        choice = answer["choice"]
        p = answer["probabilities"].get(choice, answer.get("confidence"))
        print(f"choice={choice} p={_p(p)}")
    else:
        score = float(answer["score"])
        n = len(levels or ())
        level = max(0, min(n - 1, int(score + 0.5)))
        shown = (levels or [""])[level][:_LEVEL_SHOWN_CHARS]
        p = answer["probabilities"].get(str(level), answer.get("confidence"))
        print(f"score={score:.2f} level={level} ({shown}) p={_p(p)}")
    return code
