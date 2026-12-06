//! Stateright formal model for `straitjacket` `ctx.route/v1` DAG orchestration,
//! `TaskLedger` fold, budget reservations, steward recovery, and wave merge rollback.

use serde::{Deserialize, Serialize};
use stateright::{Checker, Model, Property};
use std::collections::{BTreeMap, BTreeSet};

pub mod edit_tx;
pub mod relay;

pub const TASK_SCHEMA: &str = "ctx.task/v1";
pub const CLAIM_SCHEMA: &str = "ctx.claim/v1";
pub const HANDBACK_SCHEMA: &str = "ctx.handback/v1";
pub const STEWARD_SCHEMA: &str = "ctx.steward/v1";

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub enum NodeId {
    A,
    B,
    C,
    R,
}

impl NodeId {
    pub fn as_str(self) -> &'static str {
        match self {
            NodeId::A => "A",
            NodeId::B => "B",
            NodeId::C => "C",
            NodeId::R => "R",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub enum ModelTier {
    Economy,
    Frontier,
}

impl ModelTier {
    pub fn as_str(self) -> &'static str {
        match self {
            ModelTier::Economy => "economy",
            ModelTier::Frontier => "frontier",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub enum HandbackReason {
    Done,
    Failed,
    PrewalkHandoff,
    OverBudget,
}

impl HandbackReason {
    pub fn as_str(self) -> &'static str {
        match self {
            HandbackReason::Done => "done",
            HandbackReason::Failed => "failed",
            HandbackReason::PrewalkHandoff => "prewalk_handoff",
            HandbackReason::OverBudget => "over_budget",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub enum StewardAction {
    RetrySame,
    Escalate,
    HandoffCheap,
    Replan,
    StopBudget,
    StopBlocked,
}

impl StewardAction {
    pub fn as_str(self) -> &'static str {
        match self {
            StewardAction::RetrySame => "retry_same",
            StewardAction::Escalate => "escalate",
            StewardAction::HandoffCheap => "handoff_cheap",
            StewardAction::Replan => "replan",
            StewardAction::StopBudget => "stop_budget",
            StewardAction::StopBlocked => "stop_blocked",
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct NodeSpec {
    pub id: NodeId,
    pub deps: Vec<NodeId>,
    pub target: &'static str,
    pub est_cost_cents: i32,
    pub initial_tier: ModelTier,
}

#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum LedgerRow {
    Task {
        nodes: Vec<NodeId>,
        budget_cents: i32,
        is_replan: bool,
    },
    Claim {
        node: NodeId,
        attempt: u8,
        tier: ModelTier,
        expected_cost_cents: i32,
    },
    Handback {
        node: NodeId,
        attempt: u8,
        reason: HandbackReason,
        cost_cents: Option<i32>,
    },
    Steward {
        node: NodeId,
        attempt: u8,
        on_reason: HandbackReason,
        action: StewardAction,
        budget_remaining_cents: i32,
    },
}

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct FoldedNode {
    pub attempts: u8,
    pub last_claim_attempt: u8,
    pub last_claim_cost_cents: i32,
    pub last_handback_attempt: u8,
    pub last_handback_reason: Option<HandbackReason>,
    pub spent_cents: i32,
    pub cost_complete: bool,
}

impl FoldedNode {
    fn new() -> Self {
        Self {
            attempts: 0,
            last_claim_attempt: 0,
            last_claim_cost_cents: 0,
            last_handback_attempt: 0,
            last_handback_reason: None,
            spent_cents: 0,
            cost_complete: true,
        }
    }

    pub fn done(&self) -> bool {
        self.last_handback_reason == Some(HandbackReason::Done)
    }

    pub fn open_claim_reserved_cents(&self) -> i32 {
        if self.last_claim_attempt > self.last_handback_attempt {
            self.last_claim_cost_cents
        } else {
            0
        }
    }

    pub fn status(&self) -> &'static str {
        if self.done() {
            "ok"
        } else if self.last_handback_reason.is_some() {
            "failed"
        } else if self.last_claim_attempt > 0 {
            "claimed"
        } else {
            "pending"
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct FoldedTaskState {
    pub budget_cents: i32,
    pub nodes: BTreeMap<NodeId, FoldedNode>,
    pub task_row_count: usize,
}

impl FoldedTaskState {
    pub fn spent_cents(&self) -> i32 {
        self.nodes.values().map(|n| n.spent_cents).sum()
    }

    pub fn reserved_cents(&self) -> i32 {
        self.nodes
            .values()
            .map(|n| n.open_claim_reserved_cents())
            .sum()
    }

    pub fn remaining_cents(&self) -> i32 {
        if self.budget_cents <= 0 {
            i32::MAX
        } else {
            self.budget_cents - self.spent_cents() - self.reserved_cents()
        }
    }
}

/// Pure fold mirroring `ctx.taskledger.task_state(rows)`.
pub fn fold_ledger(rows: &[LedgerRow]) -> FoldedTaskState {
    let mut state = FoldedTaskState {
        budget_cents: 0,
        nodes: BTreeMap::new(),
        task_row_count: 0,
    };
    for r in rows {
        match r {
            LedgerRow::Task {
                nodes,
                budget_cents,
                ..
            } => {
                if state.task_row_count == 0 {
                    state.budget_cents = *budget_cents;
                }
                state.task_row_count += 1;
                for &nid in nodes {
                    state.nodes.entry(nid).or_insert_with(FoldedNode::new);
                }
            }
            LedgerRow::Claim {
                node,
                attempt,
                expected_cost_cents,
                ..
            } => {
                let entry = state.nodes.entry(*node).or_insert_with(FoldedNode::new);
                entry.attempts = entry.attempts.max(*attempt);
                entry.last_claim_attempt = *attempt;
                entry.last_claim_cost_cents = *expected_cost_cents;
            }
            LedgerRow::Handback {
                node,
                attempt,
                reason,
                cost_cents,
            } => {
                let entry = state.nodes.entry(*node).or_insert_with(FoldedNode::new);
                entry.last_handback_attempt = *attempt;
                entry.last_handback_reason = Some(*reason);
                match cost_cents {
                    None => entry.cost_complete = false,
                    Some(c) => entry.spent_cents += *c,
                }
            }
            LedgerRow::Steward { .. } => {}
        }
    }
    state
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum RunStatus {
    Pending,
    Ok,
    Failed,
    Skipped,
}

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct InFlightAttempt {
    pub attempt: u8,
    pub tier: ModelTier,
    pub est_cost_cents: i32,
    pub prewalk_armed: bool,
    pub claimed: bool,
    pub completed: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub enum Phase {
    SelectWave,
    RunningWave,
    WaveMerge,
    Crashed,
    Finished,
}

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct RouteState {
    pub ledger: Vec<LedgerRow>,
    pub node_status: BTreeMap<NodeId, RunStatus>,
    pub active_nodes: Vec<NodeId>,
    pub in_flight: BTreeMap<NodeId, InFlightAttempt>,
    pub wave_done_isolated: BTreeSet<NodeId>,
    pub wave_workers: u8,
    pub wave_parallel_worktrees: bool,
    pub waves_run: u8,
    pub replans_done: u8,
    pub replan_added: bool,
    pub crashed_once: bool,
    pub ever_resumed: bool,
    pub ever_merge_conflict: bool,
    pub ever_prewalk_handoff: bool,
    pub ever_replan: bool,
    pub phase: Phase,
}

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub enum RouteAction {
    SelectWave,
    ClaimNode(NodeId),
    FinishAttempt {
        node: NodeId,
        reason: HandbackReason,
        actual_cost_cents: i32,
    },
    StewardRetryOrEscalate {
        node: NodeId,
        escalate: bool,
    },
    WaveMerge {
        conflict_node: Option<NodeId>,
    },
    TriggerReplan,
    FinishRoute,
    Crash,
    Resume,
}

#[derive(Clone, Debug)]
pub struct RouteOrchestratorModel {
    pub budget_cents: i32,
    pub max_attempts: u8,
    pub max_waves: u8,
    pub max_replans: u8,
    pub isolated_worktrees: bool,
    pub allow_crash_resume: bool,
    pub allow_prewalk: bool,
    pub allow_merge_conflict: bool,
    pub allow_replan: bool,
}

impl Default for RouteOrchestratorModel {
    fn default() -> Self {
        Self {
            budget_cents: 35,
            max_attempts: 2,
            max_waves: 4,
            max_replans: 1,
            isolated_worktrees: true,
            allow_crash_resume: true,
            allow_prewalk: true,
            allow_merge_conflict: true,
            allow_replan: true,
        }
    }
}

impl RouteOrchestratorModel {
    pub fn specs(&self, include_replan: bool) -> Vec<NodeSpec> {
        let mut out = vec![
            NodeSpec {
                id: NodeId::A,
                deps: vec![],
                target: "f1",
                est_cost_cents: 10,
                initial_tier: ModelTier::Frontier,
            },
            NodeSpec {
                id: NodeId::B,
                deps: vec![NodeId::A],
                target: "f2",
                est_cost_cents: 10,
                initial_tier: ModelTier::Economy,
            },
            NodeSpec {
                id: NodeId::C,
                deps: vec![],
                target: "f1", // overlaps with A!
                est_cost_cents: 10,
                initial_tier: ModelTier::Economy,
            },
        ];
        if include_replan {
            out.push(NodeSpec {
                id: NodeId::R,
                deps: vec![],
                target: "f3",
                est_cost_cents: 10,
                initial_tier: ModelTier::Economy,
            });
        }
        out
    }

    fn spec_for(&self, id: NodeId) -> NodeSpec {
        self.specs(true)
            .into_iter()
            .find(|s| s.id == id)
            .expect("known node id")
    }

    fn cheap_cost_cents(&self) -> i32 {
        5
    }

    fn escalated_cost_cents(&self, est: i32) -> i32 {
        est + 5
    }
}

impl Model for RouteOrchestratorModel {
    type State = RouteState;
    type Action = RouteAction;

    fn init_states(&self) -> Vec<Self::State> {
        let initial_nodes = vec![NodeId::A, NodeId::B, NodeId::C];
        let mut node_status = BTreeMap::new();
        for &nid in &initial_nodes {
            node_status.insert(nid, RunStatus::Pending);
        }
        let ledger = vec![LedgerRow::Task {
            nodes: initial_nodes,
            budget_cents: self.budget_cents,
            is_replan: false,
        }];
        vec![RouteState {
            ledger,
            node_status,
            active_nodes: Vec::new(),
            in_flight: BTreeMap::new(),
            wave_done_isolated: BTreeSet::new(),
            wave_workers: 0,
            wave_parallel_worktrees: false,
            waves_run: 0,
            replans_done: 0,
            replan_added: false,
            crashed_once: false,
            ever_resumed: false,
            ever_merge_conflict: false,
            ever_prewalk_handoff: false,
            ever_replan: false,
            phase: Phase::SelectWave,
        }]
    }

    fn actions(&self, state: &Self::State, actions: &mut Vec<Self::Action>) {
        match state.phase {
            Phase::Finished => {}
            Phase::Crashed => {
                actions.push(RouteAction::Resume);
            }
            Phase::SelectWave => {
                if self.allow_crash_resume && !state.crashed_once && !state.ledger.is_empty() {
                    actions.push(RouteAction::Crash);
                }
                if state.waves_run >= self.max_waves {
                    actions.push(RouteAction::FinishRoute);
                    return;
                }
                let specs = self.specs(state.replan_added);
                let mut ready = Vec::new();
                let mut any_failed = false;
                for spec in &specs {
                    let st = state.node_status.get(&spec.id).copied();
                    if st == Some(RunStatus::Failed) {
                        any_failed = true;
                    }
                    if st == Some(RunStatus::Pending) {
                        let dep_failed = spec.deps.iter().any(|d| {
                            matches!(
                                state.node_status.get(d),
                                Some(RunStatus::Failed | RunStatus::Skipped)
                            )
                        });
                        let deps_ok = spec
                            .deps
                            .iter()
                            .all(|d| state.node_status.get(d) == Some(&RunStatus::Ok));
                        if !dep_failed && deps_ok {
                            ready.push(spec.id);
                        }
                    }
                }
                if ready.is_empty() {
                    if self.allow_replan
                        && any_failed
                        && state.replans_done < self.max_replans
                        && !state.replan_added
                    {
                        actions.push(RouteAction::TriggerReplan);
                    } else {
                        actions.push(RouteAction::FinishRoute);
                    }
                } else {
                    actions.push(RouteAction::SelectWave);
                }
            }
            Phase::RunningWave => {
                if self.allow_crash_resume && !state.crashed_once {
                    actions.push(RouteAction::Crash);
                }
                // Any active node that hasn't claimed yet can claim;
                // any claimed node that hasn't completed can finish its attempt.
                let mut any_pending_in_wave = false;
                for &nid in &state.active_nodes {
                    if let Some(flight) = state.in_flight.get(&nid) {
                        if !flight.claimed {
                            any_pending_in_wave = true;
                            actions.push(RouteAction::ClaimNode(nid));
                        } else if !flight.completed {
                            any_pending_in_wave = true;
                            actions.push(RouteAction::FinishAttempt {
                                node: nid,
                                reason: HandbackReason::Done,
                                actual_cost_cents: flight.est_cost_cents,
                            });
                            actions.push(RouteAction::FinishAttempt {
                                node: nid,
                                reason: HandbackReason::Failed,
                                actual_cost_cents: flight.est_cost_cents,
                            });
                            if self.allow_prewalk && flight.prewalk_eligible_marker() {
                                actions.push(RouteAction::FinishAttempt {
                                    node: nid,
                                    reason: HandbackReason::PrewalkHandoff,
                                    actual_cost_cents: flight.est_cost_cents,
                                });
                            }
                        }
                    }
                }
                if !any_pending_in_wave {
                    actions.push(RouteAction::WaveMerge {
                        conflict_node: None,
                    });
                    if self.allow_merge_conflict && state.wave_done_isolated.len() >= 2 {
                        for &nid in &state.wave_done_isolated {
                            actions.push(RouteAction::WaveMerge {
                                conflict_node: Some(nid),
                            });
                        }
                    }
                }
            }
            Phase::WaveMerge => {
                actions.push(RouteAction::WaveMerge {
                    conflict_node: None,
                });
            }
        }
    }

    fn next_state(&self, state: &Self::State, action: Self::Action) -> Option<Self::State> {
        let mut next = state.clone();
        match action {
            RouteAction::Crash => {
                next.crashed_once = true;
                next.active_nodes.clear();
                next.in_flight.clear();
                next.wave_done_isolated.clear();
                next.phase = Phase::Crashed;
                Some(next)
            }
            RouteAction::Resume => {
                // Mirror `run_route(..., resume=True)` L1692-1710:
                // fold the ledger, mark `done` nodes as Ok, everything else Pending.
                let folded = fold_ledger(&next.ledger);
                let mut rebuilt = BTreeMap::new();
                for (&nid, fnode) in &folded.nodes {
                    if fnode.done() {
                        rebuilt.insert(nid, RunStatus::Ok);
                    } else {
                        rebuilt.insert(nid, RunStatus::Pending);
                    }
                }
                next.node_status = rebuilt;
                next.ever_resumed = true;
                next.phase = Phase::SelectWave;
                Some(next)
            }
            RouteAction::TriggerReplan => {
                next.replans_done += 1;
                next.replan_added = true;
                next.ever_replan = true;
                next.node_status.insert(NodeId::R, RunStatus::Pending);
                next.ledger.push(LedgerRow::Task {
                    nodes: vec![NodeId::R],
                    budget_cents: self.budget_cents,
                    is_replan: true,
                });
                next.phase = Phase::SelectWave;
                Some(next)
            }
            RouteAction::FinishRoute => {
                for st in next.node_status.values_mut() {
                    if *st == RunStatus::Pending {
                        *st = RunStatus::Skipped;
                    }
                }
                next.phase = Phase::Finished;
                Some(next)
            }
            RouteAction::SelectWave => {
                let specs = self.specs(next.replan_added);
                // Mark nodes with failed/skipped deps as skipped (L2068-2075)
                for spec in &specs {
                    if next.node_status.get(&spec.id) == Some(&RunStatus::Pending)
                        && spec.deps.iter().any(|d| {
                            matches!(
                                next.node_status.get(d),
                                Some(RunStatus::Failed | RunStatus::Skipped)
                            )
                        })
                    {
                        next.node_status.insert(spec.id, RunStatus::Skipped);
                    }
                }
                let mut ready = Vec::new();
                for spec in &specs {
                    if next.node_status.get(&spec.id) == Some(&RunStatus::Pending)
                        && spec
                            .deps
                            .iter()
                            .all(|d| next.node_status.get(d) == Some(&RunStatus::Ok))
                    {
                        ready.push(spec.id);
                    }
                }
                if ready.is_empty() {
                    return None;
                }
                // `_select_wave` target overlap check (L1580-1623):
                // If >1 ready mutation has overlapping targets ("f1"),
                // shared workspace serializes (workers=1); isolated_worktrees allows parallel.
                let mut target_counts: BTreeMap<&str, usize> = BTreeMap::new();
                for &nid in &ready {
                    let sp = self.spec_for(nid);
                    *target_counts.entry(sp.target).or_insert(0) += 1;
                }
                let overlap = target_counts.values().any(|&c| c > 1);
                let (selected, workers, parallel_wt) = if overlap && !self.isolated_worktrees {
                    // `mutation_serial/serial_workspace`: keep frontier, 1 worker at a time
                    // (model executes one node in this wave or serializes; we pick first ready for 1-worker slot)
                    (vec![ready[0]], 1u8, false)
                } else {
                    let wt = self.isolated_worktrees && ready.len() > 1;
                    let w = ready.len().min(4) as u8;
                    (ready, w, wt)
                };

                let folded = fold_ledger(&next.ledger);
                next.active_nodes = selected.clone();
                next.in_flight.clear();
                next.wave_done_isolated.clear();
                for nid in selected {
                    let sp = self.spec_for(nid);
                    let prior_attempts = folded.nodes.get(&nid).map_or(0, |n| n.attempts);
                    let prewalk_armed = self.allow_prewalk
                        && sp.initial_tier == ModelTier::Frontier
                        && prior_attempts + 1 < self.max_attempts;
                    next.in_flight.insert(
                        nid,
                        InFlightAttempt {
                            attempt: prior_attempts,
                            tier: sp.initial_tier,
                            est_cost_cents: sp.est_cost_cents,
                            prewalk_armed,
                            claimed: false,
                            completed: false,
                        },
                    );
                }
                next.wave_workers = workers;
                next.wave_parallel_worktrees = parallel_wt;
                next.waves_run += 1;
                next.phase = Phase::RunningWave;
                Some(next)
            }
            RouteAction::ClaimNode(nid) => {
                // `_claim_or_refuse` (L1752-1770):
                // Add back node's own stale open claim from a crashed run!
                let folded = fold_ledger(&next.ledger);
                let own_reserved = folded
                    .nodes
                    .get(&nid)
                    .map_or(0, |n| n.open_claim_reserved_cents());
                let remaining = folded.remaining_cents() + own_reserved;
                let flight = next.in_flight.get_mut(&nid)?;
                let next_attempt = flight.attempt + 1;
                if next_attempt > self.max_attempts {
                    next.ledger.push(LedgerRow::Steward {
                        node: nid,
                        attempt: flight.attempt,
                        on_reason: HandbackReason::Failed,
                        action: StewardAction::StopBlocked,
                        budget_remaining_cents: remaining,
                    });
                    flight.claimed = true;
                    flight.completed = true;
                    next.node_status.insert(nid, RunStatus::Failed);
                    return Some(next);
                }
                if self.budget_cents > 0 && flight.est_cost_cents > remaining {
                    next.ledger.push(LedgerRow::Steward {
                        node: nid,
                        attempt: flight.attempt,
                        on_reason: HandbackReason::OverBudget,
                        action: StewardAction::StopBudget,
                        budget_remaining_cents: remaining,
                    });
                    flight.claimed = true;
                    flight.completed = true;
                    next.node_status.insert(nid, RunStatus::Failed);
                    return Some(next);
                }
                flight.attempt = next_attempt;
                flight.claimed = true;
                next.ledger.push(LedgerRow::Claim {
                    node: nid,
                    attempt: next_attempt,
                    tier: flight.tier,
                    expected_cost_cents: flight.est_cost_cents,
                });
                Some(next)
            }
            RouteAction::FinishAttempt {
                node,
                reason,
                actual_cost_cents,
            } => {
                let flight = next.in_flight.get_mut(&node)?;
                let attempt = flight.attempt;
                let tier = flight.tier;
                let est = flight.est_cost_cents;
                next.ledger.push(LedgerRow::Handback {
                    node,
                    attempt,
                    reason,
                    cost_cents: Some(actual_cost_cents),
                });
                if reason == HandbackReason::Done {
                    flight.completed = true;
                    next.node_status.insert(node, RunStatus::Ok);
                    if next.wave_parallel_worktrees {
                        next.wave_done_isolated.insert(node);
                    }
                    return Some(next);
                }

                let folded = fold_ledger(&next.ledger);
                let remaining = folded.remaining_cents();
                if remaining <= 0 {
                    next.ledger.push(LedgerRow::Steward {
                        node,
                        attempt,
                        on_reason: HandbackReason::OverBudget,
                        action: StewardAction::StopBudget,
                        budget_remaining_cents: remaining,
                    });
                    flight.completed = true;
                    next.node_status.insert(node, RunStatus::Failed);
                    return Some(next);
                }

                if reason == HandbackReason::PrewalkHandoff {
                    next.ever_prewalk_handoff = true;
                    let can_handoff = attempt < self.max_attempts;
                    if !can_handoff {
                        next.ledger.push(LedgerRow::Steward {
                            node,
                            attempt,
                            on_reason: HandbackReason::PrewalkHandoff,
                            action: StewardAction::StopBlocked,
                            budget_remaining_cents: remaining,
                        });
                        flight.completed = true;
                        next.node_status.insert(node, RunStatus::Failed);
                        return Some(next);
                    }
                    let cheap_est = self.cheap_cost_cents();
                    next.ledger.push(LedgerRow::Steward {
                        node,
                        attempt,
                        on_reason: HandbackReason::PrewalkHandoff,
                        action: StewardAction::HandoffCheap,
                        budget_remaining_cents: remaining,
                    });
                    if self.budget_cents > 0 && cheap_est > remaining {
                        next.ledger.push(LedgerRow::Steward {
                            node,
                            attempt,
                            on_reason: HandbackReason::OverBudget,
                            action: StewardAction::StopBudget,
                            budget_remaining_cents: remaining,
                        });
                        flight.completed = true;
                        next.node_status.insert(node, RunStatus::Failed);
                        return Some(next);
                    }
                    // Hand off to economy model on next attempt (L2003-2029)
                    let next_attempt = attempt + 1;
                    flight.attempt = next_attempt;
                    flight.tier = ModelTier::Economy;
                    flight.est_cost_cents = cheap_est;
                    flight.prewalk_armed = false;
                    next.ledger.push(LedgerRow::Claim {
                        node,
                        attempt: next_attempt,
                        tier: ModelTier::Economy,
                        expected_cost_cents: cheap_est,
                    });
                    return Some(next);
                }

                // Failed -> steward::decide (L2031-2053)
                if attempt < self.max_attempts {
                    if tier == ModelTier::Economy
                        && self.budget_cents > 0
                        && self.escalated_cost_cents(est) <= remaining
                    {
                        let esc_est = self.escalated_cost_cents(est);
                        next.ledger.push(LedgerRow::Steward {
                            node,
                            attempt,
                            on_reason: reason,
                            action: StewardAction::Escalate,
                            budget_remaining_cents: remaining,
                        });
                        let next_attempt = attempt + 1;
                        flight.attempt = next_attempt;
                        flight.tier = ModelTier::Frontier;
                        flight.est_cost_cents = esc_est;
                        next.ledger.push(LedgerRow::Claim {
                            node,
                            attempt: next_attempt,
                            tier: ModelTier::Frontier,
                            expected_cost_cents: esc_est,
                        });
                        return Some(next);
                    } else if self.budget_cents == 0 || est <= remaining {
                        next.ledger.push(LedgerRow::Steward {
                            node,
                            attempt,
                            on_reason: reason,
                            action: StewardAction::RetrySame,
                            budget_remaining_cents: remaining,
                        });
                        let next_attempt = attempt + 1;
                        flight.attempt = next_attempt;
                        next.ledger.push(LedgerRow::Claim {
                            node,
                            attempt: next_attempt,
                            tier,
                            expected_cost_cents: est,
                        });
                        return Some(next);
                    }
                }

                let action = if self.allow_replan && next.replans_done < self.max_replans {
                    StewardAction::Replan
                } else if self.budget_cents > 0 && remaining < est {
                    StewardAction::StopBudget
                } else {
                    StewardAction::StopBlocked
                };
                next.ledger.push(LedgerRow::Steward {
                    node,
                    attempt,
                    on_reason: reason,
                    action,
                    budget_remaining_cents: remaining,
                });
                flight.completed = true;
                next.node_status.insert(node, RunStatus::Failed);
                Some(next)
            }
            RouteAction::StewardRetryOrEscalate { .. } => None,
            RouteAction::WaveMerge { conflict_node } => {
                if let Some(_bad) = conflict_node {
                    // Wave merge conflict: abort all isolated `done` patches in this wave
                    // and append corrective `failed` handbacks (L2123-2166)
                    next.ever_merge_conflict = true;
                    let isolated_done: Vec<NodeId> =
                        next.wave_done_isolated.iter().copied().collect();
                    for nid in isolated_done {
                        let attempt = next.in_flight.get(&nid).map_or(1, |f| f.attempt.max(1));
                        next.node_status.insert(nid, RunStatus::Failed);
                        next.ledger.push(LedgerRow::Handback {
                            node: nid,
                            attempt,
                            reason: HandbackReason::Failed,
                            cost_cents: Some(0),
                        });
                    }
                }
                next.active_nodes.clear();
                next.in_flight.clear();
                next.wave_done_isolated.clear();
                if self.budget_cents > 0 && fold_ledger(&next.ledger).remaining_cents() <= 0 {
                    for st in next.node_status.values_mut() {
                        if *st == RunStatus::Pending {
                            *st = RunStatus::Skipped;
                        }
                    }
                    next.phase = Phase::Finished;
                } else {
                    next.phase = Phase::SelectWave;
                }
                Some(next)
            }
        }
    }

    fn properties(&self) -> Vec<Property<Self>> {
        vec![
            // 1. Budget conservation: spent + reserved never exceeds budget
            // (unless a single attempt's actual cost overran after claim).
            Property::always(
                "budget_reserved_never_overspends_at_claim",
                |m, s: &RouteState| {
                    if m.budget_cents <= 0 {
                        return true;
                    }
                    // Check that no Claim row was ever appended when remaining < 0
                    let mut prefix = Vec::new();
                    for row in &s.ledger {
                        if let LedgerRow::Claim {
                            node,
                            expected_cost_cents,
                            ..
                        } = row
                        {
                            let folded = fold_ledger(&prefix);
                            let own = folded
                                .nodes
                                .get(node)
                                .map_or(0, |n| n.open_claim_reserved_cents());
                            if folded.remaining_cents() + own < *expected_cost_cents {
                                return false;
                            }
                        }
                        prefix.push(row.clone());
                    }
                    true
                },
            ),
            // 2. Crash/resume & merge-conflict ledger consistency:
            // A node marked Ok in runtime state MUST fold to `done() == true` in the ledger,
            // and a merge-failed node is never left `done` in the ledger.
            Property::always("ledger_done_matches_runtime_ok", |_m, s: &RouteState| {
                if matches!(s.phase, Phase::Crashed) {
                    return true;
                }
                let folded = fold_ledger(&s.ledger);
                for (&nid, &st) in &s.node_status {
                    if st == RunStatus::Ok && !folded.nodes.get(&nid).is_some_and(|n| n.done()) {
                        return false;
                    }
                }
                true
            }),
            // 3. Mutation isolation: overlapping target "f1" (A and C) never run
            // concurrently in the same wave without `parallel_worktrees`.
            Property::always(
                "no_concurrent_overlapping_mutations_without_worktrees",
                |_m, s: &RouteState| {
                    if s.wave_parallel_worktrees || s.active_nodes.len() <= 1 {
                        return true;
                    }
                    let mut seen_f1 = 0usize;
                    for &nid in &s.active_nodes {
                        if matches!(nid, NodeId::A | NodeId::C) {
                            seen_f1 += 1;
                        }
                    }
                    seen_f1 <= 1
                },
            ),
            // 4. Bounds: attempts <= max_attempts, waves_run <= max_waves, replans <= max_replans
            Property::always("bounds_respected", |m, s: &RouteState| {
                let folded = fold_ledger(&s.ledger);
                let attempts_ok = folded.nodes.values().all(|n| n.attempts <= m.max_attempts);
                attempts_ok && s.waves_run <= m.max_waves && s.replans_done <= m.max_replans
            }),
            // 5. Replan persistence: if replan_added, NodeId::R is present in folded ledger
            Property::always("replan_nodes_persisted_in_ledger", |_m, s: &RouteState| {
                if !s.replan_added {
                    return true;
                }
                let folded = fold_ledger(&s.ledger);
                folded.nodes.contains_key(&NodeId::R)
            }),
            // 6. Nontriviality (`sometimes`): clean completion, crash-resume,
            // prewalk handoff, wave merge conflict, and replan are all reachable.
            Property::sometimes("can_complete_all_initial_nodes", |_m, s: &RouteState| {
                s.phase == Phase::Finished
                    && s.node_status.get(&NodeId::A) == Some(&RunStatus::Ok)
                    && s.node_status.get(&NodeId::B) == Some(&RunStatus::Ok)
                    && s.node_status.get(&NodeId::C) == Some(&RunStatus::Ok)
            }),
            Property::sometimes("can_recover_from_crash_resume", |_m, s: &RouteState| {
                s.ever_resumed && s.phase == Phase::Finished
            }),
            Property::sometimes("can_execute_prewalk_handoff", |_m, s: &RouteState| {
                s.ever_prewalk_handoff && s.phase == Phase::Finished
            }),
            Property::sometimes("can_correct_wave_merge_conflict", |_m, s: &RouteState| {
                s.ever_merge_conflict && s.phase == Phase::Finished
            }),
            Property::sometimes("can_trigger_replan", |_m, s: &RouteState| {
                s.ever_replan && s.phase == Phase::Finished
            }),
        ]
    }
}

impl InFlightAttempt {
    fn prewalk_eligible_marker(&self) -> bool {
        self.prewalk_armed
    }
}

/// Export-ready JSONL trace bundle for Python differential conformance testing.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ConformanceTrace {
    pub name: String,
    pub task_id: String,
    pub budget_usd: f64,
    pub ledger_rows: Vec<serde_json::Value>,
    pub expected_spent_usd: f64,
    pub expected_reserved_usd: f64,
    pub expected_remaining_usd: f64,
    pub expected_node_statuses: BTreeMap<String, String>,
}

pub fn ledger_to_json_rows(task_id: &str, rows: &[LedgerRow]) -> Vec<serde_json::Value> {
    let mut out = Vec::with_capacity(rows.len());
    for r in rows {
        let val = match r {
            LedgerRow::Task {
                nodes,
                budget_cents,
                is_replan,
            } => {
                let node_objs: Vec<serde_json::Value> = nodes
                    .iter()
                    .map(|nid| {
                        let deps: Vec<&str> = match nid {
                            NodeId::B => vec!["A"],
                            _ => vec![],
                        };
                        serde_json::json!({
                            "id": nid.as_str(),
                            "deps": deps,
                            "min_tier": if *nid == NodeId::A { "frontier" } else { "economy" },
                            "targets": [match nid {
                                NodeId::A | NodeId::C => "f1",
                                NodeId::B => "f2",
                                NodeId::R => "f3",
                            }],
                        })
                    })
                    .collect();
                serde_json::json!({
                    "schema": TASK_SCHEMA,
                    "task_id": task_id,
                    "goal_ref": "blob:000000000001",
                    "nodes": node_objs,
                    "budget_usd": (*budget_cents as f64) / 100.0,
                    "task_kind": "code_edit",
                    "source": if *is_replan { "replan" } else { "initial" },
                })
            }
            LedgerRow::Claim {
                node,
                attempt,
                tier,
                expected_cost_cents,
            } => serde_json::json!({
                "schema": CLAIM_SCHEMA,
                "task_id": task_id,
                "node_id": node.as_str(),
                "attempt": attempt,
                "host": "claude",
                "model": if *tier == ModelTier::Frontier { "claude-opus" } else { "claude-haiku" },
                "tier": tier.as_str(),
                "expected_turns": 4,
                "expected_cost_usd": (*expected_cost_cents as f64) / 100.0,
            }),
            LedgerRow::Handback {
                node,
                attempt,
                reason,
                cost_cents,
            } => serde_json::json!({
                "schema": HANDBACK_SCHEMA,
                "task_id": task_id,
                "node_id": node.as_str(),
                "attempt": attempt,
                "reason": reason.as_str(),
                "failure_kind": if *reason == HandbackReason::Failed { "verification_failure" } else { "none" },
                "checkpoint": serde_json::Value::Null,
                "turns": 1,
                "cost_usd": cost_cents.map(|c| (c as f64) / 100.0),
                "tokens": 100,
                "exit_code": if *reason == HandbackReason::Done { 0 } else { 1 },
                "host": "claude",
                "model": "claude-haiku",
            }),
            LedgerRow::Steward {
                node,
                attempt,
                on_reason,
                action,
                budget_remaining_cents,
            } => serde_json::json!({
                "schema": STEWARD_SCHEMA,
                "task_id": task_id,
                "node_id": node.as_str(),
                "attempt": attempt,
                "on_reason": on_reason.as_str(),
                "failure_kind": if *on_reason == HandbackReason::Failed { "verification_failure" } else { "none" },
                "action": action.as_str(),
                "target": serde_json::Value::Null,
                "budget_remaining_usd": (*budget_remaining_cents as f64) / 100.0,
            }),
        };
        out.push(val);
    }
    out
}

pub fn build_conformance_traces() -> Vec<ConformanceTrace> {
    let model = RouteOrchestratorModel::default();
    let checker = model.checker().threads(1).spawn_bfs().join();

    let wanted = [
        "can_complete_all_initial_nodes",
        "can_recover_from_crash_resume",
        "can_execute_prewalk_handoff",
        "can_correct_wave_merge_conflict",
        "can_trigger_replan",
    ];
    let mut traces = Vec::new();
    for (idx, prop_name) in wanted.iter().enumerate() {
        if let Some(path) = checker.discovery(prop_name) {
            let final_state = path.last_state();
            let folded = fold_ledger(&final_state.ledger);
            let task_id = format!("task-sr-{idx:02}");
            let mut statuses = BTreeMap::new();
            for (&nid, fnode) in &folded.nodes {
                statuses.insert(nid.as_str().to_string(), fnode.status().to_string());
            }
            traces.push(ConformanceTrace {
                name: (*prop_name).to_string(),
                task_id: task_id.clone(),
                budget_usd: (folded.budget_cents as f64) / 100.0,
                ledger_rows: ledger_to_json_rows(&task_id, &final_state.ledger),
                expected_spent_usd: (folded.spent_cents() as f64) / 100.0,
                expected_reserved_usd: (folded.reserved_cents() as f64) / 100.0,
                expected_remaining_usd: (folded.remaining_cents() as f64) / 100.0,
                expected_node_statuses: statuses,
            });
        }
    }
    traces
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exhaustive_route_orchestrator_isolated_worktrees() {
        let model = RouteOrchestratorModel::default();
        let checker = model.checker().threads(2).spawn_bfs().join();
        checker.assert_properties();
        assert!(checker.unique_state_count() > 100);
    }

    #[test]
    fn exhaustive_route_orchestrator_shared_workspace_serialization() {
        let model = RouteOrchestratorModel {
            isolated_worktrees: false,
            allow_merge_conflict: false,
            ..RouteOrchestratorModel::default()
        };
        let checker = model.checker().threads(2).spawn_bfs().join();
        // Shared workspace has no merge conflict by construction, so assert all safety +
        // the 4 applicable `sometimes` properties.
        checker.assert_no_discovery("budget_reserved_never_overspends_at_claim");
        checker.assert_no_discovery("ledger_done_matches_runtime_ok");
        checker.assert_no_discovery("no_concurrent_overlapping_mutations_without_worktrees");
        checker.assert_no_discovery("bounds_respected");
        checker.assert_no_discovery("replan_nodes_persisted_in_ledger");
        assert!(checker
            .discovery("can_complete_all_initial_nodes")
            .is_some());
        assert!(checker.discovery("can_recover_from_crash_resume").is_some());
        assert!(checker.discovery("can_execute_prewalk_handoff").is_some());
        assert!(checker.discovery("can_trigger_replan").is_some());
    }

    #[test]
    fn conformance_traces_are_generated() {
        let traces = build_conformance_traces();
        assert_eq!(traces.len(), 5);
    }
}
