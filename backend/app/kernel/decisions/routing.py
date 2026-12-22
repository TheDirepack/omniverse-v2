from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from app.kernel.decisions.base import Decision


@dataclass(frozen=True, slots=True)
class RouteCandidateInputs:
    supports_tools: bool
    supports_structured: bool
    supports_text: bool
    context_window: int | None
    provider_kind: str
    output_tokens: int
    require_tools: bool
    require_structured: bool
    require_text: bool
    input_tokens: int
    cooldown_until: datetime | None
    now: datetime
    adapter_available: bool
    structured_output_invalid: bool = False
    credential_count: int = 0


def effective_input_window(
    provider_kind: str, context_window: int, output_tokens: int
) -> int:
    if provider_kind in {"GEMINI", "OPENAI", "OPENAI_COMPATIBLE", "OPENROUTER"}:
        return max(0, context_window - output_tokens)
    return context_window


def _cooldown_active(cooldown_until: datetime | None, now: datetime) -> bool:
    if cooldown_until is None:
        return False
    current = now
    until = cooldown_until
    if until.tzinfo is None and current.tzinfo is not None:
        until = until.replace(tzinfo=current.tzinfo)
    if current.tzinfo is None and until.tzinfo is not None:
        current = current.replace(tzinfo=until.tzinfo)
    return until > current


def decide_route_candidate(inputs: RouteCandidateInputs) -> Decision:
    if inputs.structured_output_invalid:
        return _skip("STRUCTURED_OUTPUT_INVALID")
    if inputs.require_tools and not inputs.supports_tools:
        return _skip("TOOLS_UNSUPPORTED")
    if inputs.require_structured and not inputs.supports_structured:
        return _skip("STRUCTURED_UNSUPPORTED")
    if inputs.require_text and not inputs.supports_text:
        return _skip("TEXT_UNSUPPORTED")
    if inputs.context_window is None or effective_input_window(
        inputs.provider_kind, inputs.context_window, inputs.output_tokens
    ) < inputs.input_tokens:
        return _skip("CONTEXT_WINDOW")
    if _cooldown_active(inputs.cooldown_until, inputs.now):
        return _skip("CANDIDATE_COOLDOWN")
    if not inputs.adapter_available:
        return _skip("ADAPTER_UNAVAILABLE")
    if inputs.credential_count <= 0:
        return _skip("NO_ELIGIBLE_CREDENTIAL")
    return Decision(
        model="route_candidate",
        outcome="SELECT",
        allowed=True,
        reasons=("CANDIDATE_ELIGIBLE",),
    )


def _skip(reason: str) -> Decision:
    return Decision(
        model="route_candidate",
        outcome="SKIP",
        allowed=False,
        reasons=(reason,),
    )
