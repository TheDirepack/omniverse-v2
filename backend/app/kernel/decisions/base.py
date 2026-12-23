from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Decision:
    """One placement produced by a decision model.

    ``subject_id`` names the item being placed. ``destination`` is where that
    item goes in this pass, such as ``CANON``, ``SUPPORT``, or ``GAP``.
    ``reasons`` are stable codes, never free-form model text.
    """

    model: str
    outcome: str
    allowed: bool
    reasons: tuple[str, ...] = ()
    subject_id: str = ""
    destination: str = ""
