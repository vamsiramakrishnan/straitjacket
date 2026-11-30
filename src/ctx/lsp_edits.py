"""Translate untrusted LSP WorkspaceEdits into ctx's sealed CAS plans.

Only edits to observed, existing workspace text files are accepted. Commands,
resource operations, annotations, overlaps and unknown versions are refused.
"""
from __future__ import annotations

import bisect
import heapq
from urllib.parse import urlparse

from ctx.textutil import clip_redacting  # redaction-aware clips
from ctx import anchors, lsp
from ctx.edit_transactions import MAX_EDITS, EditTransactionError, create_edit_plan


def _offset(text: str, position: dict) -> int:
    line, character = position.get('line'), position.get('character')
    if type(line) is not int or type(character) is not int or min(line, character) < 0:
        raise EditTransactionError('invalid LSP position')
    lines = lsp.lsp_splitlines(text, keepends=True)
    if not lines or text.endswith(('\n', '\r')):
        lines.append('')
    if line >= len(lines):
        raise EditTransactionError('LSP line outside document')
    content = lines[line].removesuffix('\n').removesuffix('\r')
    units = 0
    for index, char in enumerate(content):
        if units == character:
            return sum(map(len, lines[:line])) + index
        units += len(char.encode('utf-16-le')) // 2
        if units > character:
            raise EditTransactionError('LSP position splits a UTF-16 surrogate pair')
    if units != character:
        raise EditTransactionError('LSP column outside document')
    return sum(map(len, lines[:line])) + len(content)


def _line_index_for_pos(line_starts: list[int], pos: int) -> int:
    if pos >= line_starts[-1]:
        return len(line_starts) - 1
    return bisect.bisect_right(line_starts, pos) - 1


def minimal_hunk_requests(
    rel: str,
    before_text: str,
    spans: list[tuple[int, int, str]],
    *,
    max_hunks: int = 32,
) -> list[dict[str, str]]:
    """Build minimal anchored line-span edit requests from sorted non-overlapping char spans."""
    if max_hunks < 1:
        raise ValueError('max_hunks must be at least 1')
    if not spans:
        return []
    if not before_text:
        raise EditTransactionError('empty files or excessive/missing text edits are unsupported')
    logical_lines = before_text.splitlines()
    pieces = before_text.splitlines(keepends=True)
    if not pieces or len(logical_lines) != len(pieces):
        raise EditTransactionError(f'could not form stable line spans for {rel}')

    line_starts: list[int] = []
    line_ends: list[int] = []
    offset = 0
    for part in pieces:
        line_starts.append(offset)
        offset += len(part)
        line_ends.append(offset)

    text_len = len(before_text)
    hunks: list[list] = []  # [s_idx, e_idx, list[tuple[int, int, str]]]
    prev_start = -1
    prev_end = -1
    for start, end, new_text in spans:
        if not (0 <= start <= end <= text_len):
            raise EditTransactionError('edit span outside document')
        if prev_end >= 0 and (start < prev_end or start == prev_start):
            raise EditTransactionError('overlapping or ambiguous LSP edits')
        prev_start, prev_end = start, end

        s_idx = _line_index_for_pos(line_starts, start)
        e_idx = _line_index_for_pos(line_starts, end - 1) if end > start else s_idx
        if hunks and s_idx <= hunks[-1][1] + 1:
            if e_idx > hunks[-1][1]:
                hunks[-1][1] = e_idx
            hunks[-1][2].append((start, end, new_text))
        else:
            hunks.append([s_idx, e_idx, [(start, end, new_text)]])

    if len(hunks) > max_hunks:
        n = len(hunks)
        next_i = [i + 1 if i + 1 < n else -1 for i in range(n)]
        alive = [True] * n
        heap = [(hunks[i + 1][0] - hunks[i][1], i, i + 1) for i in range(n - 1)]
        heapq.heapify(heap)
        count = n
        while count > max_hunks and heap:
            _, left, right = heapq.heappop(heap)
            if not alive[left] or not alive[right] or next_i[left] != right:
                continue
            hunks[left][1] = hunks[right][1]
            hunks[left][2].extend(hunks[right][2])
            alive[right] = False
            nxt = next_i[right]
            next_i[left] = nxt
            if nxt != -1:
                heapq.heappush(heap, (hunks[nxt][0] - hunks[left][1], left, nxt))
            count -= 1
        hunks = [h for h, ok in zip(hunks, alive) if ok]

    requests: list[dict[str, str]] = []
    for s_idx, e_idx, hunk_spans in hunks:
        base = line_starts[s_idx]
        end_off = line_ends[e_idx]
        chunk = before_text[base:end_off]
        for start, end, new_text in reversed(hunk_spans):
            chunk = chunk[: start - base] + new_text + chunk[end - base :]
        s_line, e_line = s_idx + 1, e_idx + 1
        span_anchor = anchors.anchor(logical_lines[s_idx : e_idx + 1])
        requests.append({
            'path': rel,
            'span': anchors.format_span(s_line, e_line, span_anchor),
            'replacement': chunk,
        })
    return requests


