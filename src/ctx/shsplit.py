"""Split a shell command into the simple commands it would run.

One conservative splitter for every rule of the form "a command is only as
permitted as its least permitted part": the guard's classifier and the
Claude Code permission check both ask it. It is quote-aware and splits on
every joiner the shell has: newline, ``;``, ``&&``, ``||``, ``|``, ``|&``,
``&``, a subshell or brace group, and it descends into command substitutions
(``$(...)``, backticks, ``<(...)``, ``>(...)``, also inside double quotes)
and into here-document bodies: a body fed to a shell (``bash <<EOF``,
``env bash <<EOF``, ``. /dev/stdin <<EOF``) is split as the script it is,
and the substitutions in a body under an unquoted delimiter (``cat <<EOF``
with ``$(cat f)`` in it) are split out, since the shell runs them before
the program reads the body; under a quoted delimiter (``<<'EOF'``,
``<<\\EOF``, ``<<E"O"F``) the body is data. Anything it cannot split with
confidence (an unterminated quote or substitution, a ``case`` statement,
nesting past a depth limit, a here-string) gives None, which callers treat
as needing an ask.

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


def here_strings_as_documents(text: str) -> str | None:
    """``text`` with each here-string at its top level (``<<<``, its
    descriptor and the word after it) taken out, or None when it does not
    scan. The word is data on the command's standard input, so it is
    blanked, unless the command reads its standard input as a shell script
    (:func:`_stdin_script`: ``bash <<< 'cat f'``) and the word is literal:
    then the here-string becomes a here-document under a quoted delimiter
    whose body is the word, so that the splitter splits it as the script.
    A word that holds an expansion stays blanked, and so does every
    here-string on a line that also holds a here-document, or that feeds a
    descriptor other than 0."""
    out: list[str] = []
    word = 0
    found: list[tuple[int, int, int, int]] = []  # (piece in out, operator, word start, end)
    stops: list[int] = []  # where each simple command at the top level ends
    newlines: list[tuple[int, int]] = []  # (offset, piece in out) of each top-level newline
    has_document = False
    i, n = 0, len(text)
    try:
        while i < n:
            c = text[i]
            if c in " \t\n":
                if c == "\n":
                    stops.append(i)
                    newlines.append((i, len(out)))
                out.append(c)
                i += 1
                word = len(out)
                continue
            if not text.startswith("<<<", i):
                if text.startswith("<<", i):
                    has_document = True
                after_op = i > 0 and text[i - 1] in "<>"  # `>&`, `<&`, `>|`
                if c in ";|()&" and not after_op and not text.startswith("&>", i):
                    stops.append(i)
                end = _unit_end(text, i)
                out.append(text[i:end])
                i = end
                continue
            lead = "".join(out[word:])
            descriptor = lead if _DESCRIPTOR.fullmatch(lead) else ""
            if descriptor:
                out[word:] = [" " * len(lead)]
            j = i + 3
            while j < n and text[j] in " \t":
                j += 1
            k = j
            while k < n and text[k] not in " \t\n;&|<>()":
                k = _unit_end(text, k)
            if descriptor in ("", "0"):
                found.append((len(out), i, j, k))
            out.append(" " * (k - i))
            i = k
            word = len(out)
    except (_Unsplittable, ValueError, IndexError):
        return None
    blanked = "".join(out)
    if has_document or not found:
        return blanked
    # Each body goes after the newline that ends its line (bodies of one
    # line in the order of their operators), or at the end of the text.
    bodies: dict[int, list[str]] = {}
    for piece, op, start, end in found:
        value = _literal_word(text[start:end])
        cmd_start = max((s + 1 for s in stops if s < op), default=0)
        cmd_end = min((s for s in stops if s > op), default=n)
        if value is None or not _stdin_script(blanked[cmd_start:cmd_end]):
            continue
        delim = "CTX_HERE_STRING"
        while delim in value.split("\n"):
            delim += "_"
        out[piece] = f"<<'{delim}'"
        after = min((p for at, p in newlines if at > op), default=len(out))
        bodies.setdefault(after, []).append(f"{value}\n{delim}\n")
    if not bodies:
        return blanked
    pieces: list[str] = []
    for index, piece_text in enumerate(out):
        pieces.append(piece_text)
        pieces.extend(bodies.get(index, ()))
    if len(out) in bodies:
        pieces.append("\n")
        pieces.extend(bodies[len(out)])
    return "".join(pieces)


def _literal_word(word: str) -> str | None:
    """The value of ``word`` when the shell gives it as written (quotes
    taken out), or None when it holds an expansion (a ``$`` or a backtick
    outside single quotes, a leading ``~``)."""
    if word.startswith("~"):
        return None
    i, n = 0, len(word)
    while i < n:
        c = word[i]
        if c == "\\":
            i += 2
        elif c == "'":
            j = word.find("'", i + 1)
            if j < 0:
                return None
            i = j + 1
        elif c in "$`":
            return None
        else:
            i += 1  # inside double quotes too, only `$` and the backtick expand
    return _unquoted(word)


def _source_words(text: str) -> list[str] | None:
    """The words of one simple command as written: each quoted string,
    escape and substitution kept whole in the word it stands in (``X=$(echo
    a b)`` is one word), and each redirection operator, with its
    descriptor, a word of its own (``2>/dev/null`` gives ``2>`` and
    ``/dev/null``). None when the text does not scan."""
    words: list[str] = []
    cur: list[str] = []
    i, n = 0, len(text)
    try:
        while i < n:
            c = text[i]
            if c in " \t\n":
                if cur:
                    words.append("".join(cur))
                    cur.clear()
                i += 1
                continue
            op = REDIRECTION.match(text, i) if c in "<>&" else None
            if op is None or text.startswith(("<(", ">("), i):
                end = _unit_end(text, i)
                cur.append(text[i:end])
                i = end
                continue
            lead = "".join(cur)
            cur.clear()
            if lead and not _DESCRIPTOR.fullmatch(lead):
                words.append(lead)
                lead = ""
            words.append(lead + op.group())
            i = op.end()
    except (_Unsplittable, ValueError, IndexError):
        return None
    if cur:
        words.append("".join(cur))
    return words


def _unquoted(word: str) -> str:
    """``word`` with its quotes and backslashes taken out, as the shell
    takes them out (``"bash"``, ``b\\ash``, ``E"O"F``)."""
    out: list[str] = []
    i, n = 0, len(word)
    while i < n:
        c = word[i]
        if c == "\\":
            out.append(word[i + 1:i + 2])
            i += 2
        elif c == "'":
            j = word.find("'", i + 1)
            j = n if j < 0 else j
            out.append(word[i + 1:j])
            i = j + 1
        elif c == '"':
            j = i + 1
            while j < n and word[j] != '"':
                if word[j] == "\\" and j + 1 < n and word[j + 1] in '$`"\\\n':
                    j += 1
                out.append(word[j])
                j += 1
            i = j + 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


#: Programs that run the program a later word names, as the hook unwraps
#: them, each with its short options that take a value (``nice -n 5``).
_WRAPPERS = {
    "env": "uCSP", "command": "", "builtin": "", "exec": "a", "nice": "n", "nohup": "",
    "time": "fo", "stdbuf": "ioe", "timeout": "ks", "setsid": "", "sudo": "aCcDgpRrTtUu",
    "doas": "aCu", "run0": "uDg", "pkexec": "", "ionice": "cnp", "chrt": "", "taskset": "",
    "xvfb-run": "nsefpa", "unbuffer": "",
}
#: Wrappers whose first word after their options is a value (a duration, a
#: priority, a mask), not the program.
_WRAPPER_VALUE_FIRST = frozenset({"timeout", "chrt", "taskset"})
#: Long options of those wrappers that take the next word as their value.
_WRAPPER_LONG_VALUES = frozenset({
    "user", "group", "chdir", "unset", "split-string", "adjustment", "signal", "kill-after",
    "input", "output", "error", "class", "classdata", "pid", "pgid", "uid", "close-from",
    "host", "prompt", "role", "type", "other-user", "command-timeout", "machine", "unit",
    "property", "description", "slice", "nice", "setenv", "shell-prompt-prefix", "format",
})
#: Paths through which a program opens its own standard input.
_STDIN_FILES = frozenset({"/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"})
#: Variables that name a shell, as a program word (also in double quotes).
_SHELL_VARS = frozenset({"$SHELL", "${SHELL}", "$BASH", "${BASH}"})


def _past_wrapper(words: list[str], k: int, prog: str) -> set[int]:
    """Every place where the program a wrapper runs may stand in ``words``,
    past the wrapper's options (and the value of each that takes one),
    env's assignments and the value some take first (``timeout 5``); ``k``
    is the word after the wrapper. A long option not written with ``=``
    that is not one of :data:`_WRAPPER_LONG_VALUES` may be another option
    or an abbreviation of one that takes a value (``nice --adj 5``): both
    readings are kept."""
    values = _WRAPPERS[prog]
    todo, seen, ends = [k], set(), set()
    while todo:
        k = todo.pop()
        if k in seen:
            continue
        seen.add(k)
        a = _unquoted(words[k]) if k < len(words) else ""
        if a == "--":
            ends.add(k + 1)
        elif prog == "env" and _ASSIGN.match(a):
            todo.append(k + 1)
        elif not a.startswith("-") or a == "-":
            ends.add(k)
        elif a.startswith("--"):
            if "=" in a:
                todo.append(k + 1)
            elif a[2:] in _WRAPPER_LONG_VALUES:
                todo.append(k + 2)
            else:
                todo.extend((k + 1, k + 2))
        else:
            step = 1
            for j in range(1, len(a)):
                if a[j] in values:
                    step = 2 if j + 1 == len(a) else 1  # the value is the next word
                    break
            todo.append(k + step)
    if prog in _WRAPPER_VALUE_FIRST:
        return {e + 1 for e in ends if e < len(words)}
    return ends


def _env_split_string(words: list[str], k: int) -> list[str] | None:
    """The words env runs when its options, from ``words[k]`` on, hold
    ``-S STRING`` (``--split-string``, ``-SSTRING``, ``-iS STRING``): the
    string's words, then the words after it. None without that option."""
    while k < len(words):
        a = _unquoted(words[k])
        if a == "--" or not a.startswith("-") or a == "-":
            return None
        k += 1
        value: str | None = None
        if a.startswith("--"):
            name, eq, rest = a[2:].partition("=")
            if name == "split-string":
                value = rest if eq else (_unquoted(words[k]) if k < len(words) else "")
                k += 0 if eq else 1
            elif not eq and name in _WRAPPER_LONG_VALUES:
                k += 1
        else:
            for j in range(1, len(a)):
                if a[j] in "uCP":
                    k += 1 if j + 1 == len(a) else 0
                    break
                if a[j] == "S":
                    if j + 1 < len(a):
                        value = a[j + 1:]
                    else:
                        value = _unquoted(words[k]) if k < len(words) else ""
                        k += 1
                    break
        if value is not None:
            return value.split() + words[k:]
    return None


