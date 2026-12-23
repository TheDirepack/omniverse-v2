from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.kernel.decisions.acquisition import (
    AcquisitionUrlInputs,
    decide_acquisition_url,
)
from app.kernel.decisions.audit import AuditAggregationInputs, decide_audit_aggregation
from app.kernel.decisions.completion import CompletionInputs, decide_completion
from app.kernel.decisions.evidence import (
    EvidenceEligibilityInputs,
    EvidenceRecord,
    ResearchScopeView,
    decide_evidence_eligibility,
)
from app.kernel.decisions.gap_loop import GapLoopInputs, decide_gap_loop
from app.kernel.decisions.promotion import (
    PromotionInputs,
    SourceRef,
    decide_promotion,
    decide_source_policy,
)
from app.kernel.decisions.routing import RouteCandidateInputs, decide_route_candidate
from app.kernel.decisions.run_transition import decide_run_transition, legal_transition
from app.kernel.decisions.source_strategy import (
    SourceStrategyInputs,
    decide_source_strategy,
)


def _scope() -> ResearchScopeView:
    return ResearchScopeView(
        world_id="w1",
        subject_ids=("subject",),
        continuity="prime",
        era_or_timepoint="era-1",
        conditions=("prototype",),
        branch_id="main",
    )


def _evidence(**overrides: object) -> EvidenceRecord:
    payload = {
        "evidence_id": "e1",
        "support_role": "SUPPORTS",
        "world_id": "w1",
        "subject_ids": ("subject",),
        "continuity": "prime",
        "era_or_timepoint": "era-1",
        "branch_id": "main",
        "conditions": ("prototype",),
    }
    payload.update(overrides)
    return EvidenceRecord(**payload)  # type: ignore[arg-type]


@pytest.mark.unit
def test_run_transition_rejects_terminal_and_illegal_moves() -> None:
    assert legal_transition("PENDING", "RUNNING")
    assert decide_run_transition("RUNNING", "SUCCEEDED").allowed
    rejected = decide_run_transition("SUCCEEDED", "RUNNING")
    assert not rejected.allowed
    assert rejected.reasons == ("TERMINAL_STATUS",)
    assert not decide_run_transition("PENDING", "SUCCEEDED").allowed


@pytest.mark.unit
def test_evidence_eligibility_requires_scope_and_support_role() -> None:
    eligible = decide_evidence_eligibility(
        EvidenceEligibilityInputs(
            scope=_scope(),
            supporting_ids=("e1",),
            contradicting_ids=(),
            evidence={"e1": _evidence()},
        )
    )
    assert eligible.allowed
    contradicted = decide_evidence_eligibility(
        EvidenceEligibilityInputs(
            scope=_scope(),
            supporting_ids=("e1",),
            contradicting_ids=(),
            evidence={"e1": _evidence(support_role="CONTRADICTS")},
        )
    )
    assert "INELIGIBLE_SUPPORT_ROLE" in contradicted.reasons
    wrong_scope = decide_evidence_eligibility(
        EvidenceEligibilityInputs(
            scope=_scope(),
            supporting_ids=("e1",),
            contradicting_ids=(),
            evidence={"e1": _evidence(continuity="alternate")},
        )
    )
    assert "CONTINUITY_OUT_OF_SCOPE" in wrong_scope.reasons


@pytest.mark.unit
def test_qualifier_support_requires_preserved_limitation_field() -> None:
    record = _evidence(support_role="QUALIFIES")
    accepted = decide_evidence_eligibility(
        EvidenceEligibilityInputs(
            scope=_scope(),
            supporting_ids=("e1",),
            contradicting_ids=(),
            evidence={"e1": record},
            field_name="qualifier",
            field_value="prototype",
        )
    )
    assert accepted.allowed
    rejected = decide_evidence_eligibility(
        EvidenceEligibilityInputs(
            scope=_scope(),
            supporting_ids=("e1",),
            contradicting_ids=(),
            evidence={"e1": record},
            field_name="effect",
            field_value="bends spacetime",
        )
    )
    assert "QUALIFIER_MUST_PRESERVE_LIMITATION" in rejected.reasons


