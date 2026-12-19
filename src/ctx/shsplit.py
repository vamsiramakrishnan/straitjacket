"""Split a shell command into the simple commands it would run.

One conservative splitter for every rule of the form "a command is only as
permitted as its least permitted part": the guard's classifier and the
Claude Code permission check both ask it. It is quote-aware and splits on
every joiner the shell has: newline, ``;``, ``&&``, ``||``, ``|``, ``|&``,
``&``, a subshell or brace group, and it descends into command substitutions
(``$(...)``, backticks, ``<(...)``, ``>(...)``, also inside double quotes)
and into a here-document body that is fed to a shell. Anything it cannot
split with confidence (an unterminated quote or substitution, a ``case``
statement, nesting past a depth limit) gives None, which callers treat as
needing an ask.

Hot path: imports nothing but ``re``.
"""

from __future__ import annotations

import re

_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "mksh", "ash", "busybox"})
#: Words that open or continue a compound command; stripped from the front
#: of a segment so the command behind them is what gets classified.
_LEAD = frozenset({"if", "then", "else", "elif", "do", "while", "until", "!", "time", "{", "}"})
#: Segments that are only a closing keyword.
_CLOSE = frozenset({"fi", "done", "esac", "}", "then", "else", "do"})
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*$")
_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\[[^\]]*\])?\+?=")
# Longest operator first. Both segmentation and permission matching consume
# these from the original text, outside quotes and escapes.
REDIRECTION = re.compile(r"&>>?|<<<|<<-?|<>|<&|<|>>|>\||>&|>")
MAX_DEPTH = 4


class _Unsplittable(Exception):
    pass


def _match_close(s: str, i: int) -> int:
    """Index of the ``)`` closing the ``(`` at ``s[i]``, quote-aware."""
    depth = 0
    n = len(s)
    while i < n:
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                raise _Unsplittable("quote")
            i = j + 1
            continue
        if c == '"':
            i = _end_dquote(s, i) + 1
            continue
        if c == "`":
            j = s.find("`", i + 1)
            if j < 0:
                raise _Unsplittable("backtick")
            i = j + 1
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise _Unsplittable("paren")


def _match_brace(s: str, i: int, *, in_dquote: bool = False, depth: int = 0) -> int:
    """Index of the ``}`` closing the ``{`` at ``s[i]`` in ``${...}``.

    Tracks quotes, backslash escapes, and nested ``${...}`` expansions (never
    bare literal ``{``) while preserving outer double-quote context: inside
    ``"${...}"``, single quotes do not suppress command substitutions or closing
    braces in Bash. Rejects embedded command substitutions (``$(`` or backticks)
    anywhere they could execute.
    """
    if depth > MAX_DEPTH:
        raise _Unsplittable("parameter")
    i += 1  # step past the opening `{` of `${`
    n = len(s)
    while i < n:
        c = s[i]
        if c == "\\":
            if i + 1 >= n:
                raise _Unsplittable("parameter")
            i += 2
            continue
        if c == "'" and not in_dquote:
            j = s.find("'", i + 1)
            if j < 0:
                raise _Unsplittable("parameter")
            i = j + 1
            continue
        if c == '"':
            j = i + 1
            while j < n:
                dc = s[j]
                if dc == "\\":
                    if j + 1 >= n:
                        raise _Unsplittable("parameter")
                    j += 2
                    continue
                if dc == '"':
                    break
                if s.startswith("$(", j) or dc == "`":
                    raise _Unsplittable("parameter")
                if s.startswith("${", j):
                    j = _match_brace(s, j + 1, in_dquote=True, depth=depth + 1) + 1
                    continue
                j += 1
            else:
                raise _Unsplittable("parameter")
            i = j + 1
            continue
        if s.startswith("$(", i) or c == "`":
            raise _Unsplittable("parameter")
        if s.startswith("${", i):
            i = _match_brace(s, i + 1, in_dquote=in_dquote, depth=depth + 1) + 1
            continue
        if c == "}":
            return i
        i += 1
    raise _Unsplittable("parameter")


