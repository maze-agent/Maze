"""Invocation recovery state local to a single worker attempt."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field


class InvocationError(ValueError):
    """Final, sanitized failure. A task replay must not repeat the call."""

    def __init__(self, reason: str, message: str | None = None):
        super().__init__(message or f"Model invocation failed ({reason})")
        self.reason = reason


@dataclass
class InvocationState:
    attempt: int = 1
    enabled: bool = True
    remaining: int = 1
    deadline: float | None = None
    backoff: float = 0.0
    calls: int = 0
    events: list[dict] = field(default_factory=list)


_current: ContextVar[InvocationState | None] = ContextVar("maze_invocation", default=None)


def invocation_state() -> InvocationState:
    return _current.get() or InvocationState()


@contextmanager
def invocation_scope(policy: dict | None):
    state = InvocationState(**(policy or {}))
    token = _current.set(state)
    try:
        yield state
    finally:
        _current.reset(token)


def next_token_budget(current: int, limit: int | None, available: int | None) -> int:
    """Never cross a known limit. Do not expand an unbounded request blindly."""
    bounds = [x for x in (limit, available) if type(x) is int]
    return min(current * 2, *bounds) if bounds else current


def retried_invocation(trace: dict | None) -> bool:
    if not isinstance(trace, dict):
        return False
    events = trace.get("invocations")
    return isinstance(events, list) and any(
        isinstance(event, dict) and event.get("retried") for event in events
    )
