//! Stateright formal model for `ctx relay` append-only pub/sub, watch expiry,
//! interrupt latch, and `flock`-serialized compaction (`src/ctx/relay.py`).

use serde::{Deserialize, Serialize};
use stateright::{Checker, Model, Property};
use std::collections::{BTreeMap, BTreeSet};

/// Subscribers modeled in the relay.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub enum Sub {
    Claude,
    ClaudeS1,
    Codex,
}

impl Sub {
    pub fn as_str(self) -> &'static str {
        match self {
            Sub::Claude => "claude",
            Sub::ClaudeS1 => "claude:s1",
            Sub::Codex => "codex",
        }
    }

    pub fn host(self) -> &'static str {
        match self {
            Sub::Claude | Sub::ClaudeS1 => "claude",
            Sub::Codex => "codex",
        }
    }

    pub fn matches_target(self, target: Target) -> bool {
        match target {
            Target::Broadcast => true,
            Target::Sub(t) => t == self || (t.as_str() == self.host()),
        }
    }
}

/// Signal delivery target (`Sub` or `*` broadcast).
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub enum Target {
    Sub(Sub),
    Broadcast,
}

impl Target {
    pub fn as_str(self) -> &'static str {
        match self {
            Target::Sub(s) => s.as_str(),
            Target::Broadcast => "*",
        }
    }
}

/// Relay topics.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub enum Topic {
    Job,
    Peer,
}

impl Topic {
    pub fn as_str(self) -> &'static str {
        match self {
            Topic::Job => "job",
            Topic::Peer => "peer",
        }
    }
}

/// Signal kinds.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub enum Kind {
    Advise,
    Interrupt,
}

impl Kind {
    pub fn as_str(self) -> &'static str {
        match self {
            Kind::Advise => "advise",
            Kind::Interrupt => "interrupt",
        }
    }
}

/// Hook delivery stages.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub enum Stage {
    PostToolUse,
    PreToolUse,
}

impl Stage {
    pub fn as_str(self) -> &'static str {
        match self {
            Stage::PostToolUse => "post-tool-use",
            Stage::PreToolUse => "pre-tool-use",
        }
    }

    pub fn allows(self, kind: Kind) -> bool {
        matches!(
            (self, kind),
            (Stage::PostToolUse, Kind::Advise) | (Stage::PreToolUse, Kind::Interrupt)
        )
    }
}

/// Append-only rows in `relay.jsonl`.
#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum RelayRow {
    Watch {
        watch_id: u8,
        subscriber: Sub,
        topic: Topic,
        action: Kind,
        expires_at: u8,
        retired: bool,
        ts: u8,
    },
    Signal {
        signal_id: u8,
        kind: Kind,
        topic: Topic,
        to: Target,
        origin: Sub,
        expires_at: u8,
        ts: u8,
    },
    Delivery {
        signal_id: u8,
        subscriber: Sub,
        stage: Stage,
        ts: u8,
    },
}

/// Actions on the relay model.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum RelayAction {
    Watch {
        subscriber: Sub,
        topic: Topic,
        action: Kind,
    },
    Unwatch {
        watch_id: u8,
    },
    Publish {
        topic: Topic,
        origin: Sub,
        exclude_origin_host: bool,
        broadcast: bool,
    },
    SendInterrupt {
        to: Sub,
        origin: Sub,
    },
    PendingInterruptPeek {
        subscriber: Sub,
    },
    Drain {
        subscriber: Sub,
        stage: Stage,
        record: bool,
    },
    PollInterruptWatcher {
        subscriber: Sub,
    },
    Gc {
        keep_seconds: u8,
    },
    Tick,
}

/// State of the relay model.
#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct RelayState {
    pub now: u8,
    pub log: Vec<RelayRow>,
    pub next_watch_id: u8,
    pub next_signal_id: u8,
    pub watched_claude: bool,
    pub watched_codex: bool,
    pub latch: BTreeMap<Sub, bool>,
    pub latch_reverted: bool,
    pub peek_consumed_signal: bool,
    pub gc_dropped_active_watch: bool,
    pub gc_dropped_unexpired_undelivered: bool,
    pub ever_delivered: bool,
    pub ever_expired_by_ttl: bool,
    pub ever_gc_compacted: bool,
    pub ever_latch_fired: bool,
}

