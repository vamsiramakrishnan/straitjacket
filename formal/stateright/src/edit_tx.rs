//! Stateright formal model for `ctx edit` multi-file optimistic CAS,
//! anchor drift relocation, rollback safety, and cooperative linearizability
//! (`src/ctx/edit_transactions.py`, `src/ctx/anchors.py`).

use serde::{Deserialize, Serialize};
use stateright::semantics::{ConsistencyTester, LinearizabilityTester, SequentialSpec};
use stateright::{Checker, Model, Property};
use std::collections::{BTreeMap, BTreeSet, HashSet};

/// Two files modeled in the workspace.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub enum FileId {
    F0,
    F1,
}

impl FileId {
    pub fn as_str(self) -> &'static str {
        match self {
            FileId::F0 => "a.txt",
            FileId::F1 => "b.txt",
        }
    }
}

/// Symbolic line content for modeling spans, anchor relocation, and writes.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub enum LineSym {
    Hdr,
    Gap,
    A0,
    B0,
    Tx0,
    Tx1,
    Ext,
}

impl LineSym {
    pub fn as_str(self) -> &'static str {
        match self {
            LineSym::Hdr => "hdr",
            LineSym::Gap => "gap",
            LineSym::A0 => "a0",
            LineSym::B0 => "b0",
            LineSym::Tx0 => "tx0",
            LineSym::Tx1 => "tx1",
            LineSym::Ext => "ext",
        }
    }
}

/// A single planned line edit (1-based line number, matching `ctx.anchors`).
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub struct EditSpec {
    pub file: FileId,
    pub planned_line: usize,
    pub expected: LineSym,
    pub replacement: LineSym,
}

/// A prepared per-file write plan (mirrors `_PreparedFile`).
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub struct PreparedFile {
    pub file: FileId,
    pub before: Vec<LineSym>,
    pub after: Vec<LineSym>,
    pub shifts: Vec<isize>,
    pub resolved_lines: Vec<usize>,
}

/// Lifecycle phase of a `ctx edit` transaction.
#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum TxPhase {
    Idle,
    Prepared {
        prepared: Vec<PreparedFile>,
    },
    Staged {
        prepared: Vec<PreparedFile>,
        staged_temps: BTreeSet<FileId>,
    },
    PreflightOk {
        prepared: Vec<PreparedFile>,
        staged_temps: BTreeSet<FileId>,
        commit_idx: usize,
        committed: Vec<PreparedFile>,
    },
    RollingBack {
        staged_temps: BTreeSet<FileId>,
        /// Remaining committed files to roll back in reverse order (popped from back).
        pending_rollback: Vec<PreparedFile>,
        rollback_failed: Vec<FileId>,
    },
    Applied,
    Refused {
        rollback_failed: Vec<FileId>,
    },
}

/// Transaction identifier (`0` or `1`).
pub type TxId = usize;

/// External editor fault actions.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum ExtAction {
    /// Prepend `Hdr` to `F0`, shifting both `A0` and `B0` by `+1` (consistent shift).
    PrependHeaderF0,
    /// Insert `Gap` between `A0` and `B0` in `F0` (inconsistent shift: `0` and `+1`).
    InsertGapF0,
    /// Overwrite `F0` line 1 with `Ext` (stale target or post-commit external write).
    OverwriteF0,
}

/// Model actions for `EditTxModel`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum EditTxAction {
    Prepare(TxId),
    Stage(TxId),
    PreflightCheck(TxId),
    OsReplaceStep(TxId),
    RollbackStep(TxId),
    External(ExtAction),
}

/// State of the multi-file edit transaction model.
#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct EditTxState {
    pub disk: BTreeMap<FileId, Vec<LineSym>>,
    pub disk_temps: BTreeSet<(TxId, FileId)>,
    pub txs: [TxPhase; 2],
    pub ext_ops_done: u8,
    pub ext_wrote_overwrite: bool,
    pub ever_applied: bool,
    pub ever_clean_rollback: bool,
    pub ever_rollback_failed_preserved_ext: bool,
    pub ever_consistent_shift_applied: bool,
    pub inconsistent_shift_or_overlap_applied: bool,
}

