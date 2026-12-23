from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.kernel.decisions.base import Decision, DecisionBatch

ALLOWED_SCHEMES = frozenset({"http", "https"})


@dataclass(frozen=True, slots=True)
class AcquisitionUrlInputs:
    url: str
    resolved_addresses: tuple[str, ...] = ()
    allow_private: bool = False


@dataclass(frozen=True, slots=True)
class AcquisitionCandidate:
    subject_id: str
    url: str
    resolved_addresses: tuple[str, ...] = ()
    allow_private: bool = False


def decide_acquisition_batch(
    candidates: tuple[AcquisitionCandidate, ...],
) -> DecisionBatch:
    decisions = []
    for candidate in candidates:
        decision = decide_acquisition_url(
            AcquisitionUrlInputs(
                url=candidate.url,
                resolved_addresses=candidate.resolved_addresses,
                allow_private=candidate.allow_private,
            )
        )
        decisions.append(
            Decision(
                model="acquisition_batch",
                outcome=decision.outcome,
                allowed=decision.allowed,
                reasons=decision.reasons,
                subject_id=candidate.subject_id,
                destination="FETCH" if decision.allowed else "BLOCK",
            )
        )
    allowed = tuple(item for item in decisions if item.allowed)
    return DecisionBatch(
        model="acquisition_batch",
        decisions=tuple(decisions),
        outcome="FETCH" if allowed else "BLOCK",
        reasons=("ACQUISITION_SELECTION_COMPLETE",),
    )


def decide_acquisition_url(inputs: AcquisitionUrlInputs) -> Decision:
    parts = urlsplit(inputs.url)
    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        return _block("SCHEME_NOT_ALLOWED")
    if parts.username or parts.password:
        return _block("CREDENTIALS_NOT_ALLOWED")
    host = (parts.hostname or "").rstrip(".")
    if not host:
        return _block("HOST_REQUIRED")
    loopback_host = host.lower() in {"localhost", "localhost.localdomain"}
    if loopback_host and not inputs.allow_private:
        return _block("LOOPBACK_HOST")
    try:
        host_ip = ipaddress.ip_address(host)
    except ValueError:
        host_ip = None
    if host_ip is not None and not inputs.allow_private and _blocked_address(host_ip):
        return _block("NON_PUBLIC_ADDRESS")
    if not inputs.resolved_addresses:
        return _block("DNS_UNRESOLVED")
    for address in inputs.resolved_addresses:
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            return _block("UNPARSEABLE_ADDRESS")
        if not inputs.allow_private and _blocked_address(parsed):
            return _block("NON_PUBLIC_ADDRESS")
    return Decision(
        model="acquisition_url",
        outcome="ALLOW",
        allowed=True,
        reasons=("URL_POLICY_SATISFIED",),
        destination="FETCH",
    )


def _blocked_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return bool(
        address.is_multicast
        or address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_unspecified
        or not address.is_global
    )


def _block(reason: str) -> Decision:
    return Decision(
        model="acquisition_url",
        outcome="BLOCK",
        allowed=False,
        reasons=(reason,),
        destination="BLOCK",
    )