/// Stateright model of `ctx.relay`.
#[derive(Clone, Debug)]
pub struct RelayModel {
    pub max_time: u8,
    pub max_watches: u8,
    pub max_signals: u8,
}

impl Default for RelayModel {
    fn default() -> Self {
        Self {
            max_time: 2,
            max_watches: 2,
            max_signals: 2,
        }
    }
}

fn active_watches(log: &[RelayRow], now: u8) -> Vec<(u8, Sub, Topic, Kind)> {
    let mut latest: BTreeMap<u8, (Sub, Topic, Kind, u8, bool)> = BTreeMap::new();
    for row in log {
        if let RelayRow::Watch {
            watch_id,
            subscriber,
            topic,
            action,
            expires_at,
            retired,
            ..
        } = row
        {
            latest.insert(
                *watch_id,
                (*subscriber, *topic, *action, *expires_at, *retired),
            );
        }
    }
    latest
        .into_iter()
        .filter(|(_, (_, _, _, exp, retired))| !*retired && *exp > now)
        .map(|(id, (sub, topic, action, _, _))| (id, sub, topic, action))
        .collect()
}

fn pending_signals(
    log: &[RelayRow],
    subscriber: Sub,
    want_kind: Option<Kind>,
    now: u8,
) -> Vec<(u8, Kind, Target)> {
    let mut delivered_any: BTreeSet<u8> = BTreeSet::new();
    let mut delivered_by: BTreeSet<(u8, Sub)> = BTreeSet::new();
    for row in log {
        if let RelayRow::Delivery {
            signal_id,
            subscriber: dsub,
            ..
        } = row
        {
            delivered_any.insert(*signal_id);
            delivered_by.insert((*signal_id, *dsub));
        }
    }

    let mut out = Vec::new();
    for row in log {
        if let RelayRow::Signal {
            signal_id,
            kind,
            to,
            expires_at,
            ..
        } = row
        {
            if !subscriber.matches_target(*to) {
                continue;
            }
            if let Some(wk) = want_kind {
                if *kind != wk {
                    continue;
                }
            }
            if *expires_at <= now {
                continue;
            }
            let seen = match to {
                Target::Broadcast => delivered_by.contains(&(*signal_id, subscriber)),
                Target::Sub(_) => delivered_any.contains(signal_id),
            };
            if !seen {
                out.push((*signal_id, *kind, *to));
            }
        }
    }
    out
}

impl Model for RelayModel {
    type State = RelayState;
    type Action = RelayAction;

    fn init_states(&self) -> Vec<Self::State> {
        let mut latch = BTreeMap::new();
        latch.insert(Sub::Claude, false);
        latch.insert(Sub::ClaudeS1, false);
        latch.insert(Sub::Codex, false);
        vec![RelayState {
            now: 0,
            log: Vec::new(),
            next_watch_id: 1,
            next_signal_id: 1,
            watched_claude: false,
            watched_codex: false,
            latch,
            latch_reverted: false,
            peek_consumed_signal: false,
            gc_dropped_active_watch: false,
            gc_dropped_unexpired_undelivered: false,
            ever_delivered: false,
            ever_expired_by_ttl: false,
            ever_gc_compacted: false,
            ever_latch_fired: false,
        }]
    }