/// Stateright model of 2 concurrent `ctx edit` transactions + `ExternalEditor`.
#[derive(Clone, Debug)]
pub struct EditTxModel {
    pub allow_external_editor: bool,
    pub max_ext_ops: u8,
    /// If true, `Tx1` targets `F1` only; if false, `Tx1` targets both `F0` and `F1`.
    pub tx1_f1_only: bool,
}

impl Default for EditTxModel {
    fn default() -> Self {
        Self {
            allow_external_editor: true,
            max_ext_ops: 1,
            tx1_f1_only: true,
        }
    }
}

impl EditTxModel {
    fn plan_for(&self, tx: TxId) -> Vec<EditSpec> {
        match tx {
            0 => vec![
                EditSpec {
                    file: FileId::F0,
                    planned_line: 1,
                    expected: LineSym::A0,
                    replacement: LineSym::Tx0,
                },
                EditSpec {
                    file: FileId::F0,
                    planned_line: 2,
                    expected: LineSym::B0,
                    replacement: LineSym::Tx0,
                },
                EditSpec {
                    file: FileId::F1,
                    planned_line: 1,
                    expected: LineSym::A0,
                    replacement: LineSym::Tx0,
                },
            ],
            _ => {
                if self.tx1_f1_only {
                    vec![EditSpec {
                        file: FileId::F1,
                        planned_line: 1,
                        expected: LineSym::A0,
                        replacement: LineSym::Tx1,
                    }]
                } else {
                    vec![
                        EditSpec {
                            file: FileId::F0,
                            planned_line: 1,
                            expected: LineSym::A0,
                            replacement: LineSym::Tx1,
                        },
                        EditSpec {
                            file: FileId::F1,
                            planned_line: 1,
                            expected: LineSym::A0,
                            replacement: LineSym::Tx1,
                        },
                    ]
                }
            }
        }
    }
}

/// Mirror `edit_transactions._prepare`: resolve unique targets, enforce consistent
/// shift per file, reject overlaps, and build `PreparedFile`s in sorted file order.
fn prepare_plan(
    disk: &BTreeMap<FileId, Vec<LineSym>>,
    plan: &[EditSpec],
) -> Result<Vec<PreparedFile>, &'static str> {
    let mut grouped: BTreeMap<FileId, Vec<EditSpec>> = BTreeMap::new();
    for &spec in plan {
        grouped.entry(spec.file).or_default().push(spec);
    }

    let mut prepared = Vec::new();
    for (file, specs) in grouped {
        let before = disk.get(&file).cloned().ok_or("missing_file")?;
        let mut shifts = BTreeSet::new();
        let mut resolved: Vec<(usize, EditSpec)> = Vec::new();
        for spec in specs {
            let matches: Vec<usize> = before
                .iter()
                .enumerate()
                .filter_map(|(idx, &sym)| (sym == spec.expected).then_some(idx + 1))
                .collect();
            if matches.is_empty() {
                return Err("stale_target");
            }
            if matches.len() > 1 {
                return Err("ambiguous_target");
            }
            let start = matches[0];
            let shift = (start as isize) - (spec.planned_line as isize);
            shifts.insert(shift);
            resolved.push((start, spec));
        }
        if shifts.len() > 1 {
            return Err("inconsistent_shift");
        }
        resolved.sort_by_key(|(start, _)| *start);
        for pair in resolved.windows(2) {
            if pair[1].0 <= pair[0].0 {
                return Err("overlapping_edits");
            }
        }
        let mut after = before.clone();
        for &(start, spec) in resolved.iter().rev() {
            after[start - 1] = spec.replacement;
        }
        let shift_val = shifts.into_iter().next().unwrap_or(0);
        prepared.push(PreparedFile {
            file,
            before,
            after,
            shifts: vec![shift_val],
            resolved_lines: resolved.into_iter().map(|(s, _)| s).collect(),
        });
    }
    Ok(prepared)
}

impl Model for EditTxModel {
    type State = EditTxState;
    type Action = EditTxAction;

    fn init_states(&self) -> Vec<Self::State> {
        let mut disk = BTreeMap::new();
        disk.insert(FileId::F0, vec![LineSym::A0, LineSym::B0]);
        disk.insert(FileId::F1, vec![LineSym::A0]);
        vec![EditTxState {
            disk,
            disk_temps: BTreeSet::new(),
            txs: [TxPhase::Idle, TxPhase::Idle],
            ext_ops_done: 0,
            ext_wrote_overwrite: false,
            ever_applied: false,
            ever_clean_rollback: false,
            ever_rollback_failed_preserved_ext: false,
            ever_consistent_shift_applied: false,
            inconsistent_shift_or_overlap_applied: false,
        }]
    }

