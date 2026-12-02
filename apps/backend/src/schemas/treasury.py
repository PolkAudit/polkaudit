from pydantic import BaseModel, model_validator
from typing import Optional

from src.treasury_semantics import event_kind_from_key, lifecycle_label


class TreasurySpendResponse(BaseModel):
    id: int
    block_number: int
    beneficiary: str
    value: str  # raw integer amount (string); retained for compatibility
    source_chain: Optional[str] = None
    asset_id: Optional[str] = None
    asset_symbol: Optional[str] = None
    decimals: Optional[int] = None
    amount_display: Optional[str] = None
    display_status: Optional[str] = None
    # Additive lifecycle fields (older clients ignore unknown keys)
    event_key: Optional[str] = None
    event_kind: Optional[str] = None
    lifecycle_label: Optional[str] = None

    class Config:
        from_attributes = True

    @model_validator(mode="after")
    def _derive_lifecycle(self):
        if self.event_kind and self.lifecycle_label:
            return self
        kind = self.event_kind or event_kind_from_key(self.event_key)
        self.event_kind = kind
        self.lifecycle_label = self.lifecycle_label or lifecycle_label(kind)
        return self