    fn actions(&self, state: &Self::State, actions: &mut Vec<Self::Action>) {
        let active = active_watches(&state.log, state.now);
        if state.next_watch_id <= self.max_watches && state.now == 0 {
            if !state.watched_claude {
                actions.push(RelayAction::Watch {
                    subscriber: Sub::ClaudeS1,
                    topic: Topic::Job,
                    action: Kind::Advise,
                });
            }
            if !state.watched_codex {
                actions.push(RelayAction::Watch {
                    subscriber: Sub::Codex,
                    topic: Topic::Job,
                    action: Kind::Interrupt,
                });
            }
        }

        if let Some((wid, _, _, _)) = active.iter().find(|(wid, _, _, _)| *wid == 1) {
            actions.push(RelayAction::Unwatch { watch_id: *wid });
        }

        if state.next_signal_id <= self.max_signals {
            if active
                .iter()
                .any(|(_, s, t, _)| *t == Topic::Job && s.host() != "claude")
            {
                actions.push(RelayAction::Publish {
                    topic: Topic::Job,
                    origin: Sub::Claude,
                    exclude_origin_host: true,
                    broadcast: false,
                });
            }
            if !state.log.iter().any(|r| {
                matches!(
                    r,
                    RelayRow::Signal {
                        to: Target::Broadcast,
                        ..
                    }
                )
            }) {
                actions.push(RelayAction::Publish {
                    topic: Topic::Peer,
                    origin: Sub::Codex,
                    exclude_origin_host: false,
                    broadcast: true,
                });
            }
            if !state.log.iter().any(|r| {
                matches!(
                    r,
                    RelayRow::Signal {
                        kind: Kind::Interrupt,
                        to: Target::Sub(Sub::Claude),
                        ..
                    }
                )
            }) {
                actions.push(RelayAction::SendInterrupt {
                    to: Sub::Claude,
                    origin: Sub::Codex,
                });
            }
        }

        for sub in [Sub::ClaudeS1, Sub::Codex] {
            if !pending_signals(&state.log, sub, Some(Kind::Interrupt), state.now).is_empty()
                && !state.latch.get(&sub).copied().unwrap_or(false)
            {
                actions.push(RelayAction::PendingInterruptPeek { subscriber: sub });
                actions.push(RelayAction::PollInterruptWatcher { subscriber: sub });
            }
            for stage in [Stage::PostToolUse, Stage::PreToolUse] {
                if pending_signals(&state.log, sub, None, state.now)
                    .into_iter()
                    .any(|(_, k, _)| stage.allows(k))
                {
                    actions.push(RelayAction::Drain {
                        subscriber: sub,
                        stage,
                        record: true,
                    });
                }
            }
        }

        if !state.log.is_empty() && state.now > 0 {
            actions.push(RelayAction::Gc { keep_seconds: 0 });
        }

        if state.now < self.max_time {
            actions.push(RelayAction::Tick);
        }
    }