def _fit_hunk_budget(
    file_specs: list[tuple[str, str, list[tuple[int, int, str]]]],
    *,
    total_cap: int = MAX_EDITS,
    default_per_file: int = 32,
) -> list[dict[str, str]]:
    """Build minimal hunks across files while staying within the transaction edit cap."""
    per_file = [
        minimal_hunk_requests(rel, text, spans, max_hunks=default_per_file)
        for rel, text, spans in file_specs
    ]
    total = sum(len(items) for items in per_file)
    while total > total_cap:
        idx = max(range(len(per_file)), key=lambda i: len(per_file[i]))
        cur = len(per_file[idx])
        if cur <= 1:
            break
        excess = total - total_cap
        new_cap = max(1, cur - excess)
        rel, text, spans = file_specs[idx]
        per_file[idx] = minimal_hunk_requests(rel, text, spans, max_hunks=new_cap)
        total = sum(len(items) for items in per_file)
    return [req for items in per_file for req in items]


def workspace_edit_plan(ws, store, edit: dict, observed: dict[str, bytes], versions: dict) -> dict:
    try:
        return _workspace_edit_plan(ws, store, edit, observed, versions)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise EditTransactionError(f'malformed LSP workspace edit: {exc}') from exc


def _workspace_edit_plan(ws, store, edit: dict, observed: dict[str, bytes], versions: dict) -> dict:
    if not isinstance(edit, dict) or edit.get('changeAnnotations'):
        raise EditTransactionError('annotated or missing workspace edit is unsupported')
    if 'changes' in edit and 'documentChanges' in edit:
        raise EditTransactionError('workspace edit contains both edit representations')
    changes = []
    for uri, edits in edit.get('changes', {}).items():
        changes.append((uri, None, edits))
    for item in edit.get('documentChanges', []):
        if 'kind' in item or 'textDocument' not in item:
            raise EditTransactionError('LSP resource operations are not supported')
        document = item['textDocument']
        changes.append((document['uri'], document.get('version'), item['edits']))
    if not changes or len(changes) > 128:
        raise EditTransactionError('workspace edit must contain 1 to 128 files')
    file_specs: list[tuple[str, str, list[tuple[int, int, str]]]] = []
    seen = set()
    for uri, version, edits in changes:
        parsed = urlparse(uri)
        if parsed.scheme != 'file' or parsed.netloc not in ('', 'localhost') or parsed.query or parsed.fragment:
            raise EditTransactionError('workspace edits require local file URIs')
        rel = lsp._rel_of(uri, ws.root)
        if rel is None or rel not in observed or rel in seen:
            raise EditTransactionError('unobserved, duplicate or outside-workspace edit target')
        seen.add(rel)
        path = ws.confine(rel, must_exist=True)
        from ctx.read_delta import is_secret_or_internal_rel
        if ws.is_ignored(rel) or is_secret_or_internal_rel(rel) or path.is_symlink():
            raise EditTransactionError('edit target is excluded or a symlink')
        if version is not None and (type(version) is not int or versions.get(uri) != version):
            raise EditTransactionError('unknown or stale LSP document version')
        before = observed[rel]
        if path.read_bytes() != before:
            raise EditTransactionError('source changed while the server computed edits')
        text = before.decode('utf-8')
        if not text or not isinstance(edits, list) or not 0 < len(edits) <= 4096:
            raise EditTransactionError('empty files or excessive/missing text edits are unsupported')
        spans = []
        for item in edits:
            if 'annotationId' in item or not isinstance(item.get('newText'), str):
                raise EditTransactionError('invalid or annotated text edit')
            start, end = _offset(text, item['range']['start']), _offset(text, item['range']['end'])
            if end < start:
                raise EditTransactionError('reversed LSP edit range')
            spans.append((start, end, item['newText']))
        spans.sort(key=lambda item: (item[0], item[1]))
        for left, right in zip(spans, spans[1:]):
            if right[0] < left[1] or right[0] == left[0]:
                raise EditTransactionError('overlapping or ambiguous LSP edits')
        after_bytes = len(before) + sum(
            len(new_text.encode('utf-8')) - len(text[start:end].encode('utf-8'))
            for start, end, new_text in spans
        )
        if after_bytes > 2 * 1024 * 1024:
            raise EditTransactionError('replacement exceeds 2 MiB')
        file_specs.append((rel, text, spans))
    requests = _fit_hunk_budget(file_specs, total_cap=MAX_EDITS)
    plan = create_edit_plan(ws, store, {'schema': 'ctx.edit-request/v1', 'edits': requests}, exact_files=True)
    # Close the snapshot/planning race before exposing a usable plan.
    if any(ws.confine(rel).read_bytes() != observed[rel] for rel in seen):
        raise EditTransactionError('source changed while sealing the LSP edit plan')
    return plan


