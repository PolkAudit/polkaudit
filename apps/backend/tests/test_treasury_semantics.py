"""Regression: treasury approval must not be labeled as disbursement/payment."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("API_KEY", "treasury-semantics-test-key")

from src.treasury_semantics import (  # noqa: E402
    KIND_APPROVAL,
    KIND_DISBURSEMENT,
    KIND_SPEND_AUTHORIZATION,
    KIND_UNKNOWN,
    alert_relation_phrase,
    classify_spend,
    event_kind_from_key,
    lifecycle_label,
)
from src.schemas.treasury import TreasurySpendResponse  # noqa: E402


SPEND_201_KEY = (
    "polkadot/0xfa153a7c465c12e241d804ffc52af1e82be6b83d177e4bbbf3d578ec05a03801/"
    "28040602:e:0:Treasury.AssetSpendApproved"
)


def test_spend_201_is_approval_not_disbursement():
    kind = event_kind_from_key(SPEND_201_KEY)
    assert kind == KIND_APPROVAL
    assert lifecycle_label(kind) == "Approval"
    assert alert_relation_phrase(kind) == "approved for"
    assert alert_relation_phrase(kind) != "paid to"


def test_awarded_is_disbursement():
    key = "polkadot/0xbeef/123:e:0:Treasury.Awarded"
    kind = event_kind_from_key(key)
    assert kind == KIND_DISBURSEMENT
    assert lifecycle_label(kind) == "Disbursement"
    assert alert_relation_phrase(kind) == "paid to"


def test_spend_local_is_authorization():
    key = "polkadot/0x1/99:x:3:Treasury.spend_local"
    assert event_kind_from_key(key) == KIND_SPEND_AUTHORIZATION


def test_unknown_without_key():
    assert event_kind_from_key(None) == KIND_UNKNOWN
    assert alert_relation_phrase(KIND_UNKNOWN) == "recorded for"


def test_response_derives_lifecycle_for_spend_201():
    class Row:
        id = 201
        block_number = 28040602
        beneficiary = "0xa265…055a"
        value = "795500000000"
        source_chain = "polkadot-asset-hub"
        asset_id = "1337"
        asset_symbol = "USDC"
        decimals = 6
        amount_display = "795500"
        display_status = "resolved"
        event_key = SPEND_201_KEY

    tr = TreasurySpendResponse.model_validate(Row(), from_attributes=True)
    assert tr.event_kind == "approval"
    assert tr.lifecycle_label == "Approval"
    assert "paid" not in (tr.lifecycle_label or "").lower()
    assert "disbursement" not in (tr.lifecycle_label or "").lower()


def test_classify_spend_tuple():
    class S:
        event_key = SPEND_201_KEY

    assert classify_spend(S()) == ("approval", "Approval")


def test_alert_message_shape_for_approval():
    """Mirror alert_service wording without DB."""
    kind, label = classify_spend(type("S", (), {"event_key": SPEND_201_KEY})())
    msg = (
        f"Treasury {label} Alert: 795500 USDC (raw 795500000000) "
        f"{alert_relation_phrase(kind)} 5Ben at block 28040602"
    )
    assert "Approval" in msg
    assert "approved for" in msg
    assert "paid to" not in msg
