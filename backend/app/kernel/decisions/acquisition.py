from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.kernel.decisions.base import Decision

ALLOWED_SCHEMES = frozenset({"http", "https"})


@dataclass(frozen=True, slots=True)
class AcquisitionUrlInputs:
    url: str
    resolved_addresses: tuple[str, ...] = ()
    allow_private: bool = False


def decide_acquisition_url(inputs: AcquisitionUrlInputs) -> Decision:
    parts = urlsplit(inputs.url)
    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        return _block("SCHEME_NOT_ALLOWED")
    host = parts.hostname
    if not host:
        return _block("HOST_REQUIRED")
    loopback_host = host.lower() in {"localhost", "localhost.localdomain"}
    if loopback_host and not inputs.allow_private:
        return _block("LOOPBACK_HOST")
    for address in inputs.resolved_addresses:
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            return _block("UNPARSEABLE_ADDRESS")
        if not inputs.allow_private and not parsed.is_global:
            return _block("NON_PUBLIC_ADDRESS")
    return Decision(
        model="acquisition_url",
        outcome="ALLOW",
        allowed=True,
        reasons=("URL_POLICY_SATISFIED",),
    )


def _block(reason: str) -> Decision:
    return Decision(
        model="acquisition_url",
        outcome="BLOCK",
        allowed=False,
        reasons=(reason,),
    )
