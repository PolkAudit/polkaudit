"""Treasury event lifecycle semantics — do not infer payment from approval alone."""

from __future__ import annotations

from typing import Any, Optional

# event_kind values exposed to APIs / UI
KIND_APPROVAL = "approval"
KIND_DISBURSEMENT = "disbursement"
KIND_SPEND_AUTHORIZATION = "spend_authorization"
KIND_UNKNOWN = "unknown"

_APPROVAL_SUFFIXES = (
    "Treasury.AssetSpendApproved",
    "Treasury.SpendApproved",
)
_DISBURSEMENT_SUFFIXES = (
    "Treasury.Awarded",
    "Treasury.Paid",
)


def event_kind_from_key(event_key: Optional[str]) -> str:
    """Map a stored event_key to a lifecycle kind.

    Approval events authorize a spend; they are not proof of payment.
    Disbursement kinds are reserved for Awarded/Paid (or equivalent) evidence.
    """
    if not event_key:
        return KIND_UNKNOWN
    key = str(event_key)
    if any(key.endswith(s) for s in _APPROVAL_SUFFIXES):
        return KIND_APPROVAL
    if any(key.endswith(s) for s in _DISBURSEMENT_SUFFIXES):
        return KIND_DISBURSEMENT

    lowered = key.lower()
    # Extrinsic-call provenance keys embed call names
    if "treasury.spend_local" in lowered or "treasury.propose_spend" in lowered:
        return KIND_SPEND_AUTHORIZATION
    if "treasury.spend" in lowered and "approved" not in lowered:
        return KIND_SPEND_AUTHORIZATION
    if "assetspendapproved" in lowered or "spendapproved" in lowered:
        return KIND_APPROVAL
    if "awarded" in lowered or "treasury.paid" in lowered:
        return KIND_DISBURSEMENT
    return KIND_UNKNOWN


def lifecycle_label(kind: str) -> str:
    return {
        KIND_APPROVAL: "Approval",
        KIND_DISBURSEMENT: "Disbursement",
        KIND_SPEND_AUTHORIZATION: "Spend authorization",
        KIND_UNKNOWN: "Treasury event",
    }.get(kind, "Treasury event")


def alert_relation_phrase(kind: str) -> str:
    """Verb phrase between amount and beneficiary in alert copy."""
    return {
        KIND_APPROVAL: "approved for",
        KIND_DISBURSEMENT: "paid to",
        KIND_SPEND_AUTHORIZATION: "authorized for",
        KIND_UNKNOWN: "recorded for",
    }.get(kind, "recorded for")


def classify_spend(spend: Any) -> tuple[str, str]:
    """Return (event_kind, lifecycle_label) for a treasury spend row."""
    kind = event_kind_from_key(getattr(spend, "event_key", None))
    return kind, lifecycle_label(kind)
