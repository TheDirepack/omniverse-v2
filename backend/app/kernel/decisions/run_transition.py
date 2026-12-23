from __future__ import annotations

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


def legal_transition(current: str, target: str) -> bool:
    return target in LEGAL_TRANSITIONS.get(current, frozenset())