def propose(ws, store, rel: str, operation: str, *, line=1, col=1, new_name=None,
            action_index=None, timeout=20) -> dict:
    from ctx.read_delta import is_secret_or_internal_rel
    from ctx.skeleton import language_for

    observed = {}
    total = 0
    language = language_for(rel)
    for name in ws.list_files():
        if language_for(name) != language or is_secret_or_internal_rel(name):
            continue
        path = ws.confine(name, must_exist=True)
        if path.is_symlink() or is_secret_or_internal_rel(ws.relativize(path)) or path.stat().st_size > 2 * 1024 * 1024:
            continue
        data = path.read_bytes()
        try:
            data.decode('utf-8')
        except UnicodeError:
            continue
        total += len(data)
        if len(observed) >= 4096 or total > 32 * 1024 * 1024:
            raise EditTransactionError('refactor observation exceeds 4096 files or 32 MiB; narrow the workspace')
        observed[name] = data
    result = lsp.semantic_request(ws.root, rel, operation, line=line, col=col,
                                  timeout=timeout, new_name=new_name)
    edit = result['answer']
    if operation == 'actions':
        actions = edit or []
        if not isinstance(actions, list) or any(not isinstance(a, dict) for a in actions):
            raise EditTransactionError('malformed code-action response')
        if len(actions) > 64:
            raise EditTransactionError('server returned more than 64 code actions; narrow the target')
        if action_index is None:
            return {'server': result['server'], 'actions': [
                {'index': i, 'title': clip_redacting(str(a.get('title', '')), 200),
                 'plannable': bool(a.get('edit')) and not a.get('command') and not a.get('disabled')}
                for i, a in enumerate(actions)]}
        if type(action_index) is not int or not 0 <= action_index < len(actions):
            raise EditTransactionError('code action index out of range')
        action = actions[action_index]
        if action.get('command') or action.get('disabled') or not action.get('edit'):
            raise EditTransactionError('code action requires an unsupported command/resolve step or is disabled')
        edit = action['edit']
    return {'server': result['server'], 'plan': workspace_edit_plan(ws, store, edit, observed, result['versions'])}