def _stdin_script(text: str) -> bool:
    """Whether the simple command ``text`` (its source) runs its standard
    input as a shell script: its program, past assignments (whatever their
    values hold), leading keywords, redirections with their targets
    (``<<EOF bash``, ``2>/dev/null sh``, ``bash<f``) and the wrappers the
    hook unwraps with their options (``env``, ``command``, ``exec``,
    ``nice``, ``time -p``, ``sudo -u root``; the string of ``env -S``), is
    a shell, under any quotes (``"bash"``) or as ``$SHELL``, or is
    ``source`` or ``.`` of /dev/stdin, /dev/fd/0 or /proc/self/fd/0."""
    raw = _source_words(text)
    if raw is None:
        raw = text.split()
    words: list[str] = []
    k = 0
    while k < len(raw):
        if REDIRECTION_WORD.fullmatch(raw[k]):
            k += 2  # the operator and its target
            continue
        words.append(raw[k])
        k += 1
    return _runs_stdin(words, 0, {})


def _runs_stdin(words: list[str], k: int, memo: dict[int, bool]) -> bool:
    """:func:`_stdin_script` for the command that starts at ``words[k]``
    (``memo`` holds the answers for this ``words`` so far)."""
    if k in memo:
        return memo[k]
    memo[k] = False
    start = k
    answer = False
    while k < len(words):
        w = words[k]
        if _ASSIGN.match(w) or (w in _LEAD and w != "time"):
            k += 1
            continue
        prog = _unquoted(w).rsplit("/", 1)[-1]
        split = _env_split_string(words, k + 1) if prog == "env" else None
        if split is not None:
            answer = _runs_stdin(split, 0, {})
        elif prog in _WRAPPERS:
            answer = any(_runs_stdin(words, e, memo) for e in sorted(_past_wrapper(words, k + 1,
                                                                                   prog)))
        else:
            bare = w[1:-1] if len(w) > 1 and w[0] == w[-1] == '"' else w
            if prog in _SHELLS or bare in _SHELL_VARS:
                answer = True
            elif prog in ("source", "."):
                rest = [x for x in words[k + 1:] if x != "--"]
                answer = bool(rest) and _unquoted(rest[0]) in _STDIN_FILES
        break
    memo[start] = answer
    return answer


