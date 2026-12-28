"""The compact delivery layout of a run digest.

``compact`` is a pure function of the full digest text: same facts, fewer
words. It only restates wording that ctx itself wrote; captured text is never
edited. A digest whose frame it does not recognise is returned unchanged.
"""

from __future__ import annotations

import os
import re

_HEAD = re.compile(r"^\[ctx run:([0-9a-f]+) profile=(\S+)\]$")
_STREAM = re.compile(r"^(stdout|stderr): ([\d,]+) lines · ([\d.,]+ [KMGT]?i?B)(?: · est ([\d,]+) tokens)?$")
_PARSED = re.compile(r"^  parsed: ([\d,]+)/([\d,]+) lines$")
_SHOWN = re.compile(r"^  shown: [\d,]+ spans? · omitted: ([\d,]+) lines$")
_ACCOUNT = re.compile(
    r"^evidence map \(exact([^)]*)\): ([\d,]+) error-like lines · ([\d,]+) distinct messages · "
    r"(?:[\d,]+ shown above \(([^)]*)\) · )?[\d,]+ shown with context · [\d,]+ listed · ([\d,]+) not listed$")
_WINDOW = re.compile(r"^  (stdout|stderr) L\d+-L\d+(?: · (.*))?:$")
_RECURS = re.compile(r"^L(\d+) recurs (×[\d,]+), last L(\d+)(.*)$", re.S)
_QUOTED = re.compile(r"^    L(\d+): ")
_FETCH = re.compile(r"^    (values|all lines) of L(\d+): (ctx get \S+) (--span \w+)$")
_ONE = re.compile(r"^    ×1  ((?:stderr:)?L\d+)  ")
_MANY = re.compile(r"^    (×[\d,]+)  first ((?:stderr:)?L\d+)  last ((?:stderr:)?L\d+)  ")
_CMD = re.compile(r"^  ctx (get|search) (run:[0-9a-f]+(?:#std(?:out|err))?) (.+)$")
_ROW = re.compile(r"^  row (\d+): (ctx get \S+ --json-pointer \S*/)(\d+)$")


def layout(ws, text: str, *, keep_command: bool = False) -> str:
    """``text`` as ``[budgets] digest_layout`` (or ``$CTX_DIGEST_LAYOUT``)
    asks for it. The stored digest is always the full one."""
    chosen = os.environ.get("CTX_DIGEST_LAYOUT") or ws.config.budgets.digest_layout
    return text if chosen == "full" else compact(text, keep_command=keep_command)


def has_error_map(text: str) -> bool:
    """Does this digest, in either layout, list error-like lines?"""
    return "evidence map (exact" in text or "\nerror-like: " in text


def compact(text: str, *, keep_command: bool = False) -> str:
    """The short form of ``text``. ``keep_command`` keeps the command line,
    for a result that arrives apart from the call that asked for it."""
    lines = text.split("\n")
    # A line of ctx's own ("densified: ...") may stand above the header.
    at = next((k for k, ln in enumerate(lines[:3]) if _HEAD.match(ln)), None)
    if at is None or len(lines) < at + 5:
        return text
    above, lines = lines[:at], lines[at:]
    head: list[str] = []
    i, command = 1, None
    streams: dict[str, tuple[str, str]] = {}
    extra: list[str] = []
    while i < len(lines):
        ln = lines[i]
        s = _STREAM.match(ln)
        if ln.startswith("cwd: ") and command is None:
            if ln != "cwd: .":
                extra.append(ln)
        elif ln.startswith("command: ") and command is None:
            command = ln
        elif ln.startswith("exit: "):
            head.append("exit " + ln[6:])
        elif s:
            streams[s[1]] = (s[2], s[3])
            if s[1] == "stderr":
                i += 1
                break
        else:
            return text                      # a frame this layout does not know
        i += 1
    if "stderr" not in streams or "stdout" not in streams:
        return text
    framed = lines[i:]
    # The frame at the end: coverage, then next.
    omitted = parsed = None
    nexts: list[str] = []
    try:
        c = len(framed) - 1 - framed[::-1].index("coverage:")
    except ValueError:
        c = len(framed)
    tail = framed[c + 1:]
    body = framed[:c]
    rest: list[str] = []
    in_next = False
    for ln in tail:
        p, s = _PARSED.match(ln), _SHOWN.match(ln)
        if p:
            parsed = p.groups()
        elif s:
            omitted = s[1]
        elif ln == "next:":
            in_next = True
        elif in_next and ln.startswith("  "):
            nexts.append(ln)
        else:
            in_next = False
            rest.append(ln)
    for name, (n, size) in streams.items():
        if n != "0" or size != "0 B" or name == "stdout":
            head.append(f"{name}: {n} lines · {size}")
    if omitted not in (None, "0"):
        head.append(f"{omitted} lines omitted")
    if parsed and parsed[0] != parsed[1]:
        head.append(f"only {parsed[0]} of {parsed[1]} lines parsed")
    # The bracket stays as it is: readers take the handle and profile from it.
    out = above + [lines[0] + " " + " · ".join(head)] + extra
    if keep_command and command:
        out.append(command)
    out += _body(body)
    out += [ln for ln in rest if ln]
    out += _next(nexts)
    return "\n".join(out)