@pytest.mark.unit
def test_source_policy_and_promotion_require_independent_high_impact_support() -> None:
    rejected = decide_source_policy(
        (
            SourceRef("s1", "PRIMARY", "same"),
            SourceRef("s2", "SECONDARY", "same"),
        ),
        high_impact=True,
    )
    assert not rejected.allowed
    empty_sources = decide_source_policy((), high_impact=False)
    assert not empty_sources.allowed
    assert "NO_SUPPORTING_SOURCES" in empty_sources.reasons
    promotion = decide_promotion(
        PromotionInputs(
            field_name="output",
            field_value="40 MW",
            audit_verdict="ACCEPT",
            contradicting_ids=(),
            evidence=EvidenceEligibilityInputs(
                scope=_scope(),
                supporting_ids=("e1",),
                contradicting_ids=(),
                evidence={"e1": _evidence()},
                field_name="output",
                field_value="40 MW",
            ),
            sources=(SourceRef("s1", "PRIMARY", "one"),),
            high_impact=True,
        )
    )
    assert not promotion.allowed
    assert "HIGH_IMPACT_NEEDS_INDEPENDENT_SUPPORT" in promotion.reasons


@pytest.mark.unit
def test_completion_requires_resolved_questions_and_provenance() -> None:
    complete = decide_completion(
        CompletionInputs(
            planned_question_ids=frozenset({"q1", "q2"}),
            resolved_question_ids=frozenset({"q1", "q2"}),
            provenance_rate=1.0,
            unresolved_invalidating_conflicts=0,
            unresolved_audit_decisions=0,
            duplicate_promotions=0,
            accepted_or_reused_canon=True,
        )
    )
    assert complete.outcome == "COMPLETE"
    partial = decide_completion(
        CompletionInputs(
            planned_question_ids=frozenset({"q1", "q2"}),
            resolved_question_ids=frozenset({"q1"}),
            provenance_rate=1.0,
            unresolved_invalidating_conflicts=0,
            unresolved_audit_decisions=0,
            duplicate_promotions=0,
            accepted_or_reused_canon=True,
        )
    )
    assert partial.outcome == "PARTIAL"
    assert partial.reasons == ("PLANNED_QUESTIONS_UNRESOLVED",)
    empty = decide_completion(
        CompletionInputs(
            planned_question_ids=frozenset(),
            resolved_question_ids=frozenset(),
            provenance_rate=1.0,
            unresolved_invalidating_conflicts=0,
            unresolved_audit_decisions=0,
            duplicate_promotions=0,
        )
    )
    assert empty.outcome == "PARTIAL"
    assert "NO_ACCEPTED_CANON" in empty.reasons


@pytest.mark.unit
def test_audit_aggregation_uses_worst_field_verdict() -> None:
    accepted = decide_audit_aggregation(
        AuditAggregationInputs(
            field_verdicts=("ACCEPT", "ACCEPT"), required_field_count=2
        )
    )
    assert accepted.outcome == "ACCEPT"
    contradicted = decide_audit_aggregation(
        AuditAggregationInputs(
            field_verdicts=("ACCEPT", "CONTRADICTED"), required_field_count=2
        )
    )
    assert contradicted.outcome == "CONTRADICTED"
    missing = decide_audit_aggregation(
        AuditAggregationInputs(field_verdicts=("ACCEPT",), required_field_count=2)
    )
    assert missing.reasons == ("MISSING_FIELD_VERDICTS",)


@pytest.mark.unit
def test_source_strategy_prefers_wiki_and_can_block_external_recovery() -> None:
    pending = decide_source_strategy(
        SourceStrategyInputs(
            wiki_qualified=True,
            pending_wiki_pages=2,
            wiki_discovery_attempted=True,
            external_recovery_allowed=True,
        )
    )
    assert pending.outcome == "USE_WIKI_INVENTORY"
    discover = decide_source_strategy(
        SourceStrategyInputs(
            wiki_qualified=False,
            pending_wiki_pages=0,
            wiki_discovery_attempted=False,
            external_recovery_allowed=True,
        )
    )
    assert discover.outcome == "DISCOVER_WIKI"
    blocked = decide_source_strategy(
        SourceStrategyInputs(
            wiki_qualified=True,
            pending_wiki_pages=0,
            wiki_discovery_attempted=True,
            external_recovery_allowed=False,
        )
    )
    assert blocked.outcome == "STOP_WIKI_ONLY"


