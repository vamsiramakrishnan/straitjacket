"""Tests for Deliverable 1 (precomputed depth-3 reach index in callgraph.py)
and Deliverable 2 (cross-repo API contracts in api_contracts.py & commands/contracts.py).
"""

from __future__ import annotations

import builtins
import json
from argparse import Namespace
from pathlib import Path

import pytest
from conftest import make_store, make_ws


def _write_files(root: Path, files: dict[str, str]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")


# ============================================================================
# Deliverable 1: Precomputed Depth-3 Reach Index
# ============================================================================
def test_callgraph_format_version_bumped():
    from ctx.callgraph import _FORMAT

    assert _FORMAT == "ctx.callgraph/v2.4"


def _bfs_reference_without_reach3(g, seeds, depth, unscoped, monkeypatch):
    """Run both networkx (if importable) and pure-stdlib BFS with reach3 disabled."""
    from ctx.callgraph import _Graph, _reachable

    plain = _Graph(
        nodes=g.nodes,
        defs_by_name=g.defs_by_name,
        in_edges=g.in_edges,
        out_edges=g.out_edges,
        subclasses=g.subclasses,
        subclass_tier=g.subclass_tier,
        imports=g.imports,
        engines=g.engines,
    )
    with_nx = _reachable(plain, seeds, depth, unscoped)

    real_import = builtins.__import__

    def _no_networkx(name, *a, **kw):
        if name == "networkx":
            raise ImportError("blocked for parity test")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", _no_networkx)
    without_nx = _reachable(plain, seeds, depth, unscoped)
    monkeypatch.undo()

    assert with_nx == without_nx, f"nx vs stdlib BFS mismatch: {with_nx} != {without_nx}"
    return with_nx


def test_reach3_exact_parity_single_seed_depths_0_to_5(state_home, tmp_path, monkeypatch):
    """Exact parity between precomputed reach3, networkx, and stdlib BFS across
    depths 0..5, diamonds, cycles, self-recursion, and unscoped edges."""
    from ctx.callgraph import _load_graph, _reachable, reach_index_stats

    _write_files(
        tmp_path,
        {
            "ctx.toml": "version = 1\n",
            "pkg/__init__.py": "",
            "pkg/chain.py": (
                "def n0():\n    return 0\n\n"
                "def n1():\n    return n0()\n\n"
                "def n2():\n    return n1()\n\n"
                "def n3():\n    return n2() + n0()\n\n"
                "def n4():\n    return n3()\n\n"
                "def n5():\n    return n4()\n\n"
                "def ping():\n    return pong()\n\n"
                "def pong():\n    return ping()\n\n"
                "def self_rec(k):\n    return self_rec(k - 1) if k else 0\n"
            ),
            # Unscoped caller: calls n0 without importing pkg.chain.
            "pkg/loose.py": "def loose_caller():\n    return n0()\n",
        },
    )
    ws = make_ws(tmp_path)
    store = make_store(ws)
    g = _load_graph(store, ws)

    stats = reach_index_stats(g)
    assert stats["max_depth"] == 3
    assert stats["indexed_nodes"] > 0
    assert stats["capped_nodes"] == 0

    for nid in sorted(g.nodes):
        for depth in (0, 1, 2, 3, 4, 5):
            got_scoped = _reachable(g, [nid], depth, False)
            ref_scoped = _bfs_reference_without_reach3(g, [nid], depth, False, monkeypatch)
            assert got_scoped == ref_scoped, (
                f"scoped parity mismatch for {nid} depth={depth}: {got_scoped} != {ref_scoped}"
            )
            # Also verify keyword unscoped=False matches positional False.
            assert _reachable(g, [nid], depth, unscoped=False) == ref_scoped

            got_unscoped = _reachable(g, [nid], depth, True)
            ref_unscoped = _bfs_reference_without_reach3(g, [nid], depth, True, monkeypatch)
            assert got_unscoped == ref_unscoped, (
                f"unscoped parity mismatch for {nid} depth={depth}: "
                f"{got_unscoped} != {ref_unscoped}"
            )

    # Confirm exact shortest depths for n0 (diamond shortcut puts n3 at depth 1).
    n0 = "pkg/chain.py::n0"
    assert g.reach3[n0]["pkg/chain.py::n1"] == 1
    assert g.reach3[n0]["pkg/chain.py::n3"] == 1  # direct call beats 3-hop path
    assert g.reach3[n0]["pkg/chain.py::n2"] == 2
    assert g.reach3[n0]["pkg/chain.py::n4"] == 2  # via n3 (1 + 1)
    assert g.reach3[n0]["pkg/chain.py::n5"] == 3  # via n4 (2 + 1)
    assert "pkg/loose.py::loose_caller" not in g.reach3[n0]  # repo tier excluded

    # Cycles and self-recursion never include the seed in its own reach3 entry.
    assert "pkg/chain.py::ping" not in g.reach3["pkg/chain.py::ping"]
    assert g.reach3["pkg/chain.py::ping"] == {"pkg/chain.py::pong": 1}
    assert "pkg/chain.py::self_rec" not in g.reach3


def test_reach3_exact_parity_multi_seed_and_seed_calling_seed(state_home, tmp_path, monkeypatch):
    """Multi-seed queries take minimum hop depth across seeds and preserve exact
    parity with networkx/BFS both for disjoint seeds and when one seed calls another."""
    from ctx.callgraph import _load_graph, _reachable

    _write_files(
        tmp_path,
        {
            "ctx.toml": "version = 1\n",
            "m.py": (
                "def s1():\n    return 1\n\n"
                "def s2():\n    return 2\n\n"
                "def bridge():\n    return s1()\n\n"
                "def top():\n    return bridge() + s2()\n\n"
                "def outer():\n    return top()\n\n"
                "def a():\n    return 1\n\n"
                "def b():\n    return a()\n\n"
                "def c():\n    return b()\n"
            ),
        },
    )
    ws = make_ws(tmp_path)
    g = _load_graph(make_store(ws), ws)

    # Disjoint seeds: top is depth 2 from s1 (via bridge) and depth 1 from s2 -> min=1.
    seeds_disjoint = ["m.py::s1", "m.py::s2"]
    for depth in (0, 1, 2, 3, 4):
        got = _reachable(g, seeds_disjoint, depth, False)
        ref = _bfs_reference_without_reach3(g, seeds_disjoint, depth, False, monkeypatch)
        assert got == ref
    assert _reachable(g, seeds_disjoint, 2, False) == {
        "m.py::bridge": 1,
        "m.py::top": 1,
        "m.py::outer": 2,
    }

    # One seed calls another seed: b calls a. Must match networkx/BFS at every depth.
    seeds_linked = ["m.py::a", "m.py::b"]
    for depth in (0, 1, 2, 3, 4):
        got = _reachable(g, seeds_linked, depth, False)
        ref = _bfs_reference_without_reach3(g, seeds_linked, depth, False, monkeypatch)
        assert got == ref
    assert _reachable(g, seeds_linked, 2, False) == {"m.py::b": 1, "m.py::c": 1}


def test_reach3_capped_hub_fallback_and_fast_path(state_home, tmp_path, monkeypatch):
    """High-fan-in hub nodes exceeding cap are recorded in reach3_capped and
    fall back to full BFS with exact results, while non-capped nodes use reach3."""
    from ctx.callgraph import _build_reach3, _load_graph, _reachable, reach_index_stats

    callers_src = "\n\n".join(f"def caller_{i}():\n    return hub()" for i in range(10))
    _write_files(
        tmp_path,
        {
            "ctx.toml": "version = 1\n",
            "hub.py": (
                "def hub():\n    return 1\n\n"
                f"{callers_src}\n\n"
                "def tiny():\n    return 2\n\n"
                "def tiny_user():\n    return tiny()\n"
            ),
        },
    )
    ws = make_ws(tmp_path)
    g = _load_graph(make_store(ws), ws)

    _build_reach3(g, cap=5)
    hub_id = "hub.py::hub"
    tiny_id = "hub.py::tiny"

    assert hub_id in g.reach3_capped
    assert hub_id not in g.reach3
    assert tiny_id in g.reach3
    assert tiny_id not in g.reach3_capped

    stats = reach_index_stats(g)
    assert stats == {"indexed_nodes": 1, "capped_nodes": 1, "max_depth": 3}

    # Hub falls back cleanly and returns all 10 callers.
    hub_reached = _reachable(g, [hub_id], 2, False)
    assert len(hub_reached) == 10
    assert hub_reached == _bfs_reference_without_reach3(g, [hub_id], 2, False, monkeypatch)

    # Prove non-capped seed uses reach3 directly without walking in_edges.
    saved_in_edges = g.in_edges
    g.in_edges = {}
    try:
        assert _reachable(g, [tiny_id], 1, False) == {"hub.py::tiny_user": 1}
    finally:
        g.in_edges = saved_in_edges


def test_reach3_json_cache_round_trip_and_backward_tolerance(state_home, tmp_path):
    """reach3 and reach3_capped survive JSON cache round-trips, warm disk loads
    match cold loads, and legacy JSON without reach3 keys deserializes cleanly."""
    from ctx.callgraph import (
        _build_reach3,
        _graph_from_json,
        _graph_to_json,
        _load_graph,
        _reachable,
        cmd_impact,
    )

    _write_files(
        tmp_path,
        {
            "ctx.toml": "version = 1\n",
            "app.py": (
                "def leaf():\n    return 1\n\n"
                "def mid():\n    return leaf()\n\n"
                "def top():\n    return mid()\n\n"
                "def entry():\n    return top()\n"
            ),
        },
    )
    ws = make_ws(tmp_path)
    store = make_store(ws)

    cold_out = cmd_impact(store, ws, "leaf", depth=3)
    warm_out = cmd_impact(store, ws, "leaf", depth=3)
    assert cold_out == warm_out

    g = _load_graph(store, ws)
    _build_reach3(g, cap=2)  # leaf has 3 callers -> capped; mid has 2 -> indexed
    assert "app.py::leaf" in g.reach3_capped
    assert "app.py::mid" in g.reach3

    raw = json.loads(json.dumps(_graph_to_json(g)))
    g2 = _graph_from_json(raw)
    assert g2.reach3 == g.reach3
    assert g2.reach3_capped == g.reach3_capped
    assert _reachable(g2, ["app.py::leaf"], 3, False) == _reachable(g, ["app.py::leaf"], 3, False)
    assert _reachable(g2, ["app.py::mid"], 2, False) == _reachable(g, ["app.py::mid"], 2, False)

    # Backward tolerance: missing reach3 / reach3_capped keys in cached JSON.
    raw.pop("reach3", None)
    raw.pop("reach3_capped", None)
    legacy = _graph_from_json(raw)
    assert legacy.reach3 == {}
    assert legacy.reach3_capped == set()
    assert _reachable(legacy, ["app.py::leaf"], 3, False) == {
        "app.py::mid": 1,
        "app.py::top": 2,
        "app.py::entry": 3,
    }


# ============================================================================
# Deliverable 2: Cross-Repo API Contracts
# ============================================================================
def test_http_normalization_rules():
    from ctx.api_contracts import normalize_http_method, normalize_http_path

    assert normalize_http_method("get") == "GET"
    assert normalize_http_method("Post") == "POST"
    assert normalize_http_method("all") == "ANY"
    assert normalize_http_method("") == "ANY"

    assert normalize_http_path("/api/users/:id/") == "/api/users/{param}"
    assert normalize_http_path("/api/users/<id>?active=1") == "/api/users/{param}"
    assert normalize_http_path("/api/users/<int:user_id>/") == "/api/users/{param}"
    assert normalize_http_path("/api/users/{user_id}/orders/${orderId}?x=1#frag") == (
        "/api/users/{param}/orders/{param}"
    )
    assert normalize_http_path("https://api.svc:8443/v1/items/:item_id/") == "/v1/items/{param}"
    assert normalize_http_path("${BASE_URL}/v1/items/${id}") == "/v1/items/{param}"
    assert normalize_http_path("/") == "/"
    assert normalize_http_path("/?health=1") == "/"
    assert normalize_http_path("not-a-route") is None


def test_cross_repo_http_polyglot_matching(state_home, tmp_path):
    from ctx.api_contracts import format_contracts_report, scan_contracts

    api_py = tmp_path / "api-py"
    api_go = tmp_path / "api-go"
    api_rs = tmp_path / "api-rs"
    web_ts = tmp_path / "web-ts"

    _write_files(
        api_py,
        {
            "ctx.toml": "version = 1\n",
            "routes.py": (
                "from fastapi import FastAPI, APIRouter\n"
                "app = FastAPI()\n"
                "router = APIRouter(prefix='/v1')\n\n"
                "@router.get('/users/{user_id}')\n"
                "def get_user(user_id: str):\n    return {}\n\n"
                "@app.route('/sessions/<int:sid>', methods=['DELETE'])\n"
                "def del_session(sid):\n    return ''\n\n"
                "@app.get('/internal-only')\n"
                "def internal():\n    return {}\n"
            ),
            "worker.py": (
                "import requests, httpx\n"
                "def sync(item_id, base):\n"
                "    requests.get(f'{base}/go/items/{item_id}?verbose=1')\n"
                "    httpx.post('/ts/hooks')\n"
            ),
        },
    )
    _write_files(
        api_go,
        {
            "ctx.toml": "version = 1\n",
            "server.go": (
                "package main\n"
                "import \"net/http\"\n"
                "func routes(r any, mux *http.ServeMux) {\n"
                "    // r.GET(\"/commented-out\", h)\n"
                "    r.GET(\"/go/items/:id\", getItem)\n"
                "    r.Post(\"/go/orders\", createOrder)\n"
                "    mux.HandleFunc(\"PUT /go/profile/{id}\", updateProfile)\n"
                "    http.HandleFunc(\"/go/legacy\", legacyHandler)\n"
                "    http.Get(\"https://rust.internal/rs/health\")\n"
                "}\n"
            ),
        },
    )
    _write_files(
        api_rs,
        {
            "ctx.toml": "version = 1\n",
            "src/main.rs": (
                "#[get(\"/rs/health\")]\n"
                "async fn health<'a>(x: &'a str) -> &'a str { x }\n"
                "fn router() {\n"
                "    Router::new().route(\"/rs/widgets/:id\", get(get_w).patch(patch_w));\n"
                "}\n"
            ),
        },
    )
    _write_files(
        web_ts,
        {
            "ctx.toml": "version = 1\n",
            "src/server.ts": (
                "// app.get('/fake-commented', handler)\n"
                "app.post('/ts/hooks', handleHook);\n"
            ),
            "src/client.ts": (
                "export async function run(id: string, sid: string, wid: string) {\n"
                "  /* fetch('/block-comment-fake') */\n"
                "  await fetch(`/v1/users/${id}?full=1`);\n"
                "  await fetch('/go/orders', { method: 'POST', body: '{}' });\n"
                "  await axios.delete(`/sessions/${sid}/`);\n"
                "  await client.patch(`/rs/widgets/${wid}`);\n"
                "  await client.put(`/go/profile/${id}`);\n"
                "  await fetch('/missing/endpoint');\n"
                "}\n"
            ),
        },
    )

    ws = make_ws(api_py)
    payload = scan_contracts(ws, extra_repos=[api_go, api_rs, web_ts], kinds=["http"])

    assert payload["schema"] == "ctx.api-contracts/v1"
    assert [r["name"] for r in payload["repos"]] == ["api-py", "api-go", "api-rs", "web-ts"]

    by_id = {c["contract_id"]: c for c in payload["contracts"]}
    # Cross-repo matches across all 4 languages.
    assert by_id["http::GET::/v1/users/{param}"]["status"] == "cross_repo"
    assert by_id["http::DELETE::/sessions/{param}"]["status"] == "cross_repo"
    assert by_id["http::GET::/go/items/{param}"]["status"] == "cross_repo"
    assert by_id["http::POST::/go/orders"]["status"] == "cross_repo"
    assert by_id["http::PUT::/go/profile/{param}"]["status"] == "cross_repo"
    assert by_id["http::GET::/rs/health"]["status"] == "cross_repo"
    assert by_id["http::PATCH::/rs/widgets/{param}"]["status"] == "cross_repo"
    assert by_id["http::POST::/ts/hooks"]["status"] == "cross_repo"

    # Orphans.
    assert by_id["http::GET::/internal-only"]["status"] == "orphan_provider"
    assert by_id["http::ANY::/go/legacy"]["status"] == "orphan_provider"
    assert by_id["http::GET::/rs/widgets/{param}"]["status"] == "orphan_provider"
    assert by_id["http::GET::/missing/endpoint"]["status"] == "orphan_consumer"

    # Comments never produce contracts.
    assert "http::GET::/commented-out" not in by_id
    assert "http::GET::/fake-commented" not in by_id
    assert "http::GET::/block-comment-fake" not in by_id

    summary = payload["summary"]
    assert summary["total"] == len(payload["contracts"])
    assert summary["cross_repo"] == 8
    assert summary["orphan_provider"] == 3
    assert summary["orphan_consumer"] == 1
    assert summary["by_kind"] == {"http": summary["total"]}

    report = format_contracts_report(payload)
    assert "[ctx contracts" in report
    assert "http::GET::/v1/users/{param}" in report


def test_cross_repo_grpc_graphql_and_topic_matching(state_home, tmp_path):
    from ctx.api_contracts import scan_contracts

    proto_repo = tmp_path / "contracts-repo"
    clients_repo = tmp_path / "clients-repo"

    _write_files(
        proto_repo,
        {
            "ctx.toml": "version = 1\n",
            "proto/billing.proto": (
                "syntax = \"proto3\";\n"
                "package acme.billing.v1;\n"
                "service BillingService {\n"
                "  rpc Charge (ChargeReq) returns (ChargeResp) {\n"
                "    option (google.api.http) = { post: \"/v1/charge\" };\n"
                "  }\n"
                "  rpc Refund (RefundReq) returns (RefundResp);\n"
                "}\n"
            ),
            "schema/api.graphql": (
                "type Query {\n"
                "  \"\"\"Lookup a user by ID\"\"\"\n"
                "  user(id: ID!): User\n"
                "  orders(limit: Int): [Order!]!\n"
                "}\n"
                "type Mutation {\n"
                "  createOrder(input: OrderInput!): Order!\n"
                "}\n"
                "type Subscription {\n"
                "  orderUpdated: Order!\n"
                "}\n"
            ),
            "events/producer.py": (
                "def notify(bus):\n"
                "    bus.publish('orders.created', {'id': 1})\n"
                "    bus.emit('audit.orphan', {})\n"
            ),
        },
    )
    _write_files(
        clients_repo,
        {
            "ctx.toml": "version = 1\n",
            "py_client.py": (
                "def bill(ch, req):\n"
                "    stub = BillingServiceStub(ch)\n"
                "    return stub.Charge(req)\n"
            ),
            "go_client.go": (
                "package client\n"
                "func bill(conn any) {\n"
                "    bc := pb.NewBillingServiceClient(conn)\n"
                "    bc.Charge(ctx, req)\n"
                "}\n"
            ),
            "rs_client.rs": (
                "async fn bill() {\n"
                "    let mut bc = BillingServiceClient::connect(\"http://localhost\").await?;\n"
                "    bc.charge(req).await?;\n"
                "}\n"
            ),
            "web.ts": (
                "const billing = new BillingServiceClient('localhost:50051');\n"
                "billing.charge(req);\n"
                "const Q = gql`\n"
                "  query GetUser($id: ID!) {\n"
                "    me: user(id: $id) {\n"
                "      id\n"
                "      email\n"
                "    }\n"
                "  }\n"
                "`;\n"
                "const M = gql`mutation Create($i: OrderInput!) { createOrder(input: $i) { id } }`;\n"
                "bus.subscribe('orders.created', handleOrder);\n"
                "bus.on('ghost.topic', handleGhost);\n"
            ),
            "ops.gql": "subscription Watch { orderUpdated { id status } }\n",
        },
    )

    ws = make_ws(proto_repo)
    payload = scan_contracts(
        ws, extra_repos=[clients_repo], kinds=["grpc", "graphql", "topic"]
    )
    by_id = {c["contract_id"]: c for c in payload["contracts"]}

    # gRPC
    assert by_id["grpc::BillingService.Charge"]["status"] == "cross_repo"
    charge_consumer_files = {s["rel"] for s in by_id["grpc::BillingService.Charge"]["consumers"]}
    assert charge_consumer_files == {"py_client.py", "go_client.go", "rs_client.rs", "web.ts"}
    assert by_id["grpc::BillingService.Refund"]["status"] == "orphan_provider"

    # GraphQL (alias `me: user` resolves to `user`, sub-fields `id`/`email` are not root fields)
    assert by_id["graphql::Query.user"]["status"] == "cross_repo"
    assert by_id["graphql::Mutation.createOrder"]["status"] == "cross_repo"
    assert by_id["graphql::Subscription.orderUpdated"]["status"] == "cross_repo"
    assert by_id["graphql::Query.orders"]["status"] == "orphan_provider"
    assert "graphql::Query.id" not in by_id
    assert "graphql::Query.email" not in by_id

    # Topic
    assert by_id["topic::orders.created"]["status"] == "cross_repo"
    assert by_id["topic::audit.orphan"]["status"] == "orphan_provider"
    assert by_id["topic::ghost.topic"]["status"] == "orphan_consumer"


def test_env_contracts_and_strict_secret_safety(state_home, tmp_path):
    """Env contracts match variable NAMES across repos while NEVER reading raw
    .env/credential files and NEVER emitting secret values anywhere."""
    from ctx.api_contracts import format_contracts_report, scan_contracts

    infra = tmp_path / "infra"
    app = tmp_path / "app"

    secret_values = (
        "EXAMPLE_SECRET_VAL_111",
        "SK_EXAMPLE_DO_NOT_LEAK_222",
        "LIVE_SUPER_SECRET_333",
        "LOCAL_TOKEN_444",
        "NPM_AUTH_SECRET_555",
        "HIDDEN_SECRET_VAL_666",
        "PY_SET_SECRET_777",
        "GO_SET_SECRET_888",
        "JS_SET_SECRET_999",
    )

    _write_files(
        infra,
        {
            "ctx.toml": "version = 1\n",
            ".env.example": (
                "# database config\n"
                "DATABASE_URL=postgres://user:EXAMPLE_SECRET_VAL_111@db/app\n"
                "export STRIPE_KEY=SK_EXAMPLE_DO_NOT_LEAK_222\n"
                "UNUSED_TEMPLATE_KEY=placeholder\n"
            ),
            # Raw secret files that MUST NEVER be read:
            ".env": "LIVE_DB_PASSWORD=LIVE_SUPER_SECRET_333\n",
            ".env.local": "LOCAL_ONLY_TOKEN=LOCAL_TOKEN_444\n",
            ".npmrc": "//registry.npmjs.org/:_authToken=NPM_AUTH_SECRET_555\n",
            "secrets/leak.py": "import os\nos.environ['HIDDEN_KEY'] = 'HIDDEN_SECRET_VAL_666'\n",
            "bootstrap.py": "import os\nos.environ['RUNTIME_FLAG'] = 'PY_SET_SECRET_777'\n",
            "bootstrap.go": 'package main\nimport "os"\nfunc f() { os.Setenv("GO_FLAG", "GO_SET_SECRET_888") }\n',
        },
    )
    _write_files(
        app,
        {
            "ctx.toml": "version = 1\n",
            "db.py": (
                "import os\n"
                "u = os.environ.get('DATABASE_URL')\n"
                "k = os.environ['STRIPE_KEY']\n"
                "f = os.getenv('RUNTIME_FLAG')\n"
            ),
            "web.ts": (
                "const u = process.env.DATABASE_URL;\n"
                "const g = process.env.GO_FLAG;\n"
                "process.env.DEBUG_MODE = 'JS_SET_SECRET_999';\n"
                "if (process.env.DEBUG_MODE === '1') { console.log(u, g); }\n"
            ),
            "worker.go": 'package main\nimport "os"\nfunc f() { _ = os.Getenv("STRIPE_KEY") }\n',
            "main.rs": 'fn main() { let _ = std::env::var("DATABASE_URL"); }\n',
        },
    )

    ws = make_ws(infra)
    payload = scan_contracts(ws, extra_repos=[app], kinds=["env"])
    by_id = {c["contract_id"]: c for c in payload["contracts"]}

    assert by_id["env::DATABASE_URL"]["status"] == "cross_repo"
    assert by_id["env::STRIPE_KEY"]["status"] == "cross_repo"
    assert by_id["env::RUNTIME_FLAG"]["status"] == "cross_repo"
    assert by_id["env::GO_FLAG"]["status"] == "cross_repo"
    assert by_id["env::DEBUG_MODE"]["status"] == "matched"
    assert by_id["env::UNUSED_TEMPLATE_KEY"]["status"] == "orphan_provider"

    # Regression check: no partial-name match from regex backtracking on `process.env.DEBUG_MODE = ...`.
    assert "env::DEBUG_MOD" not in by_id

    # Raw secret files & secret directories were NEVER read.
    assert "env::LIVE_DB_PASSWORD" not in by_id
    assert "env::LOCAL_ONLY_TOKEN" not in by_id
    assert "env::HIDDEN_KEY" not in by_id

    # No secret value and no absolute workspace path ever appears in JSON or report text.
    dumped = json.dumps(payload, sort_keys=True)
    report = format_contracts_report(payload)
    for secret in secret_values:
        assert secret not in dumped, f"secret leaked into JSON: {secret}"
        assert secret not in report, f"secret leaked into report: {secret}"
    assert str(tmp_path) not in dumped
    assert str(tmp_path) not in report


def test_confinement_escapes_ctxignore_and_size_cap(state_home, tmp_path):
    """Symlinks escaping root, .ctxignore rules, and files > 512 KiB are skipped."""
    from ctx.api_contracts import scan_contracts

    outside = tmp_path / "outside"
    _write_files(outside, {"escape.py": "@app.get('/escaped-route')\ndef f(): pass\n"})

    repo = tmp_path / "repo"
    _write_files(
        repo,
        {
            "ctx.toml": "version = 1\n[workspace]\nfollow_symlinks = true\n",
            ".ctxignore": "ignored_dir/**\n.env.template\n",
            "ok.py": "@app.get('/ok')\ndef ok(): pass\n",
            "ignored_dir/skip.py": "@app.get('/ignored')\ndef skip(): pass\n",
            ".env.template": "IGNORED_TMPL_KEY=1\n",
            "huge.py": "# " + ("x" * (513 * 1024)) + "\n@app.get('/too-big')\ndef big(): pass\n",
        },
    )
    (repo / "escape_link.py").symlink_to(outside / "escape.py")

    ws = make_ws(repo)
    payload = scan_contracts(ws)
    ids = {c["contract_id"] for c in payload["contracts"]}
    assert "http::GET::/ok" in ids
    assert "http::GET::/escaped-route" not in ids
    assert "http::GET::/ignored" not in ids
    assert "env::IGNORED_TMPL_KEY" not in ids
    assert "http::GET::/too-big" not in ids


def test_aliases_deduplication_and_cmd_contracts_cli(state_home, tmp_path, capsys):
    """Configured [aliases] are included by default, deduplicated with extra_repos,
    disabled with --no-aliases, and cmd_contracts supports all flags."""
    from ctx.api_contracts import scan_contracts
    from ctx.commands.contracts import cmd_contracts

    api = tmp_path / "api"
    web = tmp_path / "web"

    _write_files(
        api,
        {
            "ctx.toml": 'version = 1\n[aliases]\nweb = "../web"\n',
            "app.py": (
                "@app.get('/v1/ping')\ndef ping(): pass\n"
                "@app.get('/v1/orphan')\ndef orphan(): pass\n"
            ),
        },
    )
    _write_files(
        web,
        {
            "ctx.toml": "version = 1\n",
            "client.ts": "fetch('/v1/ping');\nfetch('/v1/missing');\n",
        },
    )

    ws = make_ws(api)

    # Alias + duplicate extra_repos pointing at the same resolved root -> deduplicated.
    dedup = scan_contracts(ws, extra_repos=[str(web)])
    assert len(dedup["repos"]) == 2
    assert {r["name"] for r in dedup["repos"]} == {"api", "web"}

    # include_aliases=False scans only primary repo.
    solo = scan_contracts(ws, include_aliases=False)
    assert len(solo["repos"]) == 1
    assert solo["summary"]["cross_repo"] == 0

    # cmd_contracts JSON mode with --cross-repo
    ns_cross = Namespace(
        repos=[],
        kind=[],
        orphans=False,
        cross_repo=True,
        no_aliases=False,
        as_json=True,
    )
    assert cmd_contracts(ws, ns_cross) == 0
    out_cross = json.loads(capsys.readouterr().out)
    assert out_cross["schema"] == "ctx.api-contracts/v1"
    assert [c["contract_id"] for c in out_cross["contracts"]] == ["http::GET::/v1/ping"]

    # cmd_contracts text mode with --orphans
    ns_orph = Namespace(
        repos=[],
        kind=["http"],
        orphans=True,
        cross_repo=False,
        no_aliases=False,
        as_json=False,
    )
    assert cmd_contracts(ws, ns_orph) == 0
    txt = capsys.readouterr().out
    assert "http::GET::/v1/orphan" in txt
    assert "http::GET::/v1/missing" in txt
    assert "http::GET::/v1/ping" not in txt

    # Invalid kind returns exit code 2.
    ns_bad = Namespace(
        repos=[],
        kind=["not-a-kind"],
        orphans=False,
        cross_repo=False,
        no_aliases=False,
        as_json=False,
    )
    assert cmd_contracts(ws, ns_bad) == 2
    assert "unknown contract kind" in capsys.readouterr().err


def test_js_regex_no_exponential_redos():
    """JS/TS quote regexes and full extractors finish linearly (<0.05s) on
    adversarial unclosed-quote escape runs of n=50000."""
    import time

    from ctx.api_contracts import (
        _JS_CONSUMER_RE,
        _JS_FETCH_RE,
        _JS_PROVIDER_RE,
        ALL_KINDS,
        _extract_js,
    )

    n = 50000
    regex_cases = [
        (_JS_FETCH_RE, 'fetch("' + "\\a" * n),
        (_JS_FETCH_RE, "fetch('" + "\\a" * n),
        (_JS_FETCH_RE, "fetch(`" + "\\a" * n),
        (_JS_PROVIDER_RE, 'app.get("' + "\\a" * n),
        (_JS_CONSUMER_RE, 'axios.post("' + "\\a" * n),
    ]
    for rx, payload in regex_cases:
        t0 = time.perf_counter()
        matches = list(rx.finditer(payload))
        elapsed = time.perf_counter() - t0
        assert matches == []
        assert elapsed < 0.05, f"{rx.pattern[:40]} took {elapsed:.4f}s on n={n}"

    # Full _extract_js must also stay fast on the same ReDoS payload.
    t0 = time.perf_counter()
    sites = _extract_js("repo", "bad.ts", 'fetch("' + "\\a" * n, frozenset(ALL_KINDS))
    elapsed = time.perf_counter() - t0
    assert sites == []
    assert elapsed < 0.2, f"_extract_js took {elapsed:.4f}s on n={n}"

    # Valid escaped strings across all three quote types still extract normally.
    valid = (
        'app.get("/v1/a", h);\n'
        "fetch('/v1/b');\n"
        "axios.post(`/v1/c/${id}`);\n"
    )
    ids = {s.contract_id for s in _extract_js("repo", "ok.ts", valid, frozenset({"http"}))}
    assert ids == {"http::GET::/v1/a", "http::GET::/v1/b", "http::POST::/v1/c/{param}"}


def test_secret_tokens_redacted_in_contract_id_and_scan_contracts_api(state_home, tmp_path, capsys):
    """Secrets in URLs (including Slack webhooks before host stripping and
    tokens embedded after `_`) never leak into contract_id, raw, Python
    scan_contracts() output, or CLI output."""
    import dataclasses

    from ctx.api_contracts import (
        format_contracts_report,
        normalize_http_path,
        scan_contracts,
    )
    from ctx.commands.contracts import cmd_contracts

    slack_secret = "AbCdEfGhIjKlMnOpQrStUvWx"
    slack_rel_secret = "ZyXwVuTsRqPoNmLkJiHgFeDc"
    gh_tok = "ghp_1234567890abcdefghij1234567890"
    gh_topic_tok = "ghp_0987654321zyxwvutsrq9876543210"
    stripe_tok = "sk_live_1234567890abcdef"
    ant_tok = "sk-ant-1234567890abcdef"
    aws_tok = "AKIAIOSFODNN7EXAMPLE"
    url_pass = "SuperSecretPass99"
    query_tok = "sk_live_9999888877776666"

    # Direct normalize_http_path redacts Slack webhooks BEFORE host stripping.
    slack_url = f"https://hooks.slack.com/services/T12345678/B87654321/{slack_secret}"
    norm_slack = normalize_http_path(slack_url)
    assert norm_slack is not None
    assert "[ctx:redacted:slack-token:" in norm_slack
    for frag in ("T12345678", "B87654321", slack_secret):
        assert frag not in norm_slack

    # Direct normalize_http_path redacts relative Slack webhook paths too.
    norm_rel_slack = normalize_http_path(f"/services/T99999999/B88888888/{slack_rel_secret}")
    assert norm_rel_slack is not None
    assert "[ctx:redacted:slack-token:" in norm_rel_slack
    for frag in ("T99999999", "B88888888", slack_rel_secret):
        assert frag not in norm_rel_slack

    repo = tmp_path / "svc"
    _write_files(
        repo,
        {
            "ctx.toml": "version = 1\n",
            "client.ts": (
                f'await fetch("{slack_url}", {{ method: "POST" }});\n'
                f'await fetch("/services/T99999999/B88888888/{slack_rel_secret}", {{ method: "POST" }});\n'
                f'await fetch("https://api.example.com/v1/tok_{gh_tok}");\n'
                f'await axios.get("/v1/pay_{stripe_tok}");\n'
                f'await client.post("/v1/ai_{ant_tok}");\n'
                f'await fetch("https://admin:{url_pass}@api.example.com/v1/profile");\n'
                f'await fetch("https://api.example.com/v1/search?api_key={query_tok}");\n'
                f'bus.publish("evt_{gh_topic_tok}");\n'
            ),
            "worker.py": (
                "import requests\n"
                f'requests.post("{slack_url}")\n'
                f'requests.get("https://api.example.com/v1/aws_{aws_tok}")\n'
            ),
        },
    )

    ws = make_ws(repo)
    payload = scan_contracts(ws, kinds=["http", "topic"])
    dumped = json.dumps(payload, sort_keys=True)
    report = format_contracts_report(payload)

    # CLI text and JSON modes as well.
    ns_json = Namespace(
        repos=[], kind=["http", "topic"], orphans=False, cross_repo=False, no_aliases=True, as_json=True
    )
    assert cmd_contracts(ws, ns_json) == 0
    cli_json = capsys.readouterr().out

    ns_txt = Namespace(
        repos=[], kind=["http", "topic"], orphans=False, cross_repo=False, no_aliases=True, as_json=False
    )
    assert cmd_contracts(ws, ns_txt) == 0
    cli_txt = capsys.readouterr().out

    forbidden = (
        "T12345678",
        "B87654321",
        slack_secret,
        "T99999999",
        "B88888888",
        slack_rel_secret,
        gh_tok,
        gh_topic_tok,
        stripe_tok,
        ant_tok,
        aws_tok,
        url_pass,
        query_tok,
    )
    for surface_name, text in (
        ("scan_contracts JSON", dumped),
        ("format_contracts_report", report),
        ("CLI --json", cli_json),
        ("CLI text", cli_txt),
    ):
        for secret in forbidden:
            assert secret not in text, f"{secret} leaked into {surface_name}: {text}"

    # Verify Slack webhook contract_id is redacted and URL-credential route still resolves.
    ids = {c["contract_id"] for c in payload["contracts"]}
    assert any(cid.startswith("http::POST::/[ctx:redacted:slack-token:") for cid in ids), ids
    assert any(cid.startswith("http::POST::/services/[ctx:redacted:slack-token:") for cid in ids), ids
    assert "http::GET::/v1/profile" in ids
    assert "http::GET::/v1/search" in ids

    # Respect `[redaction] enabled = false` switch when explicitly disabled.
    ws_off = dataclasses.replace(
        ws,
        config=dataclasses.replace(
            ws.config,
            redaction=dataclasses.replace(ws.config.redaction, enabled=False),
        ),
    )
    unredacted = json.dumps(scan_contracts(ws_off, kinds=["http"]))
    assert aws_tok in unredacted


def test_nested_repo_subdirectories_deduplicated_no_fake_cross_repo(state_home, tmp_path):
    """Nested --repo subdirectories (in either order) are deduplicated to the
    outermost root so files are never double-scanned to fabricate cross_repo."""
    from ctx.api_contracts import scan_contracts

    mono = tmp_path / "monorepo"
    _write_files(
        mono,
        {
            "ctx.toml": "version = 1\n",
            "services/api/routes.py": (
                "@app.get('/v1/items')\n"
                "def list_items():\n    return []\n"
            ),
            "services/web/client.ts": "fetch('/v1/items');\n",
        },
    )
    sibling = tmp_path / "monorepo-ext"
    _write_files(
        sibling,
        {
            "ctx.toml": "version = 1\n",
            "ext.ts": "fetch('/v1/items');\n",
        },
    )

    # 1. Extra --repo points to subdirectories inside primary repo -> skipped.
    ws_mono = make_ws(mono)
    p1 = scan_contracts(
        ws_mono,
        extra_repos=[mono / "services/api", mono / "services/web"],
        kinds=["http"],
        include_aliases=False,
    )
    assert [r["name"] for r in p1["repos"]] == ["monorepo"]
    assert p1["repos"][0]["files_scanned"] == 2
    assert p1["summary"]["cross_repo"] == 0
    assert p1["summary"]["matched"] == 1
    assert p1["contracts"][0]["status"] == "matched"

    # 2. Reverse order: primary is inner subdir, extra --repo is enclosing parent -> keep outermost.
    ws_inner = make_ws(mono / "services/api")
    p2 = scan_contracts(
        ws_inner,
        extra_repos=[mono],
        kinds=["http"],
        include_aliases=False,
    )
    assert [r["name"] for r in p2["repos"]] == ["monorepo"]
    assert p2["repos"][0]["files_scanned"] == 2
    assert p2["summary"]["cross_repo"] == 0
    assert p2["summary"]["matched"] == 1

    # 3. Multiple inner subdirs listed before their enclosing parent alongside a separate repo.
    ws_ext = make_ws(sibling)
    p3 = scan_contracts(
        ws_ext,
        extra_repos=[mono / "services/api", mono / "services/web", mono],
        kinds=["http"],
        include_aliases=False,
    )
    assert [r["name"] for r in p3["repos"]] == ["monorepo-ext", "monorepo"]
    # Real cross_repo between monorepo-ext and monorepo (and monorepo scanned once).
    assert p3["repos"][1]["files_scanned"] == 2
    assert p3["summary"]["cross_repo"] == 1


def test_format_contracts_report_header_matches_filtered_summary(state_home, tmp_path, capsys):
    """format_contracts_report header counts and `by kind` match
    filter_contracts_payload()['summary'] and `--json` identically under
    --orphans, --cross-repo, and combined filters."""
    from ctx.api_contracts import (
        filter_contracts_payload,
        format_contracts_report,
        scan_contracts,
    )
    from ctx.commands.contracts import cmd_contracts

    api = tmp_path / "api"
    web = tmp_path / "web"
    _write_files(
        api,
        {
            "ctx.toml": 'version = 1\n[aliases]\nweb = "../web"\n',
            "app.py": (
                "@app.get('/v1/shared')\ndef shared(): pass\n"
                "@app.get('/v1/local')\ndef local(): pass\n"
                "@app.get('/v1/orphan-p')\ndef orphan_p(): pass\n"
                "def call_local(requests):\n    requests.get('/v1/local')\n"
                "def pub(bus):\n    bus.publish('orders.done')\n"
            ),
        },
    )
    _write_files(
        web,
        {
            "ctx.toml": "version = 1\n",
            "client.ts": (
                "fetch('/v1/shared');\n"
                "fetch('/v1/orphan-c');\n"
                "bus.subscribe('ghost.ev');\n"
            ),
        },
    )

    ws = make_ws(api)
    payload = scan_contracts(ws, kinds=["http", "topic"])

    for only_orphans, only_cross_repo in (
        (False, False),
        (True, False),
        (False, True),
        (True, True),
    ):
        filtered = filter_contracts_payload(
            payload,
            only_orphans=only_orphans,
            only_cross_repo=only_cross_repo,
        )
        s = filtered["summary"]
        report = format_contracts_report(
            payload,
            only_orphans=only_orphans,
            only_cross_repo=only_cross_repo,
        )
        header = report.splitlines()[0]
        expected_fragment = (
            f"total {s['total']} · cross_repo {s['cross_repo']} · "
            f"matched {s['matched']} · orphan_provider {s['orphan_provider']} · "
            f"orphan_consumer {s['orphan_consumer']}"
        )
        assert expected_fragment in header, (only_orphans, only_cross_repo, header, s)

        if s["by_kind"]:
            expected_kinds = " · ".join(f"{k} {v}" for k, v in sorted(s["by_kind"].items()))
            assert f"  by kind: {expected_kinds}" in report
        else:
            assert "  by kind:" not in report

        # Confirm CLI text header matches CLI --json summary identically.
        ns_json = Namespace(
            repos=[],
            kind=["http", "topic"],
            orphans=only_orphans,
            cross_repo=only_cross_repo,
            no_aliases=False,
            as_json=True,
        )
        assert cmd_contracts(ws, ns_json) == 0
        cli_summary = json.loads(capsys.readouterr().out)["summary"]
        assert cli_summary == s

        ns_txt = Namespace(
            repos=[],
            kind=["http", "topic"],
            orphans=only_orphans,
            cross_repo=only_cross_repo,
            no_aliases=False,
            as_json=False,
        )
        assert cmd_contracts(ws, ns_txt) == 0
        cli_header = capsys.readouterr().out.splitlines()[0]
        assert expected_fragment in cli_header