def _end_dquote(s: str, i: int) -> int:
    """Index of the ``"`` closing the one at ``s[i]``."""
    j = i + 1
    n = len(s)
    while j < n:
        c = s[j]
        if c == "\\":
            j += 2
            continue
        if c == '"':
            return j
        if s.startswith("$(", j):
            j = _match_close(s, j + 1) + 1
            continue
        if s.startswith("${", j):
            j = _match_brace(s, j + 1, in_dquote=True) + 1
            continue
        if c == "`":
            k = s.find("`", j + 1)
            if k < 0:
                raise _Unsplittable("backtick")
            j = k + 1
            continue
        j += 1
    raise _Unsplittable("dquote")


#: A redirection operator as a word of its own, with its descriptor: digits
#: or bash's ``{name}`` written right before it (``2>``, ``{fd}<&``).
REDIRECTION_WORD = re.compile(
    r"(?:\d+|\{[A-Za-z_][A-Za-z0-9_]*\})?(?:" + REDIRECTION.pattern + ")")
_DESCRIPTOR = re.compile(r"\d+|\{[A-Za-z_][A-Za-z0-9_]*\}")


def _unit_end(text: str, i: int) -> int:
    """One past the escape, quoted string or substitution that starts at
    ``text[i]`` (``i + 1`` for any other character)."""
    c = text[i]
    if c == "\\":
        return i + 2
    if c == "'":
        return text.index("'", i + 1) + 1
    if c == '"':
        return _end_dquote(text, i) + 1
    if text.startswith(("$(", "<(", ">("), i):
        return _match_close(text, i + 1) + 1
    if text.startswith("${", i):
        return _match_brace(text, i + 1) + 1
    if c == "`":
        return text.index("`", i + 1) + 1
    return i + 1


def space_redirections(text: str, mark: str = "", quote_units: bool = False) -> str | None:
    """``text``, one simple command, with a blank on each side of every
    redirection operator the shell reads in it (outside quotes, escapes and
    substitutions), so that a split on blanks gives each operator as a word
    of its own and its target as the next word, as the shell reads them:
    in ``<& 0 source s.sh``, ``0<& 0 . ./s.sh`` and ``source<f s.sh`` the
    word run is ``source`` or ``.``. An operator keeps its descriptor
    (digits or bash's ``{name}`` written right before it: ``2>& 1``,
    ``{fd}< f``), and ``mark`` goes in front of both, so a caller that
    takes quotes out after can still tell an operator from a quoted word
    (``'>'``). With ``quote_units`` each command or process substitution
    and backtick string outside double quotes is put in single quotes, so
    that such a split keeps it one word (``< <(echo a b) source s.sh``).
    None when the text does not scan (an unterminated quote or
    substitution)."""
    out: list[str] = []
    word = 0  # where the word being read starts in out
    i, n = 0, len(text)
    try:
        while i < n:
            c = text[i]
            if c in " \t\n":
                out.append(c)
                i += 1
                word = len(out)
                continue
            op = REDIRECTION.match(text, i) if c in "<>&" else None
            if op is None or text.startswith(("<(", ">("), i):
                end = _unit_end(text, i)
                unit = text[i:end]
                if quote_units and end > i + 1 and (c == "`" or text.startswith(
                        ("$(", "<(", ">("), i)):
                    unit = "'" + unit.replace("'", "'\"'\"'") + "'"
                out.append(unit)
                i = end
                continue
            lead = "".join(out[word:])
            if lead and _DESCRIPTOR.fullmatch(lead):
                out.insert(word, mark)
                out.append(op.group() + " ")
            else:
                out.append(" " + mark + op.group() + " ")
            i = op.end()
            word = len(out)
    except (_Unsplittable, ValueError, IndexError):
        return None
    return "".join(out)