@pytest.mark.unit
def test_route_candidate_skips_capability_window_and_cooldown_failures() -> None:
    now = datetime.now(timezone.utc)
    eligible = decide_route_candidate(
        RouteCandidateInputs(
            supports_tools=True,
            supports_structured=True,
            supports_text=True,
            context_window=40_000,
            provider_kind="OPENAI",
            output_tokens=1_000,
            require_tools=False,
            require_structured=True,
            require_text=True,
            input_tokens=8_000,
            cooldown_until=None,
            now=now,
            adapter_available=True,
            credential_count=1,
        )
    )
    assert eligible.allowed
    cooled = decide_route_candidate(
        RouteCandidateInputs(
            supports_tools=True,
            supports_structured=True,
            supports_text=True,
            context_window=40_000,
            provider_kind="OPENAI",
            output_tokens=1_000,
            require_tools=False,
            require_structured=True,
            require_text=True,
            input_tokens=8_000,
            cooldown_until=now + timedelta(minutes=5),
            now=now,
            adapter_available=True,
            credential_count=1,
        )
    )
    assert cooled.reasons == ("CANDIDATE_COOLDOWN",)
    too_small = decide_route_candidate(
        RouteCandidateInputs(
            supports_tools=True,
            supports_structured=True,
            supports_text=True,
            context_window=4_000,
            provider_kind="OPENAI",
            output_tokens=1_000,
            require_tools=False,
            require_structured=True,
            require_text=True,
            input_tokens=8_000,
            cooldown_until=None,
            now=now,
            adapter_available=True,
            credential_count=1,
        )
    )
    assert too_small.reasons == ("CONTEXT_WINDOW",)


@pytest.mark.unit
def test_gap_loop_continues_only_while_actionable_and_under_limit() -> None:
    cont = decide_gap_loop(
        GapLoopInputs(
            outcome="PARTIAL",
            unresolved_question_ids=frozenset({"q2"}),
            rejected_at_verify=False,
            loop_count=0,
            max_gap_loops=1,
        )
    )
    assert cont.outcome == "CONTINUE"
    limited = decide_gap_loop(
        GapLoopInputs(
            outcome="PARTIAL",
            unresolved_question_ids=frozenset({"q2"}),
            rejected_at_verify=False,
            loop_count=1,
            max_gap_loops=1,
        )
    )
    assert limited.outcome == "RECORD_UNKNOWNS"


@pytest.mark.unit
def test_acquisition_url_blocks_private_and_non_http_targets() -> None:
    allowed = decide_acquisition_url(
        AcquisitionUrlInputs(
            url="https://example.test/page", resolved_addresses=("1.1.1.1",)
        )
    )
    assert allowed.allowed
    google_dns = decide_acquisition_url(
        AcquisitionUrlInputs(
            url="https://dns.google/resolve", resolved_addresses=("8.8.8.8",)
        )
    )
    assert google_dns.allowed
    multicast = decide_acquisition_url(
        AcquisitionUrlInputs(
            url="http://224.0.0.1/group", resolved_addresses=("224.0.0.1",)
        )
    )
    assert multicast.reasons == ("NON_PUBLIC_ADDRESS",)
    ipv6_multicast = decide_acquisition_url(
        AcquisitionUrlInputs(
            url="http://[ff02::1]/group", resolved_addresses=("ff02::1",)
        )
    )
    assert ipv6_multicast.reasons == ("NON_PUBLIC_ADDRESS",)
    localhost_dot = decide_acquisition_url(
        AcquisitionUrlInputs(
            url="http://localhost./", resolved_addresses=("127.0.0.1",)
        )
    )
    assert localhost_dot.reasons == ("LOOPBACK_HOST",)
    blocked = decide_acquisition_url(
        AcquisitionUrlInputs(
            url="http://127.0.0.1/secret", resolved_addresses=("127.0.0.1",)
        )
    )
    assert blocked.reasons == ("NON_PUBLIC_ADDRESS",)
    scheme = decide_acquisition_url(AcquisitionUrlInputs(url="file:///etc/passwd"))
    assert scheme.reasons == ("SCHEME_NOT_ALLOWED",)
    missing_dns = decide_acquisition_url(
        AcquisitionUrlInputs(url="https://example.test/page")
    )
    assert missing_dns.reasons == ("DNS_UNRESOLVED",)
    loopback = decide_acquisition_url(
        AcquisitionUrlInputs(url="http://127.0.0.1/secret")
    )
    assert loopback.reasons == ("NON_PUBLIC_ADDRESS",)
    metadata = decide_acquisition_url(
        AcquisitionUrlInputs(url="http://169.254.169.254/latest")
    )
    assert metadata.reasons == ("NON_PUBLIC_ADDRESS",)
    credentialed = decide_acquisition_url(
        AcquisitionUrlInputs(
            url="https://user:pass@example.test/x",
            resolved_addresses=("93.184.216.34",),
        )
    )
    assert credentialed.reasons == ("CREDENTIALS_NOT_ALLOWED",)


