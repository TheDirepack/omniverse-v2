# Stable boundary diagnostics are intentionally explicit.
# ruff: noqa: TRY003

from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.kernel.decisions.evidence import EvidenceRecord
from app.v2.contracts import StructuredProposal
from app.v2.domain import GraphEdge, ensure_valid_graph
from app.v2.models import EvidenceFragment, Source, SourceRevision


def _stable(prefix: str, *parts: object) -> str:
    raw = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
    return f"{prefix}-{hashlib.sha256(raw.encode()).hexdigest()[:24]}"


def _scoped_model_id(kind: str, workspace_id: str, model_id: str) -> str:
    return _stable(kind, workspace_id, model_id)


def _resolve_fragment_id(session: Session, model_id: str, content_hash: str) -> str:
    existing = session.get(EvidenceFragment, model_id)
    if existing is None or existing.content_hash == content_hash:
        return model_id
    return _stable("fragment", content_hash)


class EvidenceEligibilityError(ValueError):
    pass


class AgentOutputError(ValueError):
    pass


_EVIDENCE_REASON_MESSAGES = {
    "UNKNOWN_EVIDENCE": "proposal references unknown evidence",
    "QUALIFIER_MUST_PRESERVE_LIMITATION": (
        "qualifier evidence must preserve its limitation"
    ),
    "QUALIFIER_REQUIRES_VALUE": "qualifier evidence requires a preserved value",
    "INELIGIBLE_SUPPORT_ROLE": "evidence is not eligible support",
    "WORLD_OUT_OF_SCOPE": "evidence world is out of scope",
    "CONTINUITY_OUT_OF_SCOPE": "evidence continuity is out of scope",
    "ERA_OUT_OF_SCOPE": "evidence era is out of scope",
    "BRANCH_OUT_OF_SCOPE": "evidence branch is out of scope",
    "CONDITIONS_OUT_OF_SCOPE": "evidence conditions is out of scope",
    "SUBJECT_OUT_OF_SCOPE": "evidence subject is out of scope",
    "CONTRADICTION_ROLE_MISMATCH": "contradicting link has the wrong role",
}


def _evidence_records(
    evidence: dict[str, dict[str, Any]],
) -> dict[str, EvidenceRecord]:
    return {
        evidence_id: EvidenceRecord(
            evidence_id=evidence_id,
            support_role=str(item.get("support_role") or ""),
            world_id=str(item.get("world_id") or ""),
            subject_ids=tuple(item.get("subject_ids", ())),
            continuity=str(item.get("continuity") or ""),
            era_or_timepoint=str(item.get("era_or_timepoint") or ""),
            branch_id=item.get("branch_id"),
            conditions=tuple(item.get("conditions", ())),
        )
        for evidence_id, item in evidence.items()
    }


def _promotion_error_message(reasons: tuple[str, ...]) -> str:
    if "PROPOSAL_OUT_OF_SCOPE" in reasons:
        return "proposal scope is outside the run target"
    for reason in reasons:
        if reason in _EVIDENCE_REASON_MESSAGES:
            return _EVIDENCE_REASON_MESSAGES[reason]
    if "NO_SUPPORTING_SOURCES" in reasons:
        return "promotion requires supporting sources"
    if "UNRESOLVED_SOURCE" in reasons:
        return "promotion cites an unresolved source"
    if "INELIGIBLE_SOURCE_CLASS" in reasons:
        return "ineligible source class for promotion"
    if "HIGH_IMPACT_NEEDS_INDEPENDENT_SUPPORT" in reasons:
        return "high-impact field requires independent support"
    return "evidence is not eligible support"


def _proposal_in_target_scope(proposal: StructuredProposal, target_scope: dict) -> bool:
    return not any(
        (
            sorted(proposal.scope.conditions)
            if key == "conditions"
            else getattr(proposal.scope, key)
        )
        != value
        for key, value in target_scope.items()
    )


def validate_relationship_graph(
    edges: tuple[tuple[str, str, str], ...], audit_by_id: dict[str, Any]
) -> None:
    if len(audit_by_id) != len(set(audit_by_id)):
        raise ValueError("duplicate relationship audit")
    ensure_valid_graph(tuple(GraphEdge(*edge) for edge in edges))


def independent_support_count(
    session: Session, source_revision_ids: tuple[str, ...]
) -> int:
    rows = session.execute(
        select(SourceRevision, Source)
        .join(Source)
        .where(SourceRevision.id.in_(source_revision_ids))
    ).all()
    return len(
        {
            (revision.content_hash, source.lineage_id or source.id)
            for revision, source in rows
        }
    )
