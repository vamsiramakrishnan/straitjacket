"""straitjacket / ctx-harness: local context containment for coding agents."""

__version__ = "1.10.0"

POLICY_VERSION = "default/v1"
DEFAULT_CAPTURE_BYTES = 64 * 1024 * 1024


class CtxError(Exception):
    """Base exception for all Straitjacket / ctx domain errors."""


__all__ = [
    "__version__",
    "POLICY_VERSION",
    "CtxError",
    "ToolSession",
    "CommandResult",
]


def __getattr__(name: str):
    """Lazy top-level SDK exports so hot-path modules (ctx.hook) pay zero import cost."""
    if name == "ToolSession":
        from ctx.sdk import ToolSession

        return ToolSession
    if name == "CommandResult":
        from ctx.toolresult import CommandResult

        return CommandResult
    raise AttributeError(f"module 'ctx' has no attribute {name!r}")
