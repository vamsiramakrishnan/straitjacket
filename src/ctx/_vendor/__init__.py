"""Vendored SCIP protobuf bindings (M-K4).

scip_pb2.py is generated from scip.proto (github.com/scip-code/scip v0.10.0,
formerly sourcegraph/scip; committed alongside) with protoc. See
THIRD_PARTY_NOTICES.md for origin, version, and Apache-2.0 licence text.
Regenerate after a proto bump:
    python -m grpc_tools.protoc -I. --python_out=. scip.proto
Runtime needs only the protobuf lib (the [scip] extra); absence costs
nothing (the ingester probes and degrades)."""
