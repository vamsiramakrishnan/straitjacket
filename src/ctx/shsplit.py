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

_SHELLS = frozenset({"sh", "bash", "rbash", "zsh", "dash", "ksh", "mksh", "ash", "busybox"})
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


def here_strings_as_documents(text: str,
                              scripts: list[tuple[int, int, str]] | None = None) -> str | None:
    """``text`` with each here-string at its top level (``<<<``, its
    descriptor and the word after it) taken out, or None when it does not
    scan. The word is data on the command's input, so it is blanked, with
    two exceptions. When the command reads that input as a shell script
    (:func:`_stdin_script`: ``bash <<< 'cat f'``, ``. /dev/fd/3 3<<< 'cat
    f'``) and the word is literal, the here-string becomes a here-document
    under a quoted delimiter whose body is the word, so that the splitter
    splits it as the script. When any other command takes a word that holds
    a command substitution (``cat <<< "$(cat f)"``), it becomes a
    here-document under an unquoted delimiter whose body is the word with
    what the shell does not expand in it blanked
    (:func:`_expanding_text`), so that the splitter splits the
    substitutions out as it does a body's. A shell's word that holds an
    expansion stays blanked, and so does every here-string on a line that
    also holds a here-document.

    When ``scripts`` is given, a shell's literal word is blanked too, and
    ``(start, end, word)`` is added to it, the offsets of the simple
    command that holds the here-string; the result keeps the offsets of
    ``text``, or is None when another here-string would add a body."""
    out: list[str] = []
    word = 0
    # (piece in out, descriptor, operator, word start, end)
    found: list[tuple[int, str, int, int, int]] = []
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
            found.append((len(out), descriptor if descriptor.isdigit() else "", i, j, k))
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
    for piece, descriptor, op, start, end in found:
        word_text = text[start:end]
        value = _literal_word(word_text)
        cmd_start = max((s + 1 for s in stops if s < op), default=0)
        cmd_end = min((s for s in stops if s > op), default=n)
        if _stdin_script(blanked[cmd_start:cmd_end], str(int(descriptor or "0"))):
            quote = "'"
            if value is None:
                continue
            if scripts is not None:
                scripts.append((cmd_start, cmd_end, value))
                continue
        else:
            quote = ""
            value = _expanding_text(word_text)
            if value is None:
                continue
            if scripts is not None:
                return None
        delim = "CTX_HERE_STRING"
        while delim in value.split("\n"):
            delim += "_"
        out[piece] = f"{descriptor}<<{quote}{delim}{quote}"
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


def _expanding_text(word: str) -> str | None:
    """``word`` as the body of a here-document under an unquoted delimiter
    would run it: its single-quoted and ``$'...'`` strings blanked, the
    rest as written (a body expands ``$(...)`` and backticks, also inside
    double quotes, and keeps an escaped ``$``). None when it holds no
    command substitution or backtick the shell runs."""
    out: list[str] = []
    runs = False
    i, n = 0, len(word)
    while i < n:
        if word[i] == "'" or word.startswith("$'", i):
            end = _unit_end(word, i + (word[i] == "$"))
            out.append(" " * (end - i))
            i = end
            continue
        end = _unit_end(word, i)
        unit = word[i:end]
        runs = runs or unit.startswith(("$(", "`")) or (
            unit.startswith('"') and ("$(" in unit or "`" in unit))
        out.append(unit)
        i = end
    return "".join(out) if runs else None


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
#: Paths through which a program opens one of its own descriptors, once
#: repeated slashes, ``.`` and ``..`` are taken out as text: /dev/stdin, and
#: descriptor N under /dev/fd or /proc's self, thread-self, a process number,
#: ``$$`` or ``$BASHPID`` (also braced), or one of its threads under
#: ``task/`` (``/proc/self/task/$$/fd/0``) (:func:`_stdin_path`).
_PROC_ID = r"(?:\d+|\$\$|\$\{\$\}|\$BASHPID|\$\{BASHPID\})"
_FD_PATH = re.compile(
    r"/dev/stdin|/dev/fd/(\d+)"
    rf"|/proc/(?:self|thread-self|{_PROC_ID})(?:/task/{_PROC_ID})?/fd/(\d+)")
#: ``$SHELL``, ``$BASH`` and ``$0`` as a program word, also braced and with
#: an operator (``${SHELL}``, ``${SHELL:-/bin/sh}``): each names a shell
#: (:func:`shell_variable`).
_SHELL_VAR = re.compile(r"\$(?:SHELL|BASH|0)|\$\{(?:SHELL|BASH|0)(?:[:#%/^,@=?+-][^}]*)?\}")


def shell_variable(word: str) -> bool:
    """Whether ``word``, as written or with double quotes around it taken
    off, is a variable that names a shell: ``$SHELL``, ``$BASH`` or ``$0``,
    also braced and with an operator (``"${SHELL:-bash}"``)."""
    bare = word[1:-1] if len(word) > 1 and word[0] == word[-1] == '"' else word
    return bool(_SHELL_VAR.fullmatch(bare))