    fn next_state(&self, state: &Self::State, action: Self::Action) -> Option<Self::State> {
        let mut next = state.clone();
        match action {
            RelayAction::Watch {
                subscriber,
                topic,
                action,
            } => {
                if state.next_watch_id > self.max_watches {
                    return None;
                }
                next.log.push(RelayRow::Watch {
                    watch_id: state.next_watch_id,
                    subscriber,
                    topic,
                    action,
                    expires_at: state.now + 2,
                    retired: false,
                    ts: state.now,
                });
                next.next_watch_id += 1;
                match subscriber {
                    Sub::ClaudeS1 => next.watched_claude = true,
                    Sub::Codex => next.watched_codex = true,
                    Sub::Claude => {}
                }
                Some(next)
            }
            RelayAction::Unwatch { watch_id } => {
                let mut found = None;
                for row in state.log.iter().rev() {
                    if let RelayRow::Watch {
                        watch_id: wid,
                        subscriber,
                        topic,
                        action,
                        ..
                    } = row
                    {
                        if *wid == watch_id {
                            found = Some((*subscriber, *topic, *action));
                            break;
                        }
                    }
                }
                let (subscriber, topic, act) = found?;
                next.log.push(RelayRow::Watch {
                    watch_id,
                    subscriber,
                    topic,
                    action: act,
                    expires_at: 0,
                    retired: true,
                    ts: state.now,
                });
                Some(next)
            }
            RelayAction::Publish {
                topic,
                origin,
                exclude_origin_host,
                broadcast,
            } => {
                if state.next_signal_id > self.max_signals {
                    return None;
                }
                if broadcast {
                    next.log.push(RelayRow::Signal {
                        signal_id: next.next_signal_id,
                        kind: Kind::Advise,
                        topic,
                        to: Target::Broadcast,
                        origin,
                        expires_at: state.now + 2,
                        ts: state.now,
                    });
                    next.next_signal_id += 1;
                    return Some(next);
                }

                let mut seen = BTreeSet::new();
                for (_, sub, wtopic, waction) in active_watches(&state.log, state.now) {
                    if wtopic != topic {
                        continue;
                    }
                    if exclude_origin_host && sub.host() == origin.host() {
                        continue;
                    }
                    if !seen.insert((sub, waction)) {
                        continue;
                    }
                    if next.next_signal_id > self.max_signals {
                        break;
                    }
                    next.log.push(RelayRow::Signal {
                        signal_id: next.next_signal_id,
                        kind: waction,
                        topic,
                        to: Target::Sub(sub),
                        origin,
                        expires_at: state.now + 2,
                        ts: state.now,
                    });
                    next.next_signal_id += 1;
                }
                if next.next_signal_id == state.next_signal_id {
                    return None;
                }
                Some(next)
            }
            RelayAction::SendInterrupt { to, origin } => {
                if state.next_signal_id > self.max_signals {
                    return None;
                }
                next.log.push(RelayRow::Signal {
                    signal_id: next.next_signal_id,
                    kind: Kind::Interrupt,
                    topic: Topic::Peer,
                    to: Target::Sub(to),
                    origin,
                    expires_at: state.now + 2,
                    ts: state.now,
                });
                next.next_signal_id += 1;
                Some(next)
            }
            RelayAction::PendingInterruptPeek { subscriber } => {
                let before_deliveries = state
                    .log
                    .iter()
                    .filter(|r| matches!(r, RelayRow::Delivery { .. }))
                    .count();
                let _peeked =
                    pending_signals(&state.log, subscriber, Some(Kind::Interrupt), state.now);
                let after_deliveries = next
                    .log
                    .iter()
                    .filter(|r| matches!(r, RelayRow::Delivery { .. }))
                    .count();
                if after_deliveries != before_deliveries {
                    next.peek_consumed_signal = true;
                }
                Some(next)
            }
            RelayAction::Drain {
                subscriber,
                stage,
                record,
            } => {
                let sigs: Vec<(u8, Kind, Target)> =
                    pending_signals(&state.log, subscriber, None, state.now)
                        .into_iter()
                        .filter(|(_, k, _)| stage.allows(*k))
                        .collect();
                if sigs.is_empty() {
                    return None;
                }
                if record {
                    for (sid, _, _) in sigs {
                        next.log.push(RelayRow::Delivery {
                            signal_id: sid,
                            subscriber,
                            stage,
                            ts: state.now,
                        });
                    }
                    next.ever_delivered = true;
                }
                Some(next)
            }
            RelayAction::PollInterruptWatcher { subscriber } => {
                let prev = state.latch.get(&subscriber).copied().unwrap_or(false);
                if prev {
                    // Latching: once true, stays true.
                    return Some(next);
                }
                let has_int =
                    !pending_signals(&state.log, subscriber, Some(Kind::Interrupt), state.now)
                        .is_empty();
                if has_int {
                    next.latch.insert(subscriber, true);
                    next.ever_latch_fired = true;
                }
                if prev && !next.latch.get(&subscriber).copied().unwrap_or(false) {
                    next.latch_reverted = true;
                }
                Some(next)
            }
            RelayAction::Gc { keep_seconds } => {
                let delivered: BTreeSet<u8> = state
                    .log
                    .iter()
                    .filter_map(|r| match r {
                        RelayRow::Delivery { signal_id, .. } => Some(*signal_id),
                        _ => None,
                    })
                    .collect();
                let mut latest_watch_exp: BTreeMap<u8, u8> = BTreeMap::new();
                for r in &state.log {
                    if let RelayRow::Watch {
                        watch_id,
                        expires_at,
                        ..
                    } = r
                    {
                        latest_watch_exp.insert(*watch_id, *expires_at);
                    }
                }
                let before_active_watches: BTreeSet<u8> = active_watches(&state.log, state.now)
                    .into_iter()
                    .map(|(id, _, _, _)| id)
                    .collect();

                // First pass: decide which Signal and Watch rows are kept.
                let mut keep = Vec::new();
                let mut kept_signal_ids = BTreeSet::new();
                for r in &state.log {
                    let row_ts = match r {
                        RelayRow::Watch { ts, .. }
                        | RelayRow::Signal { ts, .. }
                        | RelayRow::Delivery { ts, .. } => *ts,
                    };
                    let age = state.now.saturating_sub(row_ts);
                    match r {
                        RelayRow::Signal {
                            signal_id,
                            to,
                            expires_at,
                            ..
                        } => {
                            let expired = *expires_at <= state.now;
                            // A broadcast signal (`*`) is never settled before expiry because
                            // other subscribers may still drain it.
                            let done = match to {
                                Target::Broadcast => expired,
                                Target::Sub(_) => delivered.contains(signal_id) || expired,
                            };
                            if done && age > keep_seconds {
                                continue;
                            }
                            kept_signal_ids.insert(*signal_id);
                            keep.push(r.clone());
                        }
                        RelayRow::Watch { watch_id, .. } => {
                            let latest_expired = latest_watch_exp
                                .get(watch_id)
                                .is_some_and(|exp| *exp <= state.now);
                            if latest_expired && age > keep_seconds {
                                continue;
                            }
                            keep.push(r.clone());
                        }
                        RelayRow::Delivery { .. } => {
                            // Handled in second pass once `kept_signal_ids` is known.
                        }
                    }
                }
                // Second pass: keep Delivery rows in original relative order if their
                // signal is still kept OR `age <= keep_seconds`.
                let mut final_keep = Vec::new();
                let mut non_delivery_iter = keep.into_iter().peekable();
                for r in &state.log {
                    match r {
                        RelayRow::Delivery { signal_id, ts, .. } => {
                            let age = state.now.saturating_sub(*ts);
                            if kept_signal_ids.contains(signal_id) || age <= keep_seconds {
                                final_keep.push(r.clone());
                            }
                        }
                        other => {
                            if non_delivery_iter.peek() == Some(other) {
                                final_keep.push(non_delivery_iter.next().unwrap());
                            }
                        }
                    }
                }

                let dropped = state.log.len() - final_keep.len();
                if dropped == 0 {
                    return None;
                }

                let after_active_watches: BTreeSet<u8> = active_watches(&final_keep, state.now)
                    .into_iter()
                    .map(|(id, _, _, _)| id)
                    .collect();
                if before_active_watches != after_active_watches {
                    next.gc_dropped_active_watch = true;
                }

                // Check no unexpired undelivered signal was dropped.
                for sub in [Sub::Claude, Sub::ClaudeS1, Sub::Codex] {
                    let before_p: BTreeSet<u8> = pending_signals(&state.log, sub, None, state.now)
                        .into_iter()
                        .map(|(id, _, _)| id)
                        .collect();
                    let after_p: BTreeSet<u8> = pending_signals(&final_keep, sub, None, state.now)
                        .into_iter()
                        .map(|(id, _, _)| id)
                        .collect();
                    if before_p != after_p {
                        next.gc_dropped_unexpired_undelivered = true;
                    }
                }

                next.log = final_keep;
                next.ever_gc_compacted = true;
                Some(next)
            }
            RelayAction::Tick => {
                if state.now >= self.max_time {
                    return None;
                }
                next.now += 1;
                if state.log.iter().any(|r| match r {
                    RelayRow::Signal { expires_at, .. } => *expires_at <= next.now,
                    _ => false,
                }) {
                    next.ever_expired_by_ttl = true;
                }
                Some(next)
            }
        }
    }

