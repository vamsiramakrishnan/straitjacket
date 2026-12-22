// Grounded receipts and data sourced directly from:
// - evals/field-needle-record.json & evals/field-needle-2026-07-20.md
// - evals/anchor-drift-2026-08-20.json & evals/anchor-drift-2026-08-20.md
// - tests/fixtures/field_needle_main_digest.txt
// - evals/agentbench/deepswe-2026-09-13.md, RESULTS.md, results/pack_recall.json

export const APP_VERSION = '1.10.0';

export const EVIDENCE_FATES = [
  {
    id: 'straitjacket',
    modeIndex: 0,
    label: 'Straitjacket ctx run',
    tag: 'CONTAINED · ADDRESSABLE',
    tone: 'blue',
    tokens: 531,
    reduction: '−99.82%',
    barPct: 0.4,
    quietNeedle: 'Preserved (line 14,238)',
    address: 'run:8956c843e556#stdout',
    summary:
      'Captures all 20,001 lines (1,002,594 B / 979.1 KiB) once on disk, clusters 11 log templates covering 100% of lines, surfaces the quiet fallback at line 14,238, and emits a deterministic retrieval handle.',
  },
  {
    id: 'naive',
    modeIndex: 1,
    label: 'Naive raw flood',
    tag: 'RESIDENT FLOOD',
    tone: 'red',
    tokens: 302628,
    reduction: '0%',
    barPct: 100,
    quietNeedle: 'Survived (buried in flood)',
    address: 'None',
    summary:
      'Dumps all 302,628 o200k_base tokens straight into the active transcript. The entire log stays resident and is re-read on every subsequent turn.',
  },
  {
    id: 'trunc',
    modeIndex: 2,
    label: 'Head + Tail truncation',
    tag: 'SILENT LOSS',
    tone: 'red',
    tokens: 1219,
    reduction: '−99.60%',
    barPct: 1.8,
    quietNeedle: 'LOST (middle discarded)',
    address: 'None',
    summary:
      'Slices out the middle of the 20,001-line log (caveman head+tail truncation model) without a handle or coverage receipt. The quiet needle at line 14,238 vanishes silently.',
  },
];

// Verbatim lines from tests/fixtures/field_needle_main_digest.txt
export const DIGEST_SPECIMEN_LINES = [
  { cls: 'tok-amber', text: '[ctx run:8956c843e556 profile=logtemplate/v1]' },
  { cls: 'tok-dim', text: 'command: cat corpus.log' },
  { cls: 'tok-dim', text: 'exit: 0' },
  { cls: 'tok-blue', text: 'stdout: 20,001 lines · 979.1 KiB · est 250,648 tokens' },
  { cls: 'tok-dim', text: 'templates: 11 cover 20,001/20,001 lines · top 10 shown (20,000 lines)' },
  { cls: 'tok-base', text: '  2,608× L6: INFO worker-<*> request req-<*> enqueued in <*> · span 0f44195122' },
  { cls: 'tok-dim', text: '  1× L5000: ERROR db-pool connection refused on shard <*> (attempt <*>)' },
  {
    cls: 'tok-amber',
    text: '  1× L14238: INFO worker-<*> checkout request req-<*> fell back to legacy gateway after circuit opened',
  },
  { cls: 'tok-dim', text: 'exceptional:' },
  {
    cls: 'tok-amber',
    text: '  L14238: INFO worker-14 checkout request req-14237 fell back to legacy gateway after circuit opened',
  },
  { cls: 'tok-green', text: 'coverage:' },
  { cls: 'tok-green', text: '  parsed: 20,001/20,001 lines' },
  { cls: 'tok-green', text: '  shown: 13 spans · omitted: 19,988 lines' },
  { cls: 'tok-blue', text: 'next:' },
  { cls: 'tok-blue', text: "  ctx search run:8956c843e556 'ERROR' --context 3" },
  { cls: 'tok-blue', text: '  ctx get run:8956c843e556#stdout --lines 5000:5003' },
];