class _Splitter:
    def __init__(self, top: str) -> None:
        self.top = top
        self.segments: list[str] = []
        #: Per segment, the offsets in ``top`` of each of its characters:
        #: ``(start, end)`` of the text it stands for (a ``_`` stands for the
        #: whole substitution, a rewritten function head for its words).
        self.offsets: list[list[tuple[int, int]]] = []
        self.functions: set[str] = set()
        #: Per segment, whether it comes from a substitution in the body of
        #: a here-document that no shell reads (:func:`split_spans`).
        self.in_body: list[bool] = []
        self._body_depth = 0

    def run(self, cmd: str, depth: int, base: int = 0) -> None:
        """Split ``cmd``, which is ``self.top[base:base + len(cmd)]``."""
        if depth > MAX_DEPTH:
            raise _Unsplittable("depth")
        cur: list[str] = []
        at: list[tuple[int, int]] = []  # where each fragment of cur stands in cmd
        # (delimiter, strip tabs, quoted, fed to a shell): the last is
        # settled when the command the here-document belongs to ends
        # (`<<EOF bash`).
        heredocs: list[tuple[str, bool, bool, list[bool]]] = []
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
                feeds = _stdin_script(source.replace("\\\n", ""))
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
                self.in_body.append(self._body_depth > 0)

        def sub(inner: str, start: int) -> None:
            self.run(inner, depth + 1, base + start)

        def expansions(body: str, start: int) -> None:
            # A here-document under an unquoted delimiter: the shell runs
            # each substitution in it before the program reads it (quotes
            # are plain text there; a backslash keeps `$` and the backtick).
            k, m = 0, len(body)
            self._body_depth += 1
            while k < m:
                ch = body[k]
                if ch == "\\":
                    k += 2
                elif body.startswith("$((", k):
                    k = _match_close(body, k + 1) + 1
                elif body.startswith("$(", k):
                    close = _match_close(body, k + 1)
                    sub(body[k + 2:close], start + k + 2)
                    k = close + 1
                elif ch == "`":
                    close = body.find("`", k + 1)
                    if close < 0:
                        raise _Unsplittable("backtick")
                    sub(body[k + 1:close], start + k + 1)
                    k = close + 1
                elif body.startswith("${", k):
                    k = _match_brace(body, k + 1, in_dquote=True) + 1
                else:
                    k += 1
            self._body_depth -= 1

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
                for delim, strip_tabs, quoted, fed in heredocs:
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
                    elif not quoted:
                        expansions("\n".join(body), body_at)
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
                # The delimiter is the word after quote removal, in any
                # spelling (`EOF`, `'EOF'`, `\\EOF`, `E"O"F`, `'E O F'`);
                # any quoting in it keeps the body from being expanded.
                end = j
                while end < n and cmd[end] not in " \t\n;&|<>()":
                    end = _unit_end(cmd, end)
                word = cmd[j:end]
                if not word or re.search(r"\$[('\"]|`", word):
                    raise _Unsplittable("heredoc")
                shell_reads: list[bool] = []
                heredocs.append((_unquoted(word), strip_tabs,
                                 any(q in word for q in "'\"\\"), shell_reads))
                unsettled.append(shell_reads)
                add(" ", i, end)  # the body is stdin: data, unless a shell reads it
                i = end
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
    k = 0
    while k < len(words) and words[k].group() in _LEAD:
        k += 1
        if words[k - 1].group() == "time":
            # bash's `time -p --`: its options are not the command.
            for opt in ("-p", "--"):
                if k < len(words) and words[k].group() == opt:
                    k += 1
    words = words[k:]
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