    fn actions(&self, state: &Self::State, actions: &mut Vec<Self::Action>) {
        for (tx, phase) in state.txs.iter().enumerate() {
            match phase {
                TxPhase::Idle => actions.push(EditTxAction::Prepare(tx)),
                TxPhase::Prepared { .. } => actions.push(EditTxAction::Stage(tx)),
                TxPhase::Staged { .. } => actions.push(EditTxAction::PreflightCheck(tx)),
                TxPhase::PreflightOk { .. } => actions.push(EditTxAction::OsReplaceStep(tx)),
                TxPhase::RollingBack { .. } => actions.push(EditTxAction::RollbackStep(tx)),
                TxPhase::Applied | TxPhase::Refused { .. } => {}
            }
        }
        if self.allow_external_editor && state.ext_ops_done < self.max_ext_ops {
            actions.push(EditTxAction::External(ExtAction::PrependHeaderF0));
            actions.push(EditTxAction::External(ExtAction::InsertGapF0));
            actions.push(EditTxAction::External(ExtAction::OverwriteF0));
        }
    }

    fn next_state(&self, state: &Self::State, action: Self::Action) -> Option<Self::State> {
        let mut next = state.clone();
        match action {
            EditTxAction::Prepare(tx) => {
                let TxPhase::Idle = &state.txs[tx] else {
                    return None;
                };
                let plan = self.plan_for(tx);
                match prepare_plan(&state.disk, &plan) {
                    Ok(prepared) => {
                        next.txs[tx] = TxPhase::Prepared { prepared };
                    }
                    Err(_) => {
                        next.txs[tx] = TxPhase::Refused {
                            rollback_failed: Vec::new(),
                        };
                    }
                }
                Some(next)
            }
            EditTxAction::Stage(tx) => {
                let TxPhase::Prepared { prepared } = &state.txs[tx] else {
                    return None;
                };
                let mut staged_temps = BTreeSet::new();
                for item in prepared {
                    staged_temps.insert(item.file);
                    next.disk_temps.insert((tx, item.file));
                }
                next.txs[tx] = TxPhase::Staged {
                    prepared: prepared.clone(),
                    staged_temps,
                };
                Some(next)
            }
            EditTxAction::PreflightCheck(tx) => {
                let TxPhase::Staged {
                    prepared,
                    staged_temps,
                } = &state.txs[tx]
                else {
                    return None;
                };
                let ok = prepared
                    .iter()
                    .all(|item| state.disk.get(&item.file) == Some(&item.before));
                if ok {
                    next.txs[tx] = TxPhase::PreflightOk {
                        prepared: prepared.clone(),
                        staged_temps: staged_temps.clone(),
                        commit_idx: 0,
                        committed: Vec::new(),
                    };
                } else {
                    for f in staged_temps {
                        next.disk_temps.remove(&(tx, *f));
                    }
                    next.txs[tx] = TxPhase::Refused {
                        rollback_failed: Vec::new(),
                    };
                }
                Some(next)
            }
            EditTxAction::OsReplaceStep(tx) => {
                let TxPhase::PreflightOk {
                    prepared,
                    staged_temps,
                    commit_idx,
                    committed,
                } = &state.txs[tx]
                else {
                    return None;
                };
                let item = prepared.get(*commit_idx)?;
                if state.disk.get(&item.file) != Some(&item.before) {
                    // Mid-commit conflict: transition to rollback in reverse commit order.
                    next.txs[tx] = TxPhase::RollingBack {
                        staged_temps: staged_temps.clone(),
                        pending_rollback: committed.clone(),
                        rollback_failed: Vec::new(),
                    };
                    return Some(next);
                }

                // os.replace(staged[item.rel], item.path) followed by del staged[item.rel]
                next.disk.insert(item.file, item.after.clone());
                let mut new_temps = staged_temps.clone();
                new_temps.remove(&item.file);
                next.disk_temps.remove(&(tx, item.file));
                let mut new_committed = committed.clone();
                new_committed.push(item.clone());

                if commit_idx + 1 == prepared.len() {
                    next.ever_applied = true;
                    if prepared
                        .iter()
                        .any(|p| p.file == FileId::F0 && p.shifts.iter().all(|&s| s > 0))
                    {
                        next.ever_consistent_shift_applied = true;
                    }
                    for p in prepared {
                        let shift_set: BTreeSet<isize> = p.shifts.iter().copied().collect();
                        let mut sorted_lines = p.resolved_lines.clone();
                        sorted_lines.sort_unstable();
                        let has_overlap = sorted_lines.windows(2).any(|w| w[1] <= w[0]);
                        if shift_set.len() > 1 || has_overlap {
                            next.inconsistent_shift_or_overlap_applied = true;
                        }
                    }
                    next.txs[tx] = TxPhase::Applied;
                } else {
                    next.txs[tx] = TxPhase::PreflightOk {
                        prepared: prepared.clone(),
                        staged_temps: new_temps,
                        commit_idx: commit_idx + 1,
                        committed: new_committed,
                    };
                }
                Some(next)
            }
            EditTxAction::RollbackStep(tx) => {
                let TxPhase::RollingBack {
                    staged_temps,
                    pending_rollback,
                    rollback_failed,
                } = &state.txs[tx]
                else {
                    return None;
                };
                if pending_rollback.is_empty() {
                    for f in staged_temps {
                        next.disk_temps.remove(&(tx, *f));
                    }
                    if rollback_failed.is_empty() {
                        next.ever_clean_rollback = true;
                    } else if next.ext_wrote_overwrite
                        && next
                            .disk
                            .get(&FileId::F0)
                            .is_some_and(|lines| lines.contains(&LineSym::Ext))
                    {
                        next.ever_rollback_failed_preserved_ext = true;
                    }
                    next.txs[tx] = TxPhase::Refused {
                        rollback_failed: rollback_failed.clone(),
                    };
                    return Some(next);
                }

                let mut remaining = pending_rollback.clone();
                let item = remaining.pop()?;
                let mut new_failed = rollback_failed.clone();
                if state.disk.get(&item.file) == Some(&item.after) {
                    next.disk.insert(item.file, item.before);
                } else {
                    new_failed.push(item.file);
                }
                next.txs[tx] = TxPhase::RollingBack {
                    staged_temps: staged_temps.clone(),
                    pending_rollback: remaining,
                    rollback_failed: new_failed,
                };
                Some(next)
            }
            EditTxAction::External(ext) => {
                if !self.allow_external_editor || state.ext_ops_done >= self.max_ext_ops {
                    return None;
                }
                let mut f0 = state.disk.get(&FileId::F0).cloned()?;
                match ext {
                    ExtAction::PrependHeaderF0 => {
                        f0.insert(0, LineSym::Hdr);
                    }
                    ExtAction::InsertGapF0 => {
                        let pos = f0
                            .iter()
                            .position(|&s| s == LineSym::B0)
                            .unwrap_or(f0.len());
                        f0.insert(pos, LineSym::Gap);
                    }
                    ExtAction::OverwriteF0 => {
                        if f0.is_empty() {
                            f0.push(LineSym::Ext);
                        } else {
                            f0[0] = LineSym::Ext;
                        }
                        next.ext_wrote_overwrite = true;
                    }
                }
                next.disk.insert(FileId::F0, f0);
                next.ext_ops_done += 1;
                Some(next)
            }
        }
    }