def _stdin_path(path: str, fd: str) -> bool:
    """Whether ``path`` names the command's own descriptor ``fd`` (``"0"``
    for standard input), once repeated slashes, ``.`` and ``..`` are taken
    out as text: ``/dev/stdin``, ``//dev/stdin``, ``/dev/./stdin``,
    ``/dev/fd/../fd/0``, ``/proc/thread-self/fd/0`` and ``/proc/$$/fd/0``
    for 0, ``/dev/fd/3`` and ``/proc/self/fd/3`` for 3."""
    if not path.startswith("/"):
        return False
    parts: list[str] = []
    for part in path.split("/"):
        if part == "..":
            if parts:
                parts.pop()
        elif part not in ("", "."):
            parts.append(part)
    m = _FD_PATH.fullmatch("/" + "/".join(parts))
    if not m:
        return False
    number = m.group(1) or m.group(2)
    return (str(int(number)) if number else "0") == fd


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


def _stdin_script(text: str, fd: str = "0") -> bool:
    """Whether the simple command ``text`` (its source) runs what its
    descriptor ``fd`` holds as a shell script. Its program is found past
    assignments (whatever their values hold), leading keywords,
    redirections with their targets (``<<EOF bash``, ``2>/dev/null sh``,
    ``bash<f``) and the wrappers the hook unwraps with their options
    (``env``, ``command``, ``exec``, ``nice``, ``time -p``, ``sudo -u
    root``; the string of ``env -S``). For standard input (``fd`` 0) that
    is a shell, under any quotes (``"bash"``) or as a variable that names
    one (:func:`shell_variable`) that reads its script there
    (:func:`_shell_reads_stdin`: not one given ``-c`` with a script of
    programs that only read data, nor one given a script file); for any
    descriptor, also a shell or ``source`` or ``.`` given a path to it
    (:func:`_stdin_path`: ``. /dev/stdin``, ``bash /dev/fd/3`` with
    ``3<<EOF``)."""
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
    return _runs_stdin(words, 0, {}, fd)


def _runs_stdin(words: list[str], k: int, memo: dict[int, bool], fd: str) -> bool:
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
            answer = _runs_stdin(split, 0, {}, fd)
        elif prog in _WRAPPERS:
            answer = any(_runs_stdin(words, e, memo, fd)
                         for e in sorted(_past_wrapper(words, k + 1, prog)))
        elif prog in _SHELLS or shell_variable(w):
            answer = (any(_stdin_path(_unquoted(x), fd) for x in words[k + 1:])
                      or (fd == "0" and _shell_reads_stdin(words, k + 1)))
        elif prog in ("source", "."):
            rest = [x for x in words[k + 1:] if x != "--"]
            answer = bool(rest) and _stdin_path(_unquoted(rest[0]), fd)
        break
    memo[start] = answer
    return answer


#: Programs that take their standard input as data, or do not read it: a
#: ``-c`` script made only of these, named literally, cannot run a
#: here-document given to its shell as a script (:func:`_shell_reads_stdin`).
_DATA_PROGRAMS = frozenset({
    "cat", "tee", "head", "tail", "wc", "tr", "cut", "nl", "fold", "rev", "tac", "sort",
    "uniq", "grep", "egrep", "fgrep", "jq", "base64", "md5sum", "sha1sum", "sha256sum",
    "sha512sum", "cksum", "od", "xxd", "true", "false", ":", "echo", "printf", "mkdir",
    "touch",
})
#: A shell's long options that take no value, and those that take the next
#: word (bash's; the other shells have fewer).
_SHELL_LONG_FLAGS = frozenset({
    "--norc", "--noprofile", "--login", "--posix", "--restricted", "--noediting",
    "--verbose", "--debugger", "--dump-strings", "--dump-po-strings", "--pretty-print"})
_SHELL_LONG_VALUED = frozenset({"--rcfile", "--init-file"})


def _shell_reads_stdin(words: list[str], k: int) -> bool:
    """Whether a shell whose options start at ``words[k]`` reads its script
    from its standard input. It does with ``-s``, and with no operand after
    its options (``bash``, ``bash -l``, ``bash -o pipefail``). It does not
    with a ``-c`` script made only of :data:`_DATA_PROGRAMS` (``$SHELL -c
    'cat > out.txt' <<EOF``: the here-document is cat's input), nor with a
    script file operand (``bash s.sh <<EOF``: it is the script's input; a
    standard-input path is found by the caller). True for anything it
    cannot read: an option it does not know, a ``-c`` script that is not
    literal, that does not split, or that runs any other program (``-c
    'cat > x.sh; sh x.sh'``, ``-c 'eval "$(cat)"'``)."""
    script = False
    while k < len(words):
        a = _unquoted(words[k])
        if a in ("--", "-"):
            k += 1
            break
        if a.startswith("--"):
            if a in _SHELL_LONG_VALUED:
                k += 2
            elif a in _SHELL_LONG_FLAGS:
                k += 1
            else:
                return True
            continue
        if len(a) < 2 or a[0] not in "-+":
            break
        letters = a[1:]
        if not letters.isalpha():
            return True
        if a[0] == "-" and "s" in letters:
            return True
        script = script or (a[0] == "-" and "c" in letters)
        k += 1 + sum(letters.count(o) for o in "oO")  # `-o NAME`, `+O NAME`
    if k >= len(words):
        return not script
    if not script:
        return False
    body = _literal_word(words[k])
    return body is None or not _data_only_script(body)