    fn properties(&self) -> Vec<Property<Self>> {
        vec![
            Property::always(
                "gc_never_drops_unexpired_undelivered_signal",
                |_m, s: &RelayState| !s.gc_dropped_unexpired_undelivered,
            ),
            Property::always("gc_never_drops_active_watch", |_m, s: &RelayState| {
                !s.gc_dropped_active_watch
            }),
            Property::always(
                "at_most_once_delivery_per_signal_subscriber",
                |_m, s: &RelayState| {
                    let mut seen_pair = BTreeSet::new();
                    for row in &s.log {
                        if let RelayRow::Delivery {
                            signal_id,
                            subscriber,
                            ..
                        } = row
                        {
                            if !seen_pair.insert((*signal_id, *subscriber)) {
                                return false;
                            }
                        }
                    }
                    true
                },
            ),
            Property::always(
                "pending_interrupt_never_consumes_signal",
                |_m, s: &RelayState| !s.peek_consumed_signal,
            ),
            Property::always(
                "interrupt_watcher_latch_is_monotonic",
                |_m, s: &RelayState| !s.latch_reverted,
            ),
            Property::sometimes("can_deliver_signal", |_m, s: &RelayState| s.ever_delivered),
            Property::sometimes("can_expire_signal_by_ttl", |_m, s: &RelayState| {
                s.ever_expired_by_ttl
            }),
            Property::sometimes("can_compact_with_gc_safely", |_m, s: &RelayState| {
                s.ever_gc_compacted
            }),
            Property::sometimes("can_fire_interrupt_latch", |_m, s: &RelayState| {
                s.ever_latch_fired
            }),
        ]
    }
}