def drop_here_strings(text: str) -> str | None:
    """``text`` with every here-string (``<<<``, its descriptor and the word
    after it) blanked out, or None when it does not scan. The word is data
    on the command's standard input; only a shell reading it runs it."""
    out: list[str] = []
    word = 0
    i, n = 0, len(text)
    try:
        while i < n:
            c = text[i]
            if c in " \t\n":
                out.append(c)
                i += 1
                word = len(out)
                continue
            if not text.startswith("<<<", i):
                end = _unit_end(text, i)
                out.append(text[i:end])
                i = end
                continue
            if _DESCRIPTOR.fullmatch("".join(out[word:])):
                out[word:] = [" " * len("".join(out[word:]))]
            j = i + 3
            while j < n and text[j] in " \t":
                j += 1
            while j < n and text[j] not in " \t\n;&|<>()":
                j = _unit_end(text, j)
            out.append(" " * (j - i))
            i = j
            word = len(out)
    except (_Unsplittable, ValueError, IndexError):
        return None
    return "".join(out)


def _first_program(text: str) -> str:
    """The program a simple command (its source text) runs, past
    assignments, leading keywords and redirections with their targets
    (``<<EOF bash``, ``0<<EOF sh``, ``2>/dev/null sh``, ``bash<f``)."""
    spaced = space_redirections(text)
    words = (text if spaced is None else spaced).split()
    k = 0
    while k < len(words):
        w = words[k]
        if REDIRECTION_WORD.fullmatch(w):
            k += 2
            continue
        if _ASSIGN.match(w) or w in _LEAD:
            k += 1
            continue
        return w.rsplit("/", 1)[-1]
    return ""


