#!/usr/bin/env python3
"""Graders for the grep-vs-code experiment. Pure functions over (final text, truth).

Receipt: evals/agy-code-profile-2026-12-18.md; replay: evals/agy_code_profile.py.

usage (self-test against the truth itself): python3 evals/agy_code_graders.py TRUTH.json
"""
from __future__ import annotations

import json
import re
import sys

PACKAGES = ("billing", "orders", "notifications", "reporting")


def answer_block(text: str) -> tuple[str, bool]:
    """Text after the last line that is the ANSWER marker (markdown-tolerant)."""
    lines = text.splitlines()
    idx = None
    for i, line in enumerate(lines):
        if re.fullmatch(r"\s*[#>*`_\s]*ANSWER[:*`_\s]*", line):
            idx = i
    if idx is None:
        return text, False
    return "\n".join(lines[idx + 1:]), True


def _normalize_path(raw: str, files: list[str]) -> str | None:
    raw = raw.strip().lstrip("./")
    best = None
    for f in files:
        if (raw == f or raw.endswith("/" + f)) and (best is None or len(f) > len(best)):
            best = f
    return best


PAIR_RE = re.compile(r"((?:[\w.-]+/)*[\w.-]+\.py)(?::L?|#L|,?\s+line\s+)(\d+)")


def grade_t1(text: str, truth: dict) -> dict:
    block, format_ok = answer_block(text)
    files = truth["files_list"]
    sites = truth["t1"]["sites"]
    preds: list[tuple[str, int]] = []
    unknown: list[str] = []
    for m in PAIR_RE.finditer(block):
        f = _normalize_path(m.group(1), files)
        if f is None:
            unknown.append(m.group(0))
            continue
        pair = (f, int(m.group(2)))
        if pair not in preds:
            preds.append(pair)
    matched_truth: set[int] = set()
    tp = 0
    fps = []
    for f, line in preds:
        hit = next((i for i, s in enumerate(sites)
                    if i not in matched_truth and s["path"] == f and s["line"] <= line <= s["end_line"]), None)
        if hit is None:
            # A second line inside an already-matched multi-line call is not a new false positive.
            if any(s["path"] == f and s["line"] <= line <= s["end_line"] for s in sites):
                continue
            fps.append(f"{f}:{line}")
        else:
            matched_truth.add(hit)
            tp += 1
    fn = [f"{s['path']}:{s['line']}" for i, s in enumerate(sites) if i not in matched_truth]
    npred = tp + len(fps)
    precision = tp / npred if npred else 0.0
    recall = tp / len(sites) if sites else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    counts: dict[str, int] = {}
    for m in re.finditer(r"PACKAGE\s+[`*_]*([a-z_]+)[`*_]*\s*[:=(]\s*(\d+)", block, re.IGNORECASE):
        counts[m.group(1).lower()] = int(m.group(2))
    if not counts:
        alternatives = "|".join(PACKAGES)
        for m in re.finditer(rf"^[\s#*>-]*[`*_]*({alternatives})[`*_/]*\s*(?:\(|:|=|-|—)\s*(\d+)",
                             block, re.IGNORECASE | re.MULTILINE):
            counts.setdefault(m.group(1).lower(), int(m.group(2)))
    truth_counts = truth["t1"]["counts"]
    counts_exact = all(counts.get(p, 0) == truth_counts.get(p, 0) for p in PACKAGES) and \
        all(p in PACKAGES for p in counts if counts[p])
    return {"task": "t1", "format_ok": format_ok, "tp": tp, "fp": len(fps), "fn": len(fn),
            "precision": round(precision, 3), "recall": round(recall, 3), "f1": round(f1, 3),
            "counts": counts, "counts_exact": counts_exact, "false_positives": fps,
            "missed": fn, "unparsed_paths": unknown[:10],
            "pass": tp == len(sites) and not fps and counts_exact,
            "score": f"P={precision:.2f} R={recall:.2f} counts={'ok' if counts_exact else 'wrong'}"}


NONE_WORDS = {"<none>", "none", "(none)", "no default", "n/a", "-", "—", "<no default>", "(no default)", "null"}
EMPTY_WORDS = {"<empty>", "(empty)", "empty", "empty string", "<empty string>", '""', "''", "``"}


def _default(raw: str):
    s = raw.strip().rstrip(".;,")
    if s.lower() in NONE_WORDS:
        return None
    if s.lower() in EMPTY_WORDS:
        return ""
    s = re.sub(r"\s*\((?![^)]*\bnone\b|[^)]*\bempty\b)[^)]*\)\s*$", "", s)  # trailing "(where)" notes
    s = s.strip().strip("`").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1]
    if s.lower() in NONE_WORDS:
        return None
    if s.lower() in EMPTY_WORDS:
        return ""
    return s