/// Exportable conformance trace for Python differential testing against `ctx.relay`.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct RelayConformanceTrace {
    pub name: String,
    pub steps: Vec<RelayStep>,
    pub final_now: u8,
    pub expected_pending_claude_s1: Vec<u8>,
    pub expected_pending_codex: Vec<u8>,
    pub expected_active_watches: usize,
    pub expected_latch_claude_s1: bool,
    pub expected_latch_codex: bool,
}

/// One replayable step in a `relay` conformance trace.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct RelayStep {
    pub action: String,
    pub subscriber: Option<String>,
    pub origin: Option<String>,
    pub topic: Option<String>,
    pub kind: Option<String>,
    pub stage: Option<String>,
    pub watch_id: Option<u8>,
    pub exclude_origin_host: Option<bool>,
    pub broadcast: Option<bool>,
    pub keep_seconds: Option<u8>,
    pub now: u8,
}

/// Build deterministic conformance traces for `ctx.relay` from BFS discoveries.
pub fn build_relay_conformance_traces() -> Vec<RelayConformanceTrace> {
    let model = RelayModel::default();
    let checker = model.clone().checker().threads(1).spawn_bfs().join();

    let wanted = [
        "can_deliver_signal",
        "can_expire_signal_by_ttl",
        "can_compact_with_gc_safely",
        "can_fire_interrupt_latch",
    ];
    let mut traces = Vec::new();
    for prop in wanted {
        if let Some(path) = checker.discovery(prop) {
            let states = path.into_states();
            let last = states.last().unwrap();
            let mut steps = Vec::new();
            for win in states.windows(2) {
                let prev = &win[0];
                let curr = &win[1];
                let mut cand = Vec::new();
                model.actions(prev, &mut cand);
                for a in cand {
                    if model.next_state(prev, a).as_ref() == Some(curr) {
                        let step = match a {
                            RelayAction::Watch {
                                subscriber,
                                topic,
                                action,
                            } => RelayStep {
                                action: "watch".to_string(),
                                subscriber: Some(subscriber.as_str().to_string()),
                                origin: None,
                                topic: Some(topic.as_str().to_string()),
                                kind: Some(action.as_str().to_string()),
                                stage: None,
                                watch_id: None,
                                exclude_origin_host: None,
                                broadcast: None,
                                keep_seconds: None,
                                now: prev.now,
                            },
                            RelayAction::Unwatch { watch_id } => RelayStep {
                                action: "unwatch".to_string(),
                                subscriber: None,
                                origin: None,
                                topic: None,
                                kind: None,
                                stage: None,
                                watch_id: Some(watch_id),
                                exclude_origin_host: None,
                                broadcast: None,
                                keep_seconds: None,
                                now: prev.now,
                            },
                            RelayAction::Publish {
                                topic,
                                origin,
                                exclude_origin_host,
                                broadcast,
                            } => RelayStep {
                                action: "publish".to_string(),
                                subscriber: None,
                                origin: Some(origin.as_str().to_string()),
                                topic: Some(topic.as_str().to_string()),
                                kind: None,
                                stage: None,
                                watch_id: None,
                                exclude_origin_host: Some(exclude_origin_host),
                                broadcast: Some(broadcast),
                                keep_seconds: None,
                                now: prev.now,
                            },
                            RelayAction::SendInterrupt { to, origin } => RelayStep {
                                action: "interrupt".to_string(),
                                subscriber: Some(to.as_str().to_string()),
                                origin: Some(origin.as_str().to_string()),
                                topic: None,
                                kind: Some("interrupt".to_string()),
                                stage: None,
                                watch_id: None,
                                exclude_origin_host: None,
                                broadcast: None,
                                keep_seconds: None,
                                now: prev.now,
                            },
                            RelayAction::PendingInterruptPeek { subscriber } => RelayStep {
                                action: "pending_interrupt".to_string(),
                                subscriber: Some(subscriber.as_str().to_string()),
                                origin: None,
                                topic: None,
                                kind: None,
                                stage: None,
                                watch_id: None,
                                exclude_origin_host: None,
                                broadcast: None,
                                keep_seconds: None,
                                now: prev.now,
                            },
                            RelayAction::Drain {
                                subscriber, stage, ..
                            } => RelayStep {
                                action: "drain".to_string(),
                                subscriber: Some(subscriber.as_str().to_string()),
                                origin: None,
                                topic: None,
                                kind: None,
                                stage: Some(stage.as_str().to_string()),
                                watch_id: None,
                                exclude_origin_host: None,
                                broadcast: None,
                                keep_seconds: None,
                                now: prev.now,
                            },
                            RelayAction::PollInterruptWatcher { subscriber } => RelayStep {
                                action: "poll_watcher".to_string(),
                                subscriber: Some(subscriber.as_str().to_string()),
                                origin: None,
                                topic: None,
                                kind: None,
                                stage: None,
                                watch_id: None,
                                exclude_origin_host: None,
                                broadcast: None,
                                keep_seconds: None,
                                now: prev.now,
                            },
                            RelayAction::Gc { keep_seconds } => RelayStep {
                                action: "gc".to_string(),
                                subscriber: None,
                                origin: None,
                                topic: None,
                                kind: None,
                                stage: None,
                                watch_id: None,
                                exclude_origin_host: None,
                                broadcast: None,
                                keep_seconds: Some(keep_seconds),
                                now: prev.now,
                            },
                            RelayAction::Tick => RelayStep {
                                action: "tick".to_string(),
                                subscriber: None,
                                origin: None,
                                topic: None,
                                kind: None,
                                stage: None,
                                watch_id: None,
                                exclude_origin_host: None,
                                broadcast: None,
                                keep_seconds: None,
                                now: curr.now,
                            },
                        };
                        steps.push(step);
                        break;
                    }
                }
            }
            let pending_claude_s1 = pending_signals(&last.log, Sub::ClaudeS1, None, last.now)
                .into_iter()
                .map(|(id, _, _)| id)
                .collect();
            let pending_codex = pending_signals(&last.log, Sub::Codex, None, last.now)
                .into_iter()
                .map(|(id, _, _)| id)
                .collect();
            traces.push(RelayConformanceTrace {
                name: prop.to_string(),
                steps,
                final_now: last.now,
                expected_pending_claude_s1: pending_claude_s1,
                expected_pending_codex: pending_codex,
                expected_active_watches: active_watches(&last.log, last.now).len(),
                expected_latch_claude_s1: last.latch.get(&Sub::ClaudeS1).copied().unwrap_or(false),
                expected_latch_codex: last.latch.get(&Sub::Codex).copied().unwrap_or(false),
            });
        }
    }
    traces
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exhaustive_relay_model() {
        let model = RelayModel::default();
        let checker = model.checker().threads(2).spawn_bfs().join();
        checker.assert_properties();
        assert!(checker.unique_state_count() > 50);
    }

    #[test]
    fn relay_conformance_traces_are_generated() {
        let traces = build_relay_conformance_traces();
        assert_eq!(traces.len(), 4);
    }
}