export const FOUR_GATES = [
  {
    id: 'birth',
    num: '01',
    name: 'BIRTH',
    question: 'Can this operation flood at the source?',
    detail:
      'Intercepts commands, shell pipelines, and test runners via ctx run before raw megabytes ever touch the conversation transcript.',
    command: 'ctx run -- pytest -q',
    ringX: -0.45,
  },
  {
    id: 'entry',
    num: '02',
    name: 'ENTRY',
    question: 'What actually crossed the host boundary?',
    detail:
      'Host hooks and wire observers measure bytes across commands, MCP tools, and web fetches—replacing oversized results deterministically.',
    command: 'ctx setup && ctx doctor',
    ringX: -0.15,
  },
  {
    id: 'residence',
    num: '03',
    name: 'RESIDENCE',
    question: 'What stays in active context across turns?',
    detail:
      'Keeps only the 531-token digest resident while raw artifacts sit safely on disk; retrieves exact line slices only when requested.',
    command: 'ctx get run:8956c843e556#stdout --lines 14228:14248',
    ringX: 0.15,
  },
  {
    id: 'emission',
    num: '04',
    name: 'EMISSION',
    question: 'What should the worker hand back out?',
    detail:
      'Workers cite immutable handles and anchored repo ranges instead of pasting raw payloads or forwarding conversation transcripts.',
    command: 'ctx search run:8956c843e556 \'ERROR\' --context 3',
    ringX: 0.45,
  },
];

// Counts match evals/anchor-drift-2026-08-20.json (1,920 replayed lookups across 40 repo files).
// Code snippets below are illustrative examples anchored around src/ctx/refs.py L49:51.
export const ANCHOR_SCENARIOS = [
  {
    id: 'insert-above',
    label: 'Insert Above',
    illustrative: true,
    cases: 480,
    relocated: 478,
    verified: 2,
    refused: 0,
    anchoredWrong: 0,
    unanchoredWrong: 478,
    status: 'RELOCATED',
    tone: 'green',
    shiftOffset: 0.34,
    isRefused: false,
    beforeLines: [
      { n: 49, code: 'def parse_ref(text: str) -> Ref:', highlight: true },
      { n: 50, code: '    text = text.strip()', highlight: true },
      { n: 51, code: '    alias = None', highlight: true },
    ],
    afterLines: [
      { n: 49, code: '# inserted helper comment above span', inserted: true },
      { n: 50, code: 'def _normalize(raw: str) -> str: return raw.strip()', inserted: true },
      { n: 51, code: 'def parse_ref(text: str) -> Ref:', highlight: true },
      { n: 52, code: '    text = text.strip()', highlight: true },
      { n: 53, code: '    alias = None', highlight: true },
    ],
    verdict:
      'Receipt (insert-above): 478 relocated, 2 verified in place, 0 refused, 0 anchored wrong (vs 478 silently wrong unanchored). Illustrative span shifted L49:51 → L51:53.',
  },
  {
    id: 'delete-above',
    label: 'Delete Above',
    illustrative: true,
    cases: 480,
    relocated: 480,
    verified: 0,
    refused: 0,
    anchoredWrong: 0,
    unanchoredWrong: 480,
    status: 'RELOCATED',
    tone: 'green',
    shiftOffset: -0.32,
    isRefused: false,
    beforeLines: [
      { n: 49, code: 'def parse_ref(text: str) -> Ref:', highlight: true },
      { n: 50, code: '    text = text.strip()', highlight: true },
      { n: 51, code: '    alias = None', highlight: true },
    ],
    afterLines: [
      { n: 46, code: 'def parse_ref(text: str) -> Ref:', highlight: true },
      { n: 47, code: '    text = text.strip()', highlight: true },
      { n: 48, code: '    alias = None', highlight: true },
    ],
    verdict:
      'Receipt (delete-above): 480/480 relocated with 0 wrong answers (vs 480/480 silently wrong unanchored). Illustrative span shifted L49:51 → L46:48 after deleting 3 lines above.',
  },
  {
    id: 'move-the-span',
    label: 'Move Span',
    illustrative: true,
    cases: 480,
    relocated: 480,
    verified: 0,
    refused: 0,
    anchoredWrong: 0,
    unanchoredWrong: 480,
    status: 'RELOCATED',
    tone: 'blue',
    shiftOffset: 0.56,
    isRefused: false,
    beforeLines: [
      { n: 49, code: 'def parse_ref(text: str) -> Ref:', highlight: true },
      { n: 50, code: '    text = text.strip()', highlight: true },
      { n: 51, code: '    alias = None', highlight: true },
    ],
    afterLines: [
      { n: 118, code: 'def parse_ref(text: str) -> Ref:', highlight: true },
      { n: 119, code: '    text = text.strip()', highlight: true },
      { n: 120, code: '    alias = None', highlight: true },
    ],
    verdict:
      'Receipt (move-the-span): 480/480 relocated with 0 wrong answers (vs 480/480 silently wrong unanchored). Anchored lookup tracks moved content across the file.',
  },
  {
    id: 'rewrite-the-span',
    label: 'Rewrite Span',
    illustrative: true,
    cases: 480,
    relocated: 14,
    verified: 0,
    refused: 466,
    anchoredWrong: 0,
    unanchoredWrong: 480,
    status: 'REFUSED · SAFE',
    tone: 'amber',
    shiftOffset: 0.0,
    isRefused: true,
    beforeLines: [
      { n: 49, code: 'def parse_ref(text: str) -> Ref:', highlight: true },
      { n: 50, code: '    text = text.strip()', highlight: true },
      { n: 51, code: '    alias = None', highlight: true },
    ],
    afterLines: [
      { n: 49, code: 'def parse_ref(text: str, *, strict: bool = True) -> Ref:', rewritten: true },
      { n: 50, code: '    return Ref.parse(text.strip(), strict=strict)', rewritten: true },
    ],
    verdict:
      'Receipt (rewrite-the-span): 466 refused safely, 14 relocated (identical repeated text), 0 wrong answers (vs 480/480 silently wrong unanchored). Refusals return action="refresh_and_replan" and leave files untouched.',
  },
];