VAR_LINE = re.compile(r"^[\s*>-]*(?:VAR\s+)?[`*_]*([A-Z][A-Z0-9_]{2,})[`*_]*\s*[:=]\s*(.*)$")


def grade_t2(text: str, truth: dict) -> dict:
    block, format_ok = answer_block(text)
    reported: dict[str, set] = {}
    disagree: set[str] | None = None
    for line in block.splitlines():
        m_d = re.match(r"^[\s*>`_-]*DISAGREE[`*_]*\s*:\s*(.*)$", line)
        if m_d:
            disagree = set(re.findall(r"[A-Z][A-Z0-9_]{2,}", m_d.group(1))) - {"NONE"}
            continue
        m = VAR_LINE.match(line)
        if not m or m.group(1) in {"ANSWER", "PACKAGE", "VAR"}:
            continue
        rest = m.group(2)
        parts = rest.split("|") if "|" in rest else ([rest] if "," not in rest else rest.split(","))
        reported[m.group(1)] = {_default(p) for p in parts if p.strip() != ""} or {None}
    tvars = truth["t2"]["variables"]
    tset, rset = set(tvars), set(reported)
    tp = len(tset & rset)
    vp = tp / len(rset) if rset else 0.0
    vr = tp / len(tset) if tset else 0.0
    defaults_ok = sorted(v for v in tset & rset if reported[v] == set(tvars[v]["defaults"]))
    defaults_wrong = {v: sorted(map(str, reported[v])) for v in tset & rset if v not in defaults_ok}
    tdis = set(truth["t2"]["disagree"])
    dis = disagree if disagree is not None else set()
    dtp = len(dis & tdis)
    dp = dtp / len(dis) if dis else 0.0
    dr = dtp / len(tdis) if tdis else 0.0
    ok = rset == tset and dis == tdis and len(defaults_ok) == len(tset)
    return {"task": "t2", "format_ok": format_ok and disagree is not None,
            "vars_precision": round(vp, 3), "vars_recall": round(vr, 3), "vars_exact": rset == tset,
            "extra_vars": sorted(rset - tset), "missing_vars": sorted(tset - rset),
            "defaults_correct": len(defaults_ok), "defaults_total": len(tset), "defaults_wrong": defaults_wrong,
            "disagree_reported": sorted(dis), "disagree_exact": dis == tdis,
            "disagree_precision": round(dp, 3), "disagree_recall": round(dr, 3),
            "pass": ok,
            "score": (f"vars {tp}/{len(tset)} (+{len(rset - tset)} extra) defaults {len(defaults_ok)}/{len(tset)} "
                      f"disagree={'exact' if dis == tdis else 'wrong'}")}


def grade(task: str, text: str, truth: dict) -> dict:
    return grade_t1(text, truth) if task == "t1" else grade_t2(text, truth)


def _selftest(truth: dict) -> None:
    t1 = truth["t1"]
    lines = ["Some notes billing/invoices.py is big.", "ANSWER"]
    for p in PACKAGES:
        lines.append(f"PACKAGE {p}: {t1['counts'].get(p, 0)}")
        lines += [f"{s['path']}:{s['line']}" for s in t1["sites"] if s["package"] == p]
    g = grade_t1("\n".join(lines), truth)
    assert g["pass"], g
    bad = "\n".join(lines[:-1] + ["orders/batch.py:999"])
    g2 = grade_t1(bad, truth)
    assert not g2["pass"] and g2["fp"] == 1 and g2["fn"] == 1, g2
    t2 = truth["t2"]
    out = ["ANSWER"]
    for v, d in t2["variables"].items():
        vals = ["<none>" if x is None else ("<empty>" if x == "" else x) for x in d["defaults"]]
        out.append(f"VAR {v}: " + " | ".join(vals))
    out.append("DISAGREE: " + ", ".join(t2["disagree"]))
    g3 = grade_t2("\n".join(out), truth)
    assert g3["pass"], g3
    md = ["**ANSWER**"] + [f"- `{v}`: `\"{d['defaults'][0]}\"`" if d["defaults"][0] else f"- `{v}`: (none)"
                           for v, d in t2["variables"].items()] + ["DISAGREE: none"]
    g4 = grade_t2("\n".join(md), truth)
    assert not g4["pass"] and g4["vars_exact"], g4
    print(json.dumps({"t1": g["score"], "t1_bad": g2["score"], "t2": g3["score"], "t2_md": g4["score"]}))


if __name__ == "__main__":
    with open(sys.argv[1]) as fh:
        _selftest(json.load(fh))