class _Splitter:
    def __init__(self, top: str) -> None:
        self.top = top
        self.segments: list[str] = []
        #: Per segment, the offsets in ``top`` of each of its characters:
        #: ``(start, end)`` of the text it stands for (a ``_`` stands for the
        #: whole substitution, a rewritten function head for its words).
        self.offsets: list[list[tuple[int, int]]] = []
        self.functions: set[str] = set()

    def run(self, cmd: str, depth: int, base: int = 0) -> None:
        """Split ``cmd``, which is ``self.top[base:base + len(cmd)]``."""
        if depth > MAX_DEPTH:
            raise _Unsplittable("depth")
        cur: list[str] = []
        at: list[tuple[int, int]] = []  # where each fragment of cur stands in cmd
        # (delimiter, strip tabs, fed to a shell): the last is settled when
        # the command the here-document belongs to ends (`<<EOF bash`).
        heredocs: list[tuple[str, bool, list[bool]]] = []
        unsettled: list[list[bool]] = []
        word_start = True
        i, n = 0, len(cmd)

        def add(text: str, start: int, end: int) -> None:
            cur.append(text)
            at.append((start, end))

        def flush() -> None:
            if unsettled:
                # Read from the source: the splitter's copy holds a blank
                # where the operator stood (`0<<EOF bash`).
                source = cmd[at[0][0]:at[-1][1]] if at else ""
                feeds = _first_program(source.replace("\\\n", "")) in _SHELLS
                for flag in unsettled:
                    flag.append(feeds)
                unsettled.clear()
            # Escaped blanks are stored as a whole fragment (backslash + blank).
            while cur and cur[-1] in (" ", "\t"):
                cur.pop()
                at.pop()
            chars: list[tuple[int, int]] = []
            for text, (start, end) in zip(cur, at):
                literal = cmd[start:end] == text
                chars.extend((base + start + k, base + start + k + 1) if literal
                             else (base + start, base + end) for k in range(len(text)))
            whole = "".join(cur)
            text = whole.lstrip(" \t")
            cur.clear()
            at.clear()
            if text:
                self.segments.append(text)
                self.offsets.append(chars[len(whole) - len(text):])

        def sub(inner: str, start: int) -> None:
            self.run(inner, depth + 1, base + start)

        while i < n:
            c = cmd[i]
            if c == "\\":
                if cmd.startswith("\\\n", i):
                    i += 2
                    continue
                add(cmd[i:i + 2], i, i + 2)
                i += 2
                word_start = False
                continue
            if c == "'":
                j = cmd.find("'", i + 1)
                if j < 0:
                    raise _Unsplittable("quote")
                add(cmd[i:j + 1], i, j + 1)
                i = j + 1
                word_start = False
                continue
            if c == '"':
                end = _end_dquote(cmd, i)
                body = cmd[i + 1:end]
                # Substitutions inside double quotes still execute: split
                # them out and leave a placeholder in the word.
                kept = ['"']
                k = 0
                while k < len(body):
                    if body[k] == "\\":
                        kept.append(body[k:k + 2])
                        k += 2
                        continue
                    if body.startswith("$((", k):
                        close = _match_close(body, k + 1)
                        kept.append(body[k:close + 1])
                        k = close + 1
                        continue
                    if body.startswith("$(", k):
                        close = _match_close(body, k + 1)
                        sub(body[k + 2:close], i + 1 + k + 2)
                        kept.append("_")
                        k = close + 1
                        continue
                    if body.startswith("${", k):
                        close = _match_brace(body, k + 1, in_dquote=True)
                        kept.append(body[k:close + 1])
                        k = close + 1
                        continue
                    if body[k] == "`":
                        close = body.find("`", k + 1)
                        sub(body[k + 1:close], i + 1 + k + 1)
                        kept.append("_")
                        k = close + 1
                        continue
                    kept.append(body[k])
                    k += 1
                kept.append('"')
                add("".join(kept), i, end + 1)
                i = end + 1
                word_start = False
                continue
            if c == "#" and word_start:
                j = cmd.find("\n", i)
                i = n if j < 0 else j
                continue
            if c == "\n":
                flush()
                i += 1
                word_start = True
                for delim, strip_tabs, fed in heredocs:
                    body: list[str] = []
                    body_at = i
                    while True:
                        if i >= n:
                            raise _Unsplittable("heredoc")
                        j = cmd.find("\n", i)
                        line = cmd[i:n if j < 0 else j]
                        i = n if j < 0 else j + 1
                        if (line.lstrip("\t") if strip_tabs else line) == delim:
                            break
                        body.append(line)
                    if any(fed):
                        sub("\n".join(body), body_at)
                heredocs = []
                continue
            if cmd.startswith(("&&", "||", "|&", ";;"), i):
                if cmd.startswith(";;", i):
                    raise _Unsplittable("case")
                flush()
                i += 2
                word_start = True
                continue
            if c in ";|":
                flush()
                i += 1
                word_start = True
                continue
            if cmd.startswith("$((", i):
                close = _match_close(cmd, i + 1)
                add(cmd[i:close + 1], i, close + 1)
                i = close + 1
                word_start = False
                continue
            if cmd.startswith(("$(", "<(", ">("), i):
                close = _match_close(cmd, i + 1)
                sub(cmd[i + 2:close], i + 2)
                add("_", i, close + 1)
                i = close + 1
                word_start = False
                continue
            if c == "`":
                close = cmd.find("`", i + 1)
                if close < 0:
                    raise _Unsplittable("backtick")
                sub(cmd[i + 1:close], i + 1)
                add("_", i, close + 1)
                i = close + 1
                word_start = False
                continue
            if cmd.startswith("${", i):
                close = _match_brace(cmd, i + 1)
                add(cmd[i:close + 1], i, close + 1)
                i = close + 1
                word_start = False
                continue
            if cmd.startswith("()", i) or re.match(r"\(\s*\)", cmd[i:]):
                # `name()`: a function definition; its body is split below,
                # and later calls of the name run nothing else.
                words = "".join(cur).split()
                if words and _NAME.match(words[-1]):
                    self.functions.add(words[-1])
                    words = words[:-1]
                if words and words[0] == "function":
                    words = words[1:]
                head = (at[0][0], at[-1][1]) if at else (i, i)
                cur[:] = [" ".join(words)] if words else []
                at[:] = [head] if words else []
                flush()
                i = cmd.index(")", i) + 1
                word_start = True
                continue
            if c == "(":
                text = "".join(cur)
                if text.endswith("="):  # array literal: arr=(a b c)
                    close = _match_close(cmd, i)
                    add(cmd[i:close + 1], i, close + 1)
                    i = close + 1
                    word_start = False
                    continue
                flush()
                i += 1
                word_start = True
                continue
            if c == ")":
                flush()
                i += 1
                word_start = True
                continue
            if c in "{}" and word_start and (i + 1 >= n or cmd[i + 1] in " \t\n;&|)"):
                flush()
                i += 1
                word_start = True
                continue
            if cmd.startswith("<<", i) and not cmd.startswith("<<<", i):
                j = i + 2
                strip_tabs = cmd.startswith("-", j)
                if strip_tabs:
                    j += 1
                while j < n and cmd[j] in " \t":
                    j += 1
                m = re.match(r"""(['"]?)([^\s'";&|<>()]+)\1""", cmd[j:])
                if not m:
                    raise _Unsplittable("heredoc")
                shell_reads: list[bool] = []
                heredocs.append((m.group(2), strip_tabs, shell_reads))
                unsettled.append(shell_reads)
                add(" ", i, j + m.end())  # the body is stdin: data, unless a shell reads it
                i = j + m.end()
                word_start = False
                continue
            if c in "<>&":
                redirect = REDIRECTION.match(cmd, i)
                if redirect:
                    if redirect.group() == "<<<":
                        # A here-string can itself be a shell program.
                        raise _Unsplittable("here-string")
                    add(redirect.group(), i, redirect.end())
                    i = redirect.end()
                    word_start = True
                    continue
                flush()  # a bare ampersand backgrounds the preceding command
                i += 1
                word_start = True
                continue
            add(c, i, i + 1)
            word_start = c in " \t"
            i += 1
        if heredocs:
            raise _Unsplittable("heredoc")
        flush()