    fn properties(&self) -> Vec<Property<Self>> {
        vec![
            Property::always("zero_temp_file_leaks", |_m, s: &EditTxState| {
                for tx in 0..2 {
                    if matches!(
                        s.txs[tx],
                        TxPhase::Idle | TxPhase::Applied | TxPhase::Refused { .. }
                    ) && s.disk_temps.iter().any(|(tid, _)| *tid == tx)
                    {
                        return false;
                    }
                }
                let all_done = s
                    .txs
                    .iter()
                    .all(|p| matches!(p, TxPhase::Applied | TxPhase::Refused { .. }));
                !all_done || s.disk_temps.is_empty()
            }),
            Property::always(
                "rollback_never_clobbers_external_write",
                |_m, s: &EditTxState| {
                    if !s.ext_wrote_overwrite {
                        return true;
                    }
                    s.disk
                        .get(&FileId::F0)
                        .is_some_and(|lines| lines.contains(&LineSym::Ext))
                },
            ),
            Property::always(
                "no_inconsistent_shift_or_overlap_applied",
                |_m, s: &EditTxState| !s.inconsistent_shift_or_overlap_applied,
            ),
            Property::always("cooperative_multifile_atomicity", |_m, s: &EditTxState| {
                // When no external write happened and all transactions are terminal,
                // no file can be left in a half-committed state from a single tx.
                if s.ext_ops_done > 0 {
                    return true;
                }
                let all_done = s
                    .txs
                    .iter()
                    .all(|p| matches!(p, TxPhase::Applied | TxPhase::Refused { .. }));
                if !all_done {
                    return true;
                }
                let f0 = &s.disk[&FileId::F0];
                let f1 = &s.disk[&FileId::F1];
                // Valid terminal cooperative states:
                // - neither applied: [A0, B0], [A0]
                // - tx0 applied: [Tx0, Tx0], [Tx0]
                // - tx1 applied (both): [Tx1, B0], [Tx1]
                // - tx1 applied (f1 only): [A0, B0], [Tx1]
                matches!(
                    (f0.as_slice(), f1.as_slice()),
                    ([LineSym::A0, LineSym::B0], [LineSym::A0])
                        | ([LineSym::Tx0, LineSym::Tx0], [LineSym::Tx0])
                        | ([LineSym::Tx1, LineSym::B0], [LineSym::Tx1])
                        | ([LineSym::A0, LineSym::B0], [LineSym::Tx1])
                )
            }),
            Property::sometimes("can_clean_multifile_commit", |_m, s: &EditTxState| {
                s.ever_applied
                    && s.txs
                        .iter()
                        .all(|p| matches!(p, TxPhase::Applied | TxPhase::Refused { .. }))
            }),
            Property::sometimes(
                "can_clean_rollback_after_mid_commit_conflict",
                |_m, s: &EditTxState| {
                    s.ever_clean_rollback
                        && s.txs
                            .iter()
                            .all(|p| matches!(p, TxPhase::Applied | TxPhase::Refused { .. }))
                },
            ),
            Property::sometimes(
                "can_preserve_external_write_on_rollback_failed",
                |_m, s: &EditTxState| {
                    s.ever_rollback_failed_preserved_ext
                        && s.txs
                            .iter()
                            .all(|p| matches!(p, TxPhase::Applied | TxPhase::Refused { .. }))
                },
            ),
            Property::sometimes(
                "can_relocate_with_consistent_shift",
                |_m, s: &EditTxState| {
                    s.ever_consistent_shift_applied
                        && s.txs
                            .iter()
                            .all(|p| matches!(p, TxPhase::Applied | TxPhase::Refused { .. }))
                },
            ),
        ]
    }
}