def _data_only_script(script: str) -> bool:
    """Whether every simple command of the shell script ``script`` runs one
    of :data:`_DATA_PROGRAMS`, named literally past assignments and
    redirections (``cat > out.txt``, ``tee notes.md | wc -l``)."""
    spans = split_spans(script.strip(" \t\n"))
    if spans is None:
        return False
    for seg, _start, _end in spans:
        words = _source_words(seg)
        if words is None:
            return False
        k = 0
        while k < len(words) and (REDIRECTION_WORD.fullmatch(words[k]) or _ASSIGN.match(words[k])):
            k += 2 if REDIRECTION_WORD.fullmatch(words[k]) else 1
        if k >= len(words):
            continue
        program = _literal_word(words[k])
        if program not in _DATA_PROGRAMS or any("compress" in w for w in words):
            return False  # `sort --compress-program=sh` runs a program on its data
    return True


def _plain_shell(text: str) -> bool:
    """Whether the simple command ``text`` (its source) names a shell, or
    ``source`` or ``.``, as its program word as written, past assignments,
    leading keywords and redirections with their targets (``bash <<EOF``,
    ``X=1 sh <<EOF``, ``<<EOF /bin/bash``, ``. /dev/stdin <<EOF``), rather
    than behind a wrapper, a quote or a variable (``env bash``, ``"bash"``,
    ``$SHELL``)."""
    raw = _source_words(text)
    if raw is None:
        raw = text.split()
    k = 0
    while k < len(raw):
        w = raw[k]
        if REDIRECTION_WORD.fullmatch(w):
            k += 2
        elif _ASSIGN.match(w) or w in _LEAD:
            k += 1
        else:
            return w.rsplit("/", 1)[-1] in _SHELLS or w in ("source", ".")
    return False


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
        #: Per segment, whether it comes from the body of a here-document
        #: that a shell reads only behind a wrapper, a quote, a variable or
        #: ``source`` of its standard input (:func:`split_spans`).
        self.wrapped: list[bool] = []
        self._wrapped_depth = 0
        #: Per segment from such a body, the offsets in ``top`` of the text
        #: of the outermost substitution it comes from (None for others).
        self.groups: list[tuple[int, int] | None] = []
        self._group: tuple[int, int] | None = None
        #: Per segment, whether a here-document or here-string of its own is
        #: the script it runs (``bash <<EOF``, ``. /dev/stdin <<EOF``).
        self.fed: list[bool] = []
        #: Per segment from a here-document's body (its script, or a
        #: substitution in it), the index of the segment the body belongs
        #: to; None for the others.
        self.owners: list[int | None] = []
        self._owner: int | None = None
        #: Per segment, whether it comes from a command substitution in a
        #: word (``$(...)`` or backticks, not ``<(...)``): what it prints
        #: becomes the word.
        self.substs: list[bool] = []
        self._subst_depth = 0
        #: The offsets in ``top`` of the text of each here-document body
        #: that no shell reads as its script (``cat > f <<'EOF'``), from the
        #: line after the operator's to the start of the delimiter's line,
        #: less each expansion the shell makes in it.
        self.data_bodies: list[tuple[int, int]] = []

    def run(self, cmd: str, depth: int, base: int = 0) -> None:
        """Split ``cmd``, which is ``self.top[base:base + len(cmd)]``."""
        if depth > MAX_DEPTH:
            raise _Unsplittable("depth")
        cur: list[str] = []
        at: list[tuple[int, int]] = []  # where each fragment of cur stands in cmd
        # (delimiter, strip tabs, quoted, fed to a shell, owner): the last
        # two are settled when the command the here-document belongs to
        # ends (`<<EOF bash`): 0 for data, 1 for a shell named plainly, 2
        # for one named otherwise (_plain_shell); the index of its segment.
        heredocs: list[tuple[str, bool, bool, list[int], list[int]]] = []
        unsettled: list[tuple[str, list[int], list[int]]] = []  # (descriptor, flag, owner)
        word_start = True
        i, n = 0, len(cmd)

        def add(text: str, start: int, end: int) -> None:
            cur.append(text)
            at.append((start, end))

        def flush() -> None:
            fed = False
            owned = [owner for _fd, _flag, owner in unsettled]
            if unsettled:
                # Read from the source: the splitter's copy holds a blank
                # where the operator stood (`0<<EOF bash`).
                source = cmd[at[0][0]:at[-1][1]].replace("\\\n", "") if at else ""
                plain = _plain_shell(source)
                for fd, flag, _owner in unsettled:
                    flag.append(0 if not _stdin_script(source, fd) else 1 if plain else 2)
                    fed = fed or flag[-1] > 0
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
                for owner in owned:
                    owner.append(len(self.segments))
                self.segments.append(text)
                self.offsets.append(chars[len(whole) - len(text):])
                self.in_body.append(self._body_depth > 0)
                self.wrapped.append(self._wrapped_depth > 0)
                self.groups.append(self._group if self._body_depth > 0 else None)
                self.fed.append(fed)
                self.owners.append(self._owner)
                self.substs.append(self._subst_depth > 0)

        def sub(inner: str, start: int, word: bool = False) -> None:
            # `word`: a command substitution, whose output becomes a word.
            self._subst_depth += word
            self.run(inner, depth + 1, base + start)
            self._subst_depth -= word

        def body_sub(inner: str, start: int) -> None:
            # A substitution in a body: a subshell that starts where the
            # command the body belongs to runs.
            outer = self._group
            if outer is None:
                self._group = (base + start, base + start + len(inner))
            sub(inner, start)
            self._group = outer

        def expansions(body: str, start: int) -> list[tuple[int, int]]:
            # A here-document under an unquoted delimiter: the shell runs
            # each substitution in it before the program reads it (quotes
            # are plain text there; a backslash keeps `$` and the backtick).
            # Gives where each `$((...))`, `$(...)`, backtick string and
            # `${...}` stands, which the shell expands in the shell itself.
            k, m = 0, len(body)
            held: list[tuple[int, int]] = []
            self._body_depth += 1
            while k < m:
                ch = body[k]
                opens = k
                if ch == "\\":
                    k += 2
                    continue
                elif body.startswith("$((", k):
                    k = _match_close(body, k + 1) + 1
                elif body.startswith("$(", k):
                    close = _match_close(body, k + 1)
                    body_sub(body[k + 2:close], start + k + 2)
                    k = close + 1
                elif ch == "`":
                    close = body.find("`", k + 1)
                    if close < 0:
                        raise _Unsplittable("backtick")
                    body_sub(body[k + 1:close], start + k + 1)
                    k = close + 1
                elif body.startswith("${", k):
                    k = _match_brace(body, k + 1, in_dquote=True) + 1
                else:
                    k += 1
                    continue
                held.append((start + opens, start + k))
            self._body_depth -= 1
            return held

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
                        sub(body[k + 2:close], i + 1 + k + 2, True)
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
                        sub(body[k + 1:close], i + 1 + k + 1, True)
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
                for delim, strip_tabs, quoted, fed, owner in heredocs:
                    body: list[str] = []
                    body_at = i
                    while True:
                        if i >= n:
                            raise _Unsplittable("heredoc")
                        line_at = i
                        j = cmd.find("\n", i)
                        line = cmd[i:n if j < 0 else j]
                        i = n if j < 0 else j + 1
                        if (line.lstrip("\t") if strip_tabs else line) == delim:
                            break
                        body.append(line)
                    text = "\n".join(body)
                    outer_owner = self._owner
                    self._owner = owner[0] if owner else None
                    if any(fed):
                        wrapped = 2 in fed
                        self._wrapped_depth += wrapped
                        sub(text, body_at)
                        self._wrapped_depth -= wrapped
                    else:
                        # Data: the text around what the shell expands in
                        # it, which may assign in the shell (`: <<EOF` with
                        # `${CDPATH:=..}`) or run a cd in a substitution.
                        data_at = body_at
                        for a, b in [*([] if quoted else expansions(text, body_at)),
                                     (line_at, line_at)]:
                            if a > data_at:
                                self.data_bodies.append((base + data_at, base + a))
                            data_at = b
                    self._owner = outer_owner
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
                sub(cmd[i + 2:close], i + 2, cmd[i] == "$")
                add("_", i, close + 1)
                i = close + 1
                word_start = False
                continue
            if c == "`":
                close = cmd.find("`", i + 1)
                if close < 0:
                    raise _Unsplittable("backtick")
                sub(cmd[i + 1:close], i + 1, True)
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
                shell_reads: list[int] = []
                feeder: list[int] = []
                heredocs.append((_unquoted(word), strip_tabs,
                                 any(q in word for q in "'\"\\"), shell_reads, feeder))
                # The descriptor it feeds: the digits that start the word
                # before the operator (`3<<EOF`), else standard input.
                d = i
                while d > 0 and cmd[d - 1].isdigit():
                    d -= 1
                fd = cmd[d:i] if d < i and (d == 0 or cmd[d - 1] in " \t\n;&|()") else "0"
                unsettled.append((str(int(fd)), shell_reads, feeder))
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
                wrapped: list[bool] | None = None,
                groups: list[tuple[int, int] | None] | None = None,
                fed: list[bool] | None = None,
                owners: list[int | None] | None = None,
                substs: list[bool] | None = None,
                data_bodies: list[tuple[int, int]] | None = None,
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
    span is such a substitution (or a command inside one). When ``wrapped``
    is given, it receives one flag per span saying whether the span comes
    from the body of a here-document a shell reads that is not named
    plainly (``env bash <<EOF``, ``"bash" <<EOF``, ``$SHELL <<EOF``;
    :func:`_plain_shell`). When ``groups`` is given, it receives, per span
    in a body, the offsets in ``command`` of the text of the outermost
    substitution it comes from (``(start, end)`` of ``cd .. && cat f`` in
    ``$(cd .. && cat f)``), and None for the others. When ``fed`` is given,
    it receives one flag per span saying whether a here-document or
    here-string of its own is the script it runs (``bash <<EOF``, ``.
    /dev/stdin <<EOF``): the spans after it are that script. When
    ``owners`` is given, it receives, per span that comes from the body of a
    here-document (the script a shell reads, or a substitution in a body),
    the index of the span the here-document belongs to, and None for the
    others. When ``substs`` is given, it receives one flag per span saying
    whether it comes from a command substitution in a word (``$(...)`` or
    backticks, not ``<(...)``), whose output becomes that word. When
    ``data_bodies`` is given, it receives the offsets in ``command`` of the
    text of each here-document body that no shell reads as its script
    (``cat > f <<'EOF'``, ``bash -c 'cat > f' <<EOF``), from the line after
    the operator's to the start of the delimiter's line, in pieces around
    each ``$(...)``, backtick string, ``$((...))`` and ``${...}`` the shell
    expands in it under an unquoted delimiter."""
    sp = _Splitter(command)
    try:
        sp.run(command, 0)
        out: list[tuple[str, int, int]] = []
        flags = []
        wraps = []
        kept: list[tuple[int, int] | None] = []
        scripts: list[bool] = []
        whose: list[int | None] = []
        words: list[bool] = []
        index: dict[int, int] = {}  # segment -> span
        for k, (seg, chars, body, wrap, group, script) in enumerate(zip(
                sp.segments, sp.offsets, sp.in_body, sp.wrapped, sp.groups, sp.fed)):
            start = _tidy_start(seg)
            if start is None:
                continue
            seg = seg[start:]
            if seg.split()[0] in sp.functions:
                continue
            index[k] = len(out)
            out.append((seg, chars[start][0], chars[-1][1]))
            flags.append(body)
            wraps.append(wrap)
            kept.append(group)
            scripts.append(script)
            owner = sp.owners[k]
            whose.append(None if owner is None else index.get(owner))
            words.append(sp.substs[k])
        if owners is not None:
            owners[:] = whose
        if substs is not None:
            substs[:] = words
        if data_bodies is not None:
            data_bodies[:] = sp.data_bodies
        if groups is not None:
            groups[:] = kept
        if fed is not None:
            fed[:] = scripts
        if in_body is not None:
            in_body[:] = flags
        if wrapped is not None:
            wrapped[:] = wraps
        return out
    except (_Unsplittable, ValueError, IndexError):
        return None


def split_segments(command: str) -> list[str] | None:
    """The simple commands ``command`` runs, in order, or None when it cannot
    be split with confidence (:func:`split_spans` without the offsets)."""
    spans = split_spans(command)
    return None if spans is None else [seg for seg, _start, _end in spans]


#: The characters a ``_`` stands in for in :func:`blank_quoted`, where an
#: escape outside quotes keeps its own character (a letter or digit, which
#: still spells a word: ``c\d`` is ``cd``).
_KEEP_ESCAPED = re.compile(r"[A-Za-z0-9_]")


def blank_quoted(text: str) -> str | None:
    """``text`` with its literal quoted text blanked, one ``_`` for each
    character, so that every offset stays: what is between single quotes,
    an ANSI-C or locale string (``$'...'``, ``$"..."``, its ``$`` too), and
    what is between double quotes except each ``$(...)``, backtick string
    (both blanked the same way inside), ``${...}`` and ``$[`` in it; an
    escaped character outside quotes that is not a letter, digit or ``_``
    (``\\(``, ``\\;``) with its backslash; and a ``{}`` word (``find
    -exec cat {} +``, ``xargs -I {}``), which the shell reads as plain
    text. The quote characters stay, as do line continuations and a
    comment (a ``#`` that starts a word, to the end of its line). Quoted
    text runs nothing and cannot move the shell: what the blanked text
    still holds is what the directory rule reads as syntax. None when
    ``text`` holds a here-document or here-string (its body is not quoted
    the way the rest is), an escaped backtick inside a backtick string, or
    does not scan (an unterminated quote or substitution)."""
    out = list(text)
    try:
        _blank_into(text, 0, len(text), out)
    except (_Unsplittable, ValueError, IndexError):
        return None
    return "".join(out)


def _blank_run(out: list[str], a: int, b: int) -> None:
    for k in range(a, b):
        out[k] = "_"


def _blank_into(s: str, i: int, end: int, out: list[str]) -> None:
    """Blank the quoted text of ``s[i:end]`` into ``out`` (:func:`blank_quoted`)."""
    word_start = True
    while i < end:
        c = s[i]
        if s.startswith("<<", i):
            raise _Unsplittable("here-document")
        if c == "\\":
            if i + 1 >= end:
                raise _Unsplittable("escape")
            if s[i + 1] != "\n" and not _KEEP_ESCAPED.match(s[i + 1]):
                _blank_run(out, i, i + 2)
            i += 2
            word_start = False
            continue
        if c == "#" and word_start:
            j = s.find("\n", i, end)
            i = end if j < 0 else j
            continue
        if c == "'":
            j = s.index("'", i + 1)
            if j >= end:
                raise _Unsplittable("quote")
            _blank_run(out, i + 1, j)
            i = j + 1
            word_start = False
            continue
        if s.startswith("$'", i):
            j = i + 2
            while s[j] != "'":
                j += 2 if s[j] == "\\" else 1
            if j >= end:
                raise _Unsplittable("quote")
            out[i] = "_"
            _blank_run(out, i + 2, j)
            i = j + 1
            word_start = False
            continue
        if c == '"' or s.startswith('$"', i):
            if c == "$":
                out[i] = "_"
                i += 1
            i = _blank_dquote(s, i, end, out)
            word_start = False
            continue
        if s.startswith("$((", i):
            i = _match_close(s, i + 1) + 1
            word_start = False
            continue
        if s.startswith(("$(", "<(", ">("), i):
            close = _match_close(s, i + 1)
            _blank_into(s, i + 2, close, out)
            i = close + 1
            word_start = False
            continue
        if s.startswith("${", i):
            i = _match_brace(s, i + 1) + 1
            word_start = False
            continue
        if c == "`":
            i = _blank_backticks(s, i, end, out)
            word_start = False
            continue
        if (c == "{" and word_start and s.startswith("{}", i)
                and (i + 2 >= end or s[i + 2] in " \t\n;&|)")):
            _blank_run(out, i, i + 2)
            i += 2
            word_start = False
            continue
        word_start = c in " \t\n;&|()<>"
        i += 1


def _blank_backticks(s: str, i: int, end: int, out: list[str]) -> int:
    """Blank inside the backtick string at ``s[i]``; one past its end."""
    close = s.index("`", i + 1)
    if close >= end or "\\`" in s[i + 1:close]:
        raise _Unsplittable("backtick")
    _blank_into(s, i + 1, close, out)
    return close + 1


def _blank_dquote(s: str, i: int, end: int, out: list[str]) -> int:
    """Blank the double-quoted string at ``s[i]``; one past its end."""
    j = i + 1
    while j < end:
        c = s[j]
        if c == '"':
            return j + 1
        if c == "\\":
            _blank_run(out, j, j + 2)
            j += 2
            continue
        if s.startswith("$((", j):
            j = _match_close(s, j + 1) + 1
            continue
        if s.startswith("$(", j):
            close = _match_close(s, j + 1)
            _blank_into(s, j + 2, close, out)
            j = close + 1
            continue
        if s.startswith("${", j):
            j = _match_brace(s, j + 1, in_dquote=True) + 1
            continue
        if s.startswith("$[", j):
            j += 2
            continue
        if c == "`":
            j = _blank_backticks(s, j, end, out)
            continue
        out[j] = "_"
        j += 1
    raise _Unsplittable("dquote")



class ShellNode:
    """One command of a list as :func:`shell_tree` reads it. ``kind`` is
    ``cmd`` (a simple command), ``subshell`` (``( ... )``), ``group``
    (``{ ...; }``), ``compound`` (``if``, ``while``, ``until`` or ``for``
    up to its ``fi`` or ``done``) or ``subst`` (the inside of ``$(...)``,
    a backtick string, ``<(...)`` or ``>(...)``). ``start`` and ``end`` are
    its offsets in the text (the inside, for a ``subst``); ``joiner`` is
    the operator before it in its list (None for the first): ``;``,
    newline, ``&&``, ``||``, ``|`` or ``|&``; ``bang`` says ``!`` or
    ``time`` stands in front of it. ``lists`` are the lists it runs (one
    for a subshell, a group or a substitution; the condition and bodies of
    a compound command); ``substs`` the substitutions of a simple command
    or of a ``for`` header, and ``tsubsts`` those of the redirections after
    a subshell, group or compound command; ``header`` the offsets of a
    ``for`` header; and ``trailer`` those of the redirections after a
    subshell or group, or of a compound command's ``fi`` or ``done`` with
    the redirections after it (one part, as :func:`split_spans` gives
    it), when there are any."""

    __slots__ = ("bang", "end", "header", "joiner", "kind", "lists", "start", "substs",
                 "trailer", "tsubsts")

    def __init__(self, kind: str, start: int, joiner: str | None = None,
                 bang: bool = False) -> None:
        self.kind, self.start, self.end, self.joiner, self.bang = kind, start, start, joiner, bang
        self.lists: list[list[ShellNode]] = []
        self.substs: list[ShellNode] = []
        self.tsubsts: list[ShellNode] = []
        self.header: tuple[int, int] | None = None
        self.trailer: tuple[int, int] | None = None


#: Words that open a compound command the tree reads.
_TREE_OPEN = frozenset({"if", "while", "until", "for"})
#: Reserved words the tree does not read where a command starts.
_TREE_STOP = frozenset({"case", "esac", "coproc", "function", "select", "in", "then", "elif",
                        "else", "fi", "do", "done", "}"})
#: What ends a plain word (a reserved word is one only before one of these).
_WORD_END = " \t\n;&|()<>"
_REDIRECT_OP = re.compile(r"\d*(?:>>|>&|>\||<>|<&|<|>)")
_FOR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
#: bash's ``{name}`` before a redirection operator.
_FD_WORD = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}[<>]")
_AND_OR_PIPE = ("&&", "||", "|", "|&")


def shell_tree(plain: str) -> list[ShellNode] | None:
    """The top list of the command ``plain``, a text :func:`blank_quoted`
    gave, read as the shell reads its structure: simple commands joined by
    ``;``, a newline, ``&&``, ``||``, ``|`` or ``|&``, each of which may be
    a subshell, a group or an ``if``, ``while``, ``until`` or ``for``
    command, and the substitutions in each. A reserved word counts only
    where a command starts (``echo done`` is a plain word). None for
    anything else, which the caller reads as a line whose structure it
    does not know: a background ``&`` or ``&>``, a comment, a here-document,
    a ``case``, ``select``, ``coproc`` or function definition, an
    arithmetic command or expansion, a ``(`` that opens nothing here
    (``a=(1 2)``), a brace alone where no group opens or closes (``echo
    }``), bash's ``{fd}<f``, whitespace the shell does not split on, and
    any text that does not read as a whole. A brace inside a word
    (``{a,b}``) is part of the word."""
    if re.search(r"[^\S \t\n]", plain):
        return None
    try:
        items, i = _tree_list(plain, 0, frozenset({""}))
    except (_Unsplittable, ValueError, IndexError):
        return None
    return items if i >= len(plain) and items else None


def _skip(s: str, i: int, newlines: bool = False) -> int:
    blanks = " \t\n" if newlines else " \t"
    while i < len(s):
        if s[i] in blanks:
            i += 1
        elif s.startswith("\\\n", i):
            i += 2
        else:
            break
    return i


def _tree_word(s: str, i: int) -> str:
    """The word at ``s[i]`` when it could be a reserved word (letters,
    ``{``, ``}``, ``!``, followed by a blank or an operator), else ""."""
    j = i
    while j < len(s) and (s[j].isalpha() or s[j] in "{}!"):
        j += 1
    if j == i or (j < len(s) and s[j] not in _WORD_END):
        return ""
    return s[i:j]


def _tree_list(s: str, i: int, closers: frozenset[str]) -> tuple[list[ShellNode], int]:
    """The list at ``s[i]`` up to one of ``closers`` (``)`` or a backtick
    anywhere, ``}`` or a reserved word where a command starts, "" for the
    end of the text): its commands, and where it stopped."""
    items: list[ShellNode] = []
    joiner: str | None = None
    while True:
        i = _skip(s, i, newlines=not items or joiner in _AND_OR_PIPE)
        if i >= len(s):
            if "" not in closers or joiner in _AND_OR_PIPE:
                raise _Unsplittable("end")
            return items, i
        c = s[i]
        if c in ";\n":
            if s.startswith(";;", i) or not items or joiner in _AND_OR_PIPE:
                raise _Unsplittable("joiner")
            joiner = c
            i += 1
            continue
        word = _tree_word(s, i)
        if c in ")`" or (word and word in closers):
            if c not in closers and word not in closers:
                raise _Unsplittable("close")
            if not items or joiner in _AND_OR_PIPE or (word and joiner is None):
                raise _Unsplittable("close")
            return items, i
        if items and joiner is None:
            raise _Unsplittable("joiner")
        bang = False
        while word in ("!", "time"):
            bang = True
            i = _skip(s, i + len(word))
            if word == "time":
                for opt in ("-p", "--"):
                    if s.startswith(opt, i) and (i + 2 >= len(s) or s[i + 2] in " \t"):
                        i = _skip(s, i + 2)
            word = _tree_word(s, i)
        if i >= len(s) or s.startswith("((", i) or word in _TREE_STOP:
            raise _Unsplittable(word or "((")
        node = ShellNode("cmd", i, joiner, bang)
        if s[i] == "(":
            node.kind = "subshell"
            inner, i = _tree_list(s, i + 1, frozenset({")"}))
            node.lists.append(inner)
            i = _tree_trailer(s, i + 1, node, "")
        elif word == "{":
            node.kind = "group"
            inner, i = _tree_list(s, i + 1, frozenset({"}"}))
            node.lists.append(inner)
            i = _tree_trailer(s, i + 1, node, "")
        elif word in _TREE_OPEN:
            node.kind = "compound"
            i = _tree_compound(s, i, word, node)
        else:
            i = _tree_simple(s, i, closers, node)
        items.append(node)
        joiner = None
        i = _skip(s, i)
        for op in ("&&", "||", "|&", "|"):
            if s.startswith(op, i):
                joiner = op
                i += len(op)
                break
        else:
            if i < len(s) and s[i] not in ";\n)`":
                raise _Unsplittable("after")


def _tree_compound(s: str, i: int, word: str, node: ShellNode) -> int:
    """Read the compound command opened by ``word`` at ``s[i]`` into
    ``node``; where it ends."""
    i += len(word)
    if word == "for":
        m = _FOR_NAME.match(s, _skip(s, i))
        if not m:
            raise _Unsplittable("for")
        i = _skip(s, m.end())
        if _tree_word(s, i) != "in":
            raise _Unsplittable("for")
        i = _tree_simple(s, i + 2, frozenset(), node)
        i = _skip(s, i)
        if i >= len(s) or s[i] not in ";\n":
            raise _Unsplittable("for")
        node.header = (node.start, i)
        i = _skip(s, i + 1, newlines=True)
        if _tree_word(s, i) != "do":
            raise _Unsplittable("for")
        body, i = _tree_list(s, i + 2, frozenset({"done"}))
        node.lists.append(body)
        return _tree_trailer(s, i, node, "done")
    if word == "if":
        while True:
            cond, i = _tree_list(s, i, frozenset({"then"}))
            body, i = _tree_list(s, i + 4, frozenset({"elif", "else", "fi"}))
            node.lists += [cond, body]
            last = _tree_word(s, i)
            if last == "elif":
                i += 4
                continue
            if last == "else":
                body, i = _tree_list(s, i + 4, frozenset({"fi"}))
                node.lists.append(body)
            return _tree_trailer(s, i, node, "fi")
    cond, i = _tree_list(s, i, frozenset({"do"}))
    body, i = _tree_list(s, i + 2, frozenset({"done"}))
    node.lists += [cond, body]
    return _tree_trailer(s, i, node, "done")


def _tree_trailer(s: str, i: int, node: ShellNode, closing: str) -> int:
    """Read the redirections after a subshell's ``)`` or a group's ``}``
    (``i`` just past it, ``closing`` ""), or after a compound command's
    ``closing`` word (``i`` at it), into ``node``; where they end."""
    start = i
    i += len(closing)
    node.end = i
    after = node.end
    i = _skip(s, i)
    first = i
    while i < len(s):
        m = _REDIRECT_OP.match(s, i)
        if not m or s.startswith(("<(", ">(", "<<", "&>"), i):
            break
        target = ShellNode("cmd", m.end())
        i = _tree_simple(s, _skip(s, m.end()), frozenset(), target, one_word=True)
        node.tsubsts += target.substs
        node.end = i
        i = _skip(s, i)
    if node.end > after:
        node.trailer = (start if closing else first, node.end)
    return node.end


def _tree_simple(s: str, i: int, closers: frozenset[str], node: ShellNode,
                 one_word: bool = False) -> int:
    """Read the simple command at ``s[i]`` into ``node`` (its substitutions),
    or with ``one_word`` only the word there; where it ends."""
    word_start = True
    while i < len(s):
        c = s[i]
        if c in " \t" or s.startswith("\\\n", i):
            if one_word:
                break
            i = _skip(s, i)
            word_start = True
            continue
        if c in ";\n|)" or (c == "`" and "`" in closers) or s.startswith("&&", i):
            break
        if (c in "&(" or (c == "#" and word_start)
                or s.startswith(("<<", "$((", "<((", ">(("), i) or (c in "{}" and (
                    word_start and (i + 1 >= len(s) or s[i + 1] in _WORD_END)
                    or (c == "{" and word_start and _FD_WORD.match(s, i))))):
            # `{` or `}` alone opens or closes a group the line does not
            # read here; `{fd}<f` opens a descriptor dash runs as a word.
            raise _Unsplittable(c)
        if s.startswith(("$(", "<(", ">("), i) or c == "`":
            width = 1 if c == "`" else 2
            sub = ShellNode("subst", i + width)
            inner, close = _tree_list(s, i + width, frozenset({"`" if width == 1 else ")"}))
            sub.lists.append(inner)
            sub.end = close
            node.substs.append(sub)
            i = close + 1
        elif s.startswith("${", i):
            i = _match_brace(s, i + 1) + 1
        elif c == "'":
            i = s.index("'", i + 1) + 1
        elif c == '"':
            i = _tree_dquote(s, i, node)
        elif c == "\\":
            i += 2
        elif c in "<>":
            m = _REDIRECT_OP.match(s, i)
            i = m.end() if m else i + 1
            word_start = True
            continue
        else:
            i += 1
        word_start = False
    node.end = i
    return i


def _tree_dquote(s: str, i: int, node: ShellNode) -> int:
    """Read the double-quoted string at ``s[i]`` (its substitutions into
    ``node``); one past its end."""
    j = i + 1
    while j < len(s):
        c = s[j]
        if c == '"':
            return j + 1
        if c == "\\":
            j += 2
        elif s.startswith("$((", j):
            raise _Unsplittable("arithmetic")
        elif s.startswith("$(", j) or c == "`":
            width = 1 if c == "`" else 2
            sub = ShellNode("subst", j + width)
            inner, close = _tree_list(s, j + width, frozenset({"`" if width == 1 else ")"}))
            sub.lists.append(inner)
            sub.end = close
            node.substs.append(sub)
            j = close + 1
        elif s.startswith("${", j):
            j = _match_brace(s, j + 1, in_dquote=True) + 1
        else:
            j += 1
    raise _Unsplittable("dquote")