def _tidy_start(segment: str) -> int | None:
    """Where the command of ``segment`` starts, past leading keywords; None
    for a segment that runs nothing."""
    words = list(re.finditer(r"\S+", segment))
    while words and words[0].group() in _LEAD:
        words = words[1:]
    if not words or (len(words) == 1 and words[0].group() in _CLOSE):
        return None
    first = words[0].group()
    if first in ("for", "select", "function"):
        return None  # a loop header's words are data; its substitutions were split out
    if first in ("case", "coproc"):
        raise _Unsplittable(first)
    return words[0].start()


def _tidy(segment: str) -> str | None:
    """Drop leading keywords; None for a segment that runs nothing."""
    start = _tidy_start(segment)
    return None if start is None else segment[start:]


def split_spans(command: str) -> list[tuple[str, int, int]] | None:
    """The simple commands ``command`` runs, in order, each with the offsets
    in ``command`` where it starts and ends (past its leading keywords), or
    None when it cannot be split with confidence. A command inside a
    substitution comes before the command it stands in, and its span lies
    inside that command's span; spans of commands that do not hold one
    another do not overlap, and come in the order of the list. Calls of
    functions the command itself defines are dropped (their bodies are
    among the segments)."""
    sp = _Splitter(command)
    try:
        sp.run(command, 0)
        out = []
        for seg, chars in zip(sp.segments, sp.offsets):
            start = _tidy_start(seg)
            if start is None:
                continue
            seg = seg[start:]
            if seg.split()[0] in sp.functions:
                continue
            out.append((seg, chars[start][0], chars[-1][1]))
        return out
    except (_Unsplittable, ValueError, IndexError):
        return None


def split_segments(command: str) -> list[str] | None:
    """The simple commands ``command`` runs, in order, or None when it cannot
    be split with confidence (:func:`split_spans` without the offsets)."""
    spans = split_spans(command)
    return None if spans is None else [seg for seg, _start, _end in spans]