@pytest.mark.unit
def test_batch_models_place_every_item_in_one_pass() -> None:
    from app.kernel.decisions.acquisition import (
        AcquisitionCandidate,
        decide_acquisition_batch,
    )
    from app.kernel.decisions.audit import ProposalAuditView, decide_audit_batch
    from app.kernel.decisions.completion import decide_question_batch
    from app.kernel.decisions.evidence import (
        EvidenceRoutingInputs,
        decide_evidence_routing,
    )
    from app.kernel.decisions.gap_loop import decide_gap_batch
    from app.kernel.decisions.promotion import decide_promotion_batch
    from app.kernel.decisions.routing import RouteBatchInputs, decide_route_batch
    from app.kernel.decisions.wiki_selection import (
        WikiPageView,
        WikiQuestionView,
        WikiSelectionInputs,
        decide_wiki_selection,
    )

    acquisition = decide_acquisition_batch(
        (
            AcquisitionCandidate("ok", "https://example.test/page", ("1.1.1.1",)),
            AcquisitionCandidate("bad", "http://127.0.0.1/secret", ("127.0.0.1",)),
        )
    )
    assert acquisition.ids_for("FETCH") == ("ok",)
    assert acquisition.ids_for("BLOCK") == ("bad",)

    now = datetime.now(timezone.utc)
    routing = decide_route_batch(
        RouteBatchInputs(
            (
                RouteCandidateInputs(
                    supports_tools=True,
                    supports_structured=True,
                    supports_text=True,
                    context_window=40_000,
                    provider_kind="OPENAI",
                    output_tokens=1_000,
                    require_tools=False,
                    require_structured=True,
                    require_text=True,
                    input_tokens=8_000,
                    cooldown_until=None,
                    now=now,
                    adapter_available=True,
                    credential_count=1,
                    subject_id="good",
                ),
                RouteCandidateInputs(
                    supports_tools=True,
                    supports_structured=False,
                    supports_text=True,
                    context_window=40_000,
                    provider_kind="OPENAI",
                    output_tokens=1_000,
                    require_tools=False,
                    require_structured=True,
                    require_text=True,
                    input_tokens=8_000,
                    cooldown_until=None,
                    now=now,
                    adapter_available=True,
                    credential_count=1,
                    subject_id="weak",
                ),
            )
        )
    )
    assert routing.ids_for("TRY") == ("good",)
    assert routing.ids_for("SKIP") == ("weak",)

    evidence = decide_evidence_routing(
        EvidenceRoutingInputs(
            scope=_scope(),
            evidence=(
                _evidence(evidence_id="support"),
                _evidence(evidence_id="conflict", support_role="CONTRADICTS"),
                _evidence(evidence_id="wrong", continuity="alternate"),
            ),
        )
    )
    assert evidence.ids_for("SUPPORT") == ("support",)
    assert evidence.ids_for("CONTRADICT") == ("conflict",)
    assert evidence.ids_for("REJECT") == ("wrong",)

    audit = decide_audit_batch(
        (
            ProposalAuditView("keep", ("ACCEPT",), 1),
            ProposalAuditView("hold", ("CONTRADICTED",), 1),
        )
    )
    assert audit.ids_for("PROMOTE") == ("keep",)
    assert audit.ids_for("HOLD") == ("hold",)

    promotion = decide_promotion_batch(
        (
            PromotionInputs(
                field_name="output",
                field_value="40 MW",
                audit_verdict="ACCEPT",
                contradicting_ids=(),
                evidence=EvidenceEligibilityInputs(
                    scope=_scope(),
                    supporting_ids=("e1",),
                    contradicting_ids=(),
                    evidence={"e1": _evidence()},
                    field_name="output",
                    field_value="40 MW",
                ),
                sources=(
                    SourceRef("s1", "PRIMARY", "one"),
                    SourceRef("s2", "OFFICIAL", "two"),
                ),
                high_impact=True,
                subject_id="prop:output",
            ),
            PromotionInputs(
                field_name="output",
                field_value="40 MW",
                audit_verdict="REJECT",
                contradicting_ids=(),
                evidence=EvidenceEligibilityInputs(
                    scope=_scope(),
                    supporting_ids=("e1",),
                    contradicting_ids=(),
                    evidence={"e1": _evidence()},
                    field_name="output",
                    field_value="40 MW",
                ),
                sources=(SourceRef("s1", "PRIMARY", "one"),),
                high_impact=False,
                subject_id="prop:rejected",
            ),
        )
    )
    assert promotion.ids_for("CANON") == ("prop:output",)
    assert promotion.ids_for("REJECT") == ("prop:rejected",)

    questions = decide_question_batch(frozenset({"q1", "q2"}), frozenset({"q1"}))
    assert questions.ids_for("RESOLVED") == ("q1",)
    assert questions.ids_for("GAP") == ("q2",)

    gaps = decide_gap_batch(
        GapLoopInputs(
            outcome="PARTIAL",
            unresolved_question_ids=frozenset({"q2"}),
            rejected_at_verify=False,
            loop_count=0,
            max_gap_loops=1,
        )
    )
    assert gaps.ids_for("RETRY") == ("q2",)

    from app.kernel.decisions.grounding import (
        ExcerptGroundingInputs,
        GroundingFragment,
        decide_excerpt_grounding,
    )

    grounding = decide_excerpt_grounding(
        ExcerptGroundingInputs(
            fragments=(
                GroundingFragment("ok", "src", "The engine produces 40 MW."),
                GroundingFragment("bad", "src", "Invented 9000 MW."),
            ),
            source_bodies={"src": "The engine produces 40 MW."},
        )
    )
    assert grounding.ids_for("KEEP") == ("ok",)
    assert grounding.ids_for("REJECT") == ("bad",)

    from app.kernel.decisions.base import Decision, DecisionBatch
    from app.kernel.decisions.wiki_selection import (
        match_score,
    )

    duplicate = DecisionBatch(
        model="test",
        decisions=(
            Decision("test", "A", True, subject_id="same"),
            Decision("test", "B", True, subject_id="same"),
        ),
    )
    with pytest.raises(ValueError, match="duplicate subject_id"):
        duplicate.by_subject()

    war = match_score(
        WikiPageView("p-war", "https://wiki.test/War", "War", (), ()),
        WikiQuestionView("q", "hardware warranty", ("hardware warranty",), 1, 1),
    )
    ash = match_score(
        WikiPageView("p-ash", "https://wiki.test/Ash", "Ash", (), ()),
        WikiQuestionView("q", "flash point", ("flash point",), 1, 1),
    )
    ion = match_score(
        WikiPageView("p-ion", "https://wiki.test/Ion", "Ion", (), ()),
        WikiQuestionView("q", "fusion engine", ("fusion engine",), 1, 1),
    )
    man = match_score(
        WikiPageView("p-man", "https://wiki.test/Man", "Man", (), ()),
        WikiQuestionView("q", "Mandalore", ("Mandalore",), 1, 1),
    )
    assert war == ash == ion == man == 0

    wiki = decide_wiki_selection(
        WikiSelectionInputs(
            pages=(
                WikiPageView(
                    "p1",
                    "https://wiki.test/Old_Gate",
                    "Old Gate",
                    ("Old Gate",),
                    ("history",),
                ),
                WikiPageView(
                    "p2",
                    "https://wiki.test/Unrelated",
                    "Cookbook",
                    ("Cookbook",),
                    ("recipes",),
                ),
            ),
            questions=(
                WikiQuestionView(
                    "q-gate",
                    "What is the old gate?",
                    ("old gate",),
                    1,
                    1,
                ),
            ),
        )
    )
    assert wiki.ids_for("ACQUIRE") == ("p1",)
    assert wiki.ids_for("SKIP") == ("p2",)