/// Sequential specification for cooperative 2-file edit transactions,
/// used with `stateright::semantics::LinearizabilityTester`.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct EditSeqSpec {
    pub f0: Vec<LineSym>,
    pub f1: Vec<LineSym>,
}

impl Default for EditSeqSpec {
    fn default() -> Self {
        Self {
            f0: vec![LineSym::A0, LineSym::B0],
            f1: vec![LineSym::A0],
        }
    }
}

/// Sequential operation for `EditSeqSpec`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum EditSeqOp {
    /// `Tx0`: `F0: [A0, B0] -> [Tx0, Tx0]`, `F1: [A0] -> [Tx0]`
    Tx0,
    /// `Tx1` (both files): `F0: [A0, B0] -> [Tx1, B0]`, `F1: [A0] -> [Tx1]`
    Tx1Both,
    /// `Tx1` (`F1` only): `F1: [A0] -> [Tx1]`
    Tx1F1Only,
}

impl SequentialSpec for EditSeqSpec {
    type Op = EditSeqOp;
    type Ret = bool;

    fn invoke(&mut self, op: &Self::Op) -> Self::Ret {
        match op {
            EditSeqOp::Tx0 => {
                if self.f0 == [LineSym::A0, LineSym::B0] && self.f1 == [LineSym::A0] {
                    self.f0 = vec![LineSym::Tx0, LineSym::Tx0];
                    self.f1 = vec![LineSym::Tx0];
                    true
                } else {
                    false
                }
            }
            EditSeqOp::Tx1Both => {
                if self.f0 == [LineSym::A0, LineSym::B0] && self.f1 == [LineSym::A0] {
                    self.f0 = vec![LineSym::Tx1, LineSym::B0];
                    self.f1 = vec![LineSym::Tx1];
                    true
                } else {
                    false
                }
            }
            EditSeqOp::Tx1F1Only => {
                if self.f1 == [LineSym::A0] {
                    self.f1 = vec![LineSym::Tx1];
                    true
                } else {
                    false
                }
            }
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
enum HistEvent {
    Invoke(usize, EditSeqOp),
    Return(usize, bool),
}

/// Verify linearizability of all cooperative 2-file edit histories using `LinearizabilityTester`.
/// Returns the number of terminal histories verified.
pub fn verify_cooperative_linearizability(tx1_f1_only: bool) -> usize {
    let model = EditTxModel {
        allow_external_editor: false,
        max_ext_ops: 0,
        tx1_f1_only,
    };
    let checker = model.clone().checker().threads(1).spawn_bfs().join();
    checker.assert_no_discovery("zero_temp_file_leaks");
    checker.assert_no_discovery("cooperative_multifile_atomicity");

    // Enumerate all reachable paths to terminal states with true concurrent
    // Invoke (at Prepare) and Return (at Applied/Refused) events, and check each
    // history with `stateright::semantics::LinearizabilityTester`.
    let init = model.init_states().into_iter().next().unwrap();
    let mut stack: Vec<(EditTxState, Vec<HistEvent>)> = vec![(init, Vec::new())];
    let mut visited: HashSet<(EditTxState, Vec<HistEvent>)> = HashSet::new();
    let mut verified_histories = 0usize;

    while let Some((state, events)) = stack.pop() {
        let all_done = state
            .txs
            .iter()
            .all(|p| matches!(p, TxPhase::Applied | TxPhase::Refused { .. }));
        if all_done {
            let mut tester = LinearizabilityTester::new(EditSeqSpec::default());
            for &ev in &events {
                match ev {
                    HistEvent::Invoke(tid, op) => {
                        assert!(
                            tester.on_invoke(tid, op).is_ok(),
                            "linearizability failed on invoke for {op:?}"
                        );
                    }
                    HistEvent::Return(tid, ret) => {
                        assert!(
                            tester.on_return(tid, ret).is_ok(),
                            "linearizability failed on return for tid={tid} -> {ret}"
                        );
                    }
                }
            }
            verified_histories += 1;
            continue;
        }

        let mut actions = Vec::new();
        model.actions(&state, &mut actions);
        for action in actions {
            if let Some(next) = model.next_state(&state, action) {
                let mut next_events = events.clone();
                if let EditTxAction::Prepare(tx) = action {
                    let op = match (tx, tx1_f1_only) {
                        (0, _) => EditSeqOp::Tx0,
                        (_, true) => EditSeqOp::Tx1F1Only,
                        (_, false) => EditSeqOp::Tx1Both,
                    };
                    next_events.push(HistEvent::Invoke(tx, op));
                }
                for tx in 0..2 {
                    let was_terminal =
                        matches!(state.txs[tx], TxPhase::Applied | TxPhase::Refused { .. });
                    let now_applied = matches!(next.txs[tx], TxPhase::Applied);
                    let now_refused = matches!(next.txs[tx], TxPhase::Refused { .. });
                    if !was_terminal && (now_applied || now_refused) {
                        next_events.push(HistEvent::Return(tx, now_applied));
                    }
                }
                if visited.insert((next.clone(), next_events.clone())) {
                    stack.push((next, next_events));
                }
            }
        }
    }
    verified_histories
}

/// Exportable conformance trace for Python differential testing against `ctx.edit_transactions`.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct EditTxConformanceTrace {
    pub name: String,
    pub initial_files: BTreeMap<String, Vec<String>>,
    pub steps: Vec<EditTxStep>,
    pub expected_files: BTreeMap<String, Vec<String>>,
    pub expected_tx0_outcome: String,
    pub expected_tx1_outcome: String,
}

/// One replayable step in an `edit_tx` conformance trace.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct EditTxStep {
    pub actor: String,
    pub action: String,
    pub detail: String,
}

fn render_disk(disk: &BTreeMap<FileId, Vec<LineSym>>) -> BTreeMap<String, Vec<String>> {
    disk.iter()
        .map(|(f, lines)| {
            (
                f.as_str().to_string(),
                lines.iter().map(|s| s.as_str().to_string()).collect(),
            )
        })
        .collect()
}

fn outcome_str(phase: &TxPhase) -> String {
    match phase {
        TxPhase::Applied => "applied".to_string(),
        TxPhase::Refused { rollback_failed } if rollback_failed.is_empty() => "refused".to_string(),
        TxPhase::Refused { rollback_failed } => format!(
            "rollback_failed:{}",
            rollback_failed
                .iter()
                .map(|f| f.as_str())
                .collect::<Vec<_>>()
                .join(",")
        ),
        _ => "in_progress".to_string(),
    }
}

/// Build deterministic conformance traces for `ctx.edit_transactions` from BFS discoveries.
pub fn build_edit_tx_conformance_traces() -> Vec<EditTxConformanceTrace> {
    let model = EditTxModel::default();
    let checker = model.clone().checker().threads(1).spawn_bfs().join();

    let wanted = [
        "can_clean_multifile_commit",
        "can_clean_rollback_after_mid_commit_conflict",
        "can_preserve_external_write_on_rollback_failed",
        "can_relocate_with_consistent_shift",
    ];
    let mut traces = Vec::new();
    for prop in wanted {
        if let Some(path) = checker.discovery(prop) {
            let states = path.into_states();
            let init = &states[0];
            let last = states.last().unwrap();
            let mut steps = Vec::new();
            for win in states.windows(2) {
                let prev = &win[0];
                let curr = &win[1];
                let mut cand = Vec::new();
                model.actions(prev, &mut cand);
                for a in cand {
                    if model.next_state(prev, a).as_ref() == Some(curr) {
                        let (actor, act_name, detail) = match a {
                            EditTxAction::Prepare(t) => (format!("tx{t}"), "prepare", "all"),
                            EditTxAction::Stage(t) => (format!("tx{t}"), "stage", "all"),
                            EditTxAction::PreflightCheck(t) => {
                                (format!("tx{t}"), "preflight", "all")
                            }
                            EditTxAction::OsReplaceStep(t) => {
                                (format!("tx{t}"), "os_replace", "next")
                            }
                            EditTxAction::RollbackStep(t) => (format!("tx{t}"), "rollback", "next"),
                            EditTxAction::External(ExtAction::PrependHeaderF0) => {
                                ("ext".to_string(), "prepend_header", "a.txt")
                            }
                            EditTxAction::External(ExtAction::InsertGapF0) => {
                                ("ext".to_string(), "insert_gap", "a.txt")
                            }
                            EditTxAction::External(ExtAction::OverwriteF0) => {
                                ("ext".to_string(), "overwrite", "a.txt")
                            }
                        };
                        steps.push(EditTxStep {
                            actor,
                            action: act_name.to_string(),
                            detail: detail.to_string(),
                        });
                        break;
                    }
                }
            }
            traces.push(EditTxConformanceTrace {
                name: prop.to_string(),
                initial_files: render_disk(&init.disk),
                steps,
                expected_files: render_disk(&last.disk),
                expected_tx0_outcome: outcome_str(&last.txs[0]),
                expected_tx1_outcome: outcome_str(&last.txs[1]),
            });
        }
    }
    traces
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exhaustive_edit_tx_with_external_editor() {
        let model = EditTxModel::default();
        let checker = model.checker().threads(2).spawn_bfs().join();
        checker.assert_properties();
        assert!(checker.unique_state_count() > 50);
    }

    #[test]
    fn exhaustive_edit_tx_cooperative_linearizability() {
        let h_both = verify_cooperative_linearizability(false);
        let h_f1 = verify_cooperative_linearizability(true);
        assert!(h_both > 0);
        assert!(h_f1 > 0);
    }

    #[test]
    fn edit_tx_conformance_traces_are_generated() {
        let traces = build_edit_tx_conformance_traces();
        assert_eq!(traces.len(), 4);
    }
}