export const HARNESSES = [
  { id: 'claude', name: 'Claude Code', shortCode: 'CLD', bayNum: '01', icon: './icons/claude.svg', bay: 0, role: 'Plan & Implement', mono: true },
  { id: 'codex', name: 'Codex', shortCode: 'CDX', bayNum: '02', icon: './icons/codex.svg', bay: 1, role: 'Verify & Patch', mono: true },
  { id: 'antigravity', name: 'Antigravity', shortCode: 'AGY', bayNum: '03', icon: './icons/antigravity.png', bay: 2, role: 'Explore & Gemini' },
  { id: 'hermes', name: 'Hermes', shortCode: 'HRM', bayNum: '04', icon: './icons/hermes.svg', bay: 3, role: 'Rewrite & Filter', mono: true },
  { id: 'omp', name: 'Oh My Pi', shortCode: 'OMP', bayNum: '05', icon: './icons/omp.svg', bay: 4, role: 'Bounded Search' },
  { id: 'opencode', name: 'OpenCode', shortCode: 'OPC', bayNum: '06', icon: './icons/opencode.svg', bay: 5, role: 'ACP Worker' },
  { id: 'dsh', name: 'DeepSeek Harness', shortCode: 'DSH', bayNum: '07', icon: './icons/dsh.svg', bay: 6, role: 'Gate & Edit' },
];

// Illustrative dry-run route previews matching docs/ROUTING.md deterministic request shapes.
export const ACP_ROUTES = [
  {
    id: 'general',
    illustrative: true,
    label: 'General Feature Task',
    cmd: "ctx orchestrate 'Add anchor recovery receipt' --dry-run",
    activeBays: [2, 0, 5, 1],
    steps: [
      { stage: 'Explore', harness: 'Antigravity', tier: 'economy', handoff: 'illustrative: repo:src/ctx/refs.py --lines 49:51' },
      { stage: 'Plan', harness: 'Claude Code', tier: 'frontier', handoff: 'illustrative: checkpoint:plan-01 (420 tok)' },
      { stage: 'Implement', harness: 'OpenCode', tier: 'standard', handoff: 'illustrative: patch:verified-diff' },
      { stage: 'Verify', harness: 'Codex', tier: 'economy', handoff: 'illustrative: run:<id>#stdout (exit 0)' },
    ],
  },
  {
    id: 'small-edit',
    illustrative: true,
    label: 'Targeted Small Edit',
    cmd: "ctx orchestrate 'Fix off-by-one in span slicer' --dry-run",
    activeBays: [0, 1],
    steps: [
      { stage: 'Implement', harness: 'Claude Code', tier: 'standard', handoff: 'illustrative: sealed-edit-plan' },
      { stage: 'Verify', harness: 'Codex', tier: 'economy', handoff: 'illustrative: run:<id>#stdout (exit 0)' },
    ],
  },
  {
    id: 'review',
    illustrative: true,
    label: 'Diff Review',
    cmd: "ctx orchestrate 'Review the current diff' --dry-run",
    activeBays: [6, 3],
    steps: [
      { stage: 'Review', harness: 'DeepSeek Harness', tier: 'standard', handoff: 'illustrative: diff:HEAD~1 (bounded)' },
      { stage: 'Relay Check', harness: 'Hermes', tier: 'economy', handoff: 'illustrative: verdict:approved' },
    ],
  },
  {
    id: 'verify',
    illustrative: true,
    label: 'Named Test Verification',
    cmd: "ctx orchestrate 'Run the named pytest test tests/test_acp.py' --dry-run",
    activeBays: [4, 1],
    steps: [
      { stage: 'Search', harness: 'Oh My Pi', tier: 'economy', handoff: 'illustrative: sym:test_acp' },
      { stage: 'Verify', harness: 'Codex', tier: 'economy', handoff: 'illustrative: run:<id>#stdout (exit 0)' },
    ],
  },
];

