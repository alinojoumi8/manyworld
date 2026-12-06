"""Opt-in Semantics 25 lending rules over the existing cash ledger.

Capital means the dedicated paid-in cash/profit/loss wallet, not Basel
regulatory equity. No new deposits are created without a cash counterpart.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from .semantics import BANK_FUNDING_SEMANTICS_VERSION


class FundingPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    regime: Literal["reserves_only", "capital_supplemented"]
    min_capital_buffer_bps: StrictInt = Field(ge=0, le=10_000)
    min_cash_collateral_bps: StrictInt = Field(ge=0, le=10_000)
    firm_cash_flow_window_ticks: StrictInt = Field(ge=30, le=365)
    min_firm_debt_service_coverage_bps: StrictInt = Field(ge=0, le=100_000)

    @classmethod
    def from_config(cls, config, semantics):
        if "bank_funding" not in config:
            return None
        if semantics < BANK_FUNDING_SEMANTICS_VERSION:
            raise ValueError("bank_funding requires Semantics 25")
        return cls.model_validate(config["bank_funding"])


def ceiling_ratio(amount: int, bps: int) -> int:
    return (amount * bps + 9_999) // 10_000


# Signed operating cash flows only, not financing, share sales, endowments,
# transfers, or book revenue. Each value is an actual settled ledger leg.
FIRM_OPERATING_KINDS = ("goods_purchase", "supplier_purchase", "construction_material_purchase",
                        "production_input", "wage", "construction_wage", "education_earned_tuition",
                        "insurance_premium", "insurance_claim", "medical_cost", "cross_border_trade")