def _body(body: list[str]) -> list[str]:
    out: list[str] = []
    in_map = False
    rows: list[re.Match] = []
    recurs: dict[str, re.Match] = {}
    fetch: dict[str, list[re.Match]] = {}
    at = ""                                   # "stderr:" inside a stderr excerpt

    def flush() -> None:
        if len(rows) > 1 and len({r[2] for r in rows}) == 1:
            out.append(f"  row N: {rows[0][2]}N for N = {', '.join(r[1] for r in rows)}")
        else:
            out.extend(r[0] for r in rows)
        rows.clear()

    for ln in body:
        r = _ROW.match(ln)
        if r and r[1] == r[3]:
            rows.append(r)
            continue
        flush()
        if ln == "summary:":
            continue
        a = _ACCOUNT.match(ln)
        if a:
            in_map = True
            note, total, distinct, above, unlisted = a.groups()
            txt = f"error-like: {total} lines, {distinct} distinct messages{note}"
            if above:
                txt += f", {above} above"
            out.append(f"{txt}, {unlisted} not listed:")
            continue
        if in_map and ln.startswith("  "):
            if ln.startswith("  excerpts (") or ln.startswith("  other messages ("):
                continue
            w = _WINDOW.match(ln)
            if w:
                notes = [_RECURS.match(x) for x in re.split(r" · (?=L\d+ recurs ×)", w[2] or "") if x]
                recurs, fetch = {x[1]: x for x in notes if x}, {}
                at = "stderr:" if w[1] == "stderr" else ""
                if all(notes):
                    continue
                recurs = {}
            f = _FETCH.match(ln)
            if f and f[2] in recurs:
                fetch.setdefault(f[2], []).append(f)
                continue
            quoted = _QUOTED.match(ln)
            if quoted:
                no, said = quoted[1], ln[quoted.end():]
                r2 = recurs.get(no)
                if r2 is None:
                    out.append(f"  {at}L{no}: {said}")
                    continue
                # The quoted line stands for many: say so on the line itself.
                out.append(f"  {r2[2]} first {at}L{no} last {at}L{r2[3]}: {said}"
                           + r2[4].replace(", varies: ", " · varies: ", 1))
                out.extend(_fetch_line(fetch.pop(no, []), r2[2]))
                continue
            if ln.startswith("  every error-like line is "):
                continue
            ln = _ONE.sub(r"  \1: ", ln)
            ln = _MANY.sub(r"  \1 first \2 last \3: ", ln)
            out.append("  " + ln[4:] if ln.startswith("    ") else ln)
            continue
        in_map = False
        out.append(ln)
    flush()
    return out


def _fetch_line(found: list[re.Match], count: str) -> list[str]:
    every = [f[4] for f in found if f[1] == "all lines"]
    values = [f[4] for f in found if f[1] == "values"]
    others = f"{int(count[1:].replace(',', '')) - 1:,}"
    # Said outright: read without it, the quoted line was taken for the answer.
    named = [f"the other {others} are not all shown: {a}" for a in every] + [f"values: {a}" for a in values]
    if not named:
        return []
    what, _, args = named[0].partition(": ")
    # The first command is whole, to copy; the others differ in their --span.
    return ["    " + "  ·  ".join([f"{what}: {found[0][3]} {args}", *named[1:]])]


def _next(cmds: list[str]) -> list[str]:
    """One line per verb and handle; the arguments stand side by side."""
    groups: dict[tuple[str, str], list[str]] = {}
    other: list[str] = []
    for c in cmds:
        m = _CMD.match(c)
        if m:
            groups.setdefault((m[1], m[2]), []).append(m[3])
        else:
            other.append(c.strip())
    for (verb, _), args in groups.items():
        # The one form every capture supports, where the digest's own
        # suggestions do not already show it.
        if verb == "get" and not any(a.startswith("--lines ") for a in args):
            args.append("--lines A:B")
    return [f"next: ctx {v} {h} " + "  or  ".join(a) for (v, h), a in groups.items()] + [f"next: {o}" for o in other]
