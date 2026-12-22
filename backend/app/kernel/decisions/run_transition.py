from __future__ import annotations

from app.kernel.decisions.base import Decision

LEGAL_TRANSITIONS: dict[str, frozenset[str]] = {
    "PENDING": frozenset({"RUNNING", "CANCELLING", "CANCELLED"}),
    "RUNNING": frozenset(
        {
            "WAITING_RETRY",
            "WAITING_INPUT",
            "CANCELLING",
            "CANCELLED",
            "SUCCEEDED",
            "FAILED",
        }
    ),
    "WAITING_RETRY": frozenset({"RUNNING", "CANCELLING", "CANCELLED", "FAILED"}),
    "WAITING_INPUT": frozenset({"RUNNING", "CANCELLING", "CANCELLED", "FAILED"}),
    "CANCELLING": frozenset({"CANCELLED", "FAILED"}),
    "CANCELLED": frozenset(),
    "SUCCEEDED": frozenset(),
    "FAILED": frozenset(),
}

TERMINAL_STATUSES = frozenset({"CANCELLED", "SUCCEEDED", "FAILED"})


def legal_transition(current: str, target: str) -> bool:
    return target in LEGAL_TRANSITIONS.get(current, frozenset())


def decide_run_transition(current: str, target: str) -> Decision:
    if current == target:
        return Decision(
            model="run_transition",
            outcome="NOOP",
            allowed=True,
            reasons=("ALREADY_IN_TARGET",),
        )
    if current not in LEGAL_TRANSITIONS:
        return Decision(
            model="run_transition",
            outcome="REJECT",
            allowed=False,
            reasons=("UNKNOWN_STATUS",),
        )
    if legal_transition(current, target):
        return Decision(
            model="run_transition",
            outcome="TRANSITION",
            allowed=True,
            reasons=(f"{current}->{target}",),
        )
    reason = (
        "TERMINAL_STATUS"
        if current in TERMINAL_STATUSES
        else f"ILLEGAL_{current}_TO_{target}"
    )
    return Decision(
        model="run_transition",
        outcome="REJECT",
        allowed=False,
        reasons=(reason,),
    )