export const MEASURED_RECEIPTS = [
  {
    workload: '20,001-line log fixture',
    receipt: 'evals/field-needle-2026-07-20.md',
    metric: '531 vs 302,628 tok',
    tone: 'blue',
    detail:
      'Retained the quiet fallback at line 14,238 and emitted a deterministic retrieval address for full inspection.',
  },
  {
    workload: 'Source ranges after edits',
    receipt: 'evals/anchor-drift-2026-08-20.md',
    metric: '0 / 1,920 wrong',
    tone: 'green',
    detail:
      '1,452 relocated, 2 verified in place, 466 explicitly refused, 0 wrong content (vs 1,918 silently wrong unanchored).',
  },
  {
    workload: 'Antigravity SDK · 6 scenarios (v1.7.0)',
    receipt: 'evals/antigravity-v17-ab-2026-12-10.md',
    metric: '-45.4% tokens · -24.8% cost',
    tone: 'green',
    detail:
      '6/6 passed on both arms (gemini-4-hydrogen, n=1): delivered bytes fell 404,079 → 91,458 B (-77.4%), billed tokens 711,239 → 388,661 (-45.4%), cost $0.40679 → $0.30606 (-24.8%); won 6/6 scenarios including large_repo_bugfix (-52.0% tokens) and code_review (-23.6%).',
  },
  {
    workload: 'v1.7.0 hot-path & daemon CLI (N=10)',
    receipt: 'evals/v17-perf-2026-12-10.md',
    metric: '3.6 ms hook · 23.75× search',
    tone: 'blue',
    detail:
      'Warm PostToolUse Read hit 3.635 ms p50 (7.46× vs v1.6.0); ctx-client daemon reached 11.2 ms get (20.21×) and 9.8 ms search (23.75×); 800-row JSON exact table digested 85,541 → 1,193 B in 44.0 ms p50.',
  },
  {
    workload: 'Warm-LSP exploration enrichment',
    receipt: 'evals/explore-lsp-2026-12-09.md',
    metric: '1.84× RPC · 29.9 ms',
    tone: 'blue',
    detail:
      'Single-RPC explore_symbol ran 1.84× faster than 3 RPCs (12.1 vs 22.3 ms p50). Warm Grep hook emitted a 143 B card (2 semantic callers vs 6 raw hits) in 29.9 ms p50; cold and clean reads emitted 0 B (model-free replay).',
  },
  {
    workload: 'DeepSWE · 8 Python tasks · Haiku',
    receipt: 'evals/agentbench/deepswe-2026-09-13.md',
    metric: '177 vs 54 tests',
    tone: 'green',
    detail:
      'Wrapped arm passed 177 held-out fail-to-pass test IDs vs 54 for plain Claude ($5.74 vs $5.42). Neither arm resolved a task within the 60-turn cap.',
  },
  {
    workload: 'File discovery · 14 DeepSWE tasks',
    receipt: 'evals/agentbench/results/pack_recall.json',
    metric: '54.0% vs 42.9%',
    tone: 'blue',
    detail:
      'Top-8 ctx pack recall@8 averaged 54.0% vs 42.9% for grep-count ranking (grep hit >=1 file on 14/14 tasks, pack on 12/14).',
  },
  {
    workload: 'Three live canary tasks',
    receipt: 'evals/agentbench/RESULTS.md',
    metric: '97.5% cache · $0.92',
    tone: 'amber',
    detail:
      'Both arms solved 3/3. Median cache hit rose from 96.5% to 97.5%, while total cost rose from $0.67 to $0.92 — reported transparently.',
  },
];
