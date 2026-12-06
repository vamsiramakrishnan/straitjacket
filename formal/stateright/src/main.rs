use stateright::{Checker, Model};
use std::env;
use std::fs;
use std::path::PathBuf;
use straitjacket_stateright::edit_tx::{
    build_edit_tx_conformance_traces, verify_cooperative_linearizability, EditTxModel,
};
use straitjacket_stateright::relay::{build_relay_conformance_traces, RelayModel};
use straitjacket_stateright::{build_conformance_traces, RouteOrchestratorModel};

fn main() {
    let args: Vec<String> = env::args().collect();
    if args.len() >= 3 && args[1] == "--emit-traces" {
        let out_dir = PathBuf::from(&args[2]);
        fs::create_dir_all(&out_dir).expect("create trace output dir");

        let traces = build_conformance_traces();
        let manifest_path = out_dir.join("traces.json");
        let json = serde_json::to_string_pretty(&traces).expect("serialize traces");
        fs::write(&manifest_path, json).expect("write traces.json");
        for trace in &traces {
            let jsonl_path = out_dir.join(format!("{}.jsonl", trace.task_id));
            let mut lines = String::new();
            for row in &trace.ledger_rows {
                lines.push_str(&serde_json::to_string(row).expect("serialize row"));
                lines.push('\n');
            }
            fs::write(jsonl_path, lines).expect("write task jsonl");
        }

        let edit_tx_traces = build_edit_tx_conformance_traces();
        fs::write(
            out_dir.join("edit_tx_traces.json"),
            serde_json::to_string_pretty(&edit_tx_traces).expect("serialize edit_tx traces"),
        )
        .expect("write edit_tx_traces.json");
        for trace in &edit_tx_traces {
            let jsonl_path = out_dir.join(format!("edit_tx_{}.jsonl", trace.name));
            let mut lines = String::new();
            for step in &trace.steps {
                lines.push_str(&serde_json::to_string(step).expect("serialize edit_tx step"));
                lines.push('\n');
            }
            fs::write(jsonl_path, lines).expect("write edit_tx jsonl");
        }

        let relay_traces = build_relay_conformance_traces();
        fs::write(
            out_dir.join("relay_traces.json"),
            serde_json::to_string_pretty(&relay_traces).expect("serialize relay traces"),
        )
        .expect("write relay_traces.json");
        for trace in &relay_traces {
            let jsonl_path = out_dir.join(format!("relay_{}.jsonl", trace.name));
            let mut lines = String::new();
            for step in &trace.steps {
                lines.push_str(&serde_json::to_string(step).expect("serialize relay step"));
                lines.push('\n');
            }
            fs::write(jsonl_path, lines).expect("write relay jsonl");
        }

        println!(
            "wrote {} orchestrator, {} edit_tx, {} relay conformance traces to {}",
            traces.len(),
            edit_tx_traces.len(),
            relay_traces.len(),
            out_dir.display()
        );
        return;
    }

    if args.len() >= 3 && args[1] == "--explore" {
        let addr = &args[2];
        let which = args.get(3).map(String::as_str).unwrap_or("orchestrator");
        println!("Starting Stateright Explorer ({which}) at http://{addr}");
        match which {
            "edit_tx" => {
                EditTxModel::default()
                    .checker()
                    .threads(num_cpus())
                    .serve(addr.as_str());
            }
            "relay" => {
                RelayModel::default()
                    .checker()
                    .threads(num_cpus())
                    .serve(addr.as_str());
            }
            _ => {
                RouteOrchestratorModel::default()
                    .checker()
                    .threads(num_cpus())
                    .serve(addr.as_str());
            }
        }
        return;
    }

    let orch_checker = RouteOrchestratorModel::default()
        .checker()
        .threads(num_cpus())
        .spawn_bfs()
        .join();
    orch_checker.assert_properties();
    println!(
        "RouteOrchestratorModel: {} unique states verified, all properties passed.",
        orch_checker.unique_state_count()
    );

    let edit_checker = EditTxModel::default()
        .checker()
        .threads(num_cpus())
        .spawn_bfs()
        .join();
    edit_checker.assert_properties();
    let lin_both = verify_cooperative_linearizability(false);
    let lin_f1 = verify_cooperative_linearizability(true);
    println!(
        "EditTxModel: {} unique states verified, all properties passed (LinearizabilityTester: {} + {} cooperative histories).",
        edit_checker.unique_state_count(),
        lin_both,
        lin_f1
    );

    let relay_checker = RelayModel::default()
        .checker()
        .threads(num_cpus())
        .spawn_bfs()
        .join();
    relay_checker.assert_properties();
    println!(
        "RelayModel: {} unique states verified, all properties passed.",
        relay_checker.unique_state_count()
    );
}

fn num_cpus() -> usize {
    std::thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(2)
}