def split_spans(command: str, in_body: list[bool] | None = None,
                ) -> list[tuple[str, int, int]] | None:
    """The simple commands ``command`` runs, in order, each with the offsets
    in ``command`` where it starts and ends (past its leading keywords), or
    None when it cannot be split with confidence. A command inside a
    substitution comes before the command it stands in, and its span lies
    inside that command's span; spans of commands that do not hold one
    another do not overlap, and come in the order of the list. Calls of
    functions the command itself defines are dropped (their bodies are
    among the segments).

    The exception is a substitution in the body of a here-document no shell
    reads (``cat <<EOF`` with ``$(cat f)`` in the body): it comes after the
    command whose input the body is, and its span lies in the body. When
    ``in_body`` is given, it receives one flag per span saying whether the
    span is such a substitution (or a command inside one)."""
    sp = _Splitter(command)
    try:
        sp.run(command, 0)
        out = []
        flags = []
        for seg, chars, body in zip(sp.segments, sp.offsets, sp.in_body):
            start = _tidy_start(seg)
            if start is None:
                continue
            seg = seg[start:]
            if seg.split()[0] in sp.functions:
                continue
            out.append((seg, chars[start][0], chars[-1][1]))
            flags.append(body)
        if in_body is not None:
            in_body[:] = flags
        return out
    except (_Unsplittable, ValueError, IndexError):
        return None


def split_segments(command: str) -> list[str] | None:
    """The simple commands ``command`` runs, in order, or None when it cannot
    be split with confidence (:func:`split_spans` without the offsets)."""
    spans = split_spans(command)
    return None if spans is None else [seg for seg, _start, _end in spans]
