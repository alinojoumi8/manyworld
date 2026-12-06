"""Pydantic models for Semantics 8 communication commands."""
from __future__ import annotations

from typing import Annotated, Literal
import unicodedata

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator


class CommandBase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: str


class LegacyCommand(CommandBase):
    model_config = ConfigDict(extra="allow")


class CastElectionVote(CommandBase):
    type: Literal["cast_election_vote"]
    ballot_key: str = Field(min_length=1, max_length=100, pattern=r"^[a-z0-9_]+$")
    choice: str = Field(min_length=1, max_length=100, pattern=r"^[a-z0-9_]+$")


class PlaceEstatePropertyBid(CommandBase):
    type: Literal["place_estate_property_bid"]
    custody_id: Annotated[StrictInt, Field(gt=0)]
    buyer_account_id: Annotated[StrictInt, Field(gt=0)]
    amount_cents: Annotated[StrictInt, Field(gt=0, le=1_000_000_000_000)]
    currency_code: str = Field(min_length=3, max_length=12, pattern=r"^[A-Z][A-Z0-9]*$")
    expires_tick: Annotated[StrictInt, Field(gt=0)]
    request_key: str = Field(min_length=1, max_length=96, pattern=r"\S")


class AcceptEstatePropertyBid(CommandBase):
    type: Literal["accept_estate_property_bid"]
    bid_id: Annotated[StrictInt, Field(gt=0)]


class WithdrawEstatePropertyBid(CommandBase):
    type: Literal["withdraw_estate_property_bid"]
    bid_id: Annotated[StrictInt, Field(gt=0)]


class PlaceEstateUnlistedBid(CommandBase):
    type: Literal["place_estate_unlisted_bid"]
    lot_id: Annotated[StrictInt, Field(gt=0)]
    qty: Annotated[StrictInt, Field(gt=0, le=1_000_000_000_000)]
    buyer_account_id: Annotated[StrictInt, Field(gt=0)]
    amount_cents: Annotated[StrictInt, Field(gt=0, le=1_000_000_000_000)]
    currency_code: str = Field(min_length=3, max_length=12, pattern=r"^[A-Z][A-Z0-9]*$")
    expires_tick: Annotated[StrictInt, Field(gt=0)]
    request_key: str = Field(min_length=1, max_length=96, pattern=r"\S")


class AcceptEstateUnlistedBid(CommandBase):
    type: Literal["accept_estate_unlisted_bid"]
    bid_id: Annotated[StrictInt, Field(gt=0)]


class WithdrawEstateUnlistedBid(CommandBase):
    type: Literal["withdraw_estate_unlisted_bid"]
    bid_id: Annotated[StrictInt, Field(gt=0)]


class HouseholdRequest(CommandBase):
    request_key: str = Field(min_length=1, max_length=96, pattern=r"\S")


class SetTimePlan(HouseholdRequest):
    type: Literal["set_time_plan"]
    work_minutes: Annotated[StrictInt, Field(ge=0, le=1440)]
    care_minutes: Annotated[StrictInt, Field(ge=0, le=1440)]
    work_firm_id: Annotated[StrictInt, Field(gt=0)] | None = None
    care_child_ids: list[Annotated[StrictInt, Field(gt=0)]] | None = Field(default=None, max_length=32)


class ProductionRequest(HouseholdRequest):
    @field_validator("request_key", mode="before")
    @classmethod
    def normalize_request_key(cls, value):
        return unicodedata.normalize("NFC", value) if isinstance(value, str) else value


class PurchaseProductionInput(ProductionRequest):
    type: Literal["purchase_production_input"]
    buyer_firm_id: Annotated[StrictInt, Field(gt=0)]
    supplier_firm_id: Annotated[StrictInt, Field(gt=0)]
    quantity: Annotated[StrictInt, Field(gt=0, le=100_000)]
    unit_price_cents: Annotated[StrictInt, Field(gt=0, le=1_000_000_000)]


class InstallProductionCapital(ProductionRequest):
    type: Literal["install_production_capital"]
    firm_id: Annotated[StrictInt, Field(gt=0)]


class SetEducationTimePlan(HouseholdRequest):
    type: Literal["set_education_time_plan"]
    work_minutes: Annotated[StrictInt, Field(ge=0, le=1440)]
    care_minutes: Annotated[StrictInt, Field(ge=0, le=1440)]
    study_minutes: Annotated[StrictInt, Field(ge=0, le=1440)]
    work_firm_id: Annotated[StrictInt, Field(gt=0)] | None = None
    care_child_ids: list[Annotated[StrictInt, Field(gt=0)]] | None = Field(default=None, max_length=32)


class EnrollEducation(HouseholdRequest):
    type: Literal["enroll_education"]
    student_id: Annotated[StrictInt, Field(gt=0)]
    program_id: Annotated[StrictInt, Field(gt=0)]


class WithdrawEducation(CommandBase):
    type: Literal["withdraw_education"]
    enrollment_id: Annotated[StrictInt, Field(gt=0)]


class CloseEducationSchool(CommandBase):
    type: Literal["close_education_school"]
    school_id: Annotated[StrictInt, Field(gt=0)]


class PostQualifiedJob(CommandBase):
    type: Literal["post_qualified_job"]
    firm_id: Annotated[StrictInt, Field(gt=0)]
    title: str = Field(min_length=1, max_length=60)
    wage: Annotated[StrictInt, Field(ge=0, le=1_000_000_000_000)]
    skill_key: str = Field(min_length=1, max_length=48)
    min_level: Annotated[StrictInt, Field(ge=0, le=5)]
    curriculum_id: Annotated[StrictInt, Field(gt=0)] | None = None


class ProposePartnership(HouseholdRequest):
    type: Literal["propose_partnership"]
    partner_id: Annotated[StrictInt, Field(gt=0)]


class ProposeHouseholdMove(HouseholdRequest):
    type: Literal["propose_household_move"]
    destination_region_id: Annotated[StrictInt, Field(gt=0)]


class SeparateHousehold(HouseholdRequest):
    type: Literal["separate_household"]


class RespondHousehold(CommandBase):
    type: Literal["respond_household"]
    household_decision_id: Annotated[StrictInt, Field(gt=0)]
    decision: Literal["accept", "reject"]


class CancelHouseholdProposal(CommandBase):
    type: Literal["cancel_household_proposal"]
    household_decision_id: Annotated[StrictInt, Field(gt=0)]


class BuyComputePlan(CommandBase):
    type: Literal["buy_compute_plan"]
    tier: Literal["flash", "premium"]


class CancelComputePlan(CommandBase):
    type: Literal["cancel_compute_plan"]


class SetComputeSponsorship(CommandBase):
    type: Literal["set_compute_sponsorship"]
    tier: Literal["flash", "premium"]
    max_seats: Annotated[StrictInt, Field(ge=1, le=25)]
    firm_id: Annotated[StrictInt, Field(gt=0)] | None = None


class StudySkill(CommandBase):
    type: Literal["study_skill"]
    skill_key: Literal[
        "household_finance", "labor", "commerce", "entrepreneurship",
        "finance", "law", "media", "governance",
    ]


class BusinessIdea(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mission: str = Field(min_length=1, max_length=240)
    customer_problem: str = Field(min_length=1, max_length=240)
    offering: str = Field(min_length=1, max_length=160)

    @field_validator("mission", "customer_problem", "offering")
    @classmethod
    def normalized_nonblank_text(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("value cannot be blank")
        return value


class ApplyBusinessPermit(CommandBase):
    type: Literal["apply_business_permit"]
    name: str = Field(min_length=1, max_length=60)
    sector: str = Field(min_length=1, max_length=40)
    lawyer_agent_id: Annotated[StrictInt, Field(gt=0)]
    opening_capital: Annotated[StrictInt, Field(ge=0)]
    business_idea: BusinessIdea

    @field_validator("name", "sector")
    @classmethod
    def normalized_label(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("value cannot be blank")
        return value


class AttendCivicAppointment(CommandBase):
    type: Literal["attend_civic_appointment"]
    appointment_id: Annotated[StrictInt, Field(gt=0)]


class DecideBusinessPermit(CommandBase):
    type: Literal["decide_business_permit"]
    case_id: Annotated[StrictInt, Field(gt=0)]
    decision: Literal["approve", "deny"]
    reason_code: Literal[
        "market_capacity_supported",
        "market_capacity_constrained",
    ]


class ConstructionCommand(CommandBase):
    dedupe_key: str = Field(min_length=8, max_length=128)

    @field_validator("dedupe_key")
    @classmethod
    def normalized_dedupe_key(cls, value: str) -> str:
        value = value.strip()
        if not value or any(character.isspace() for character in value):
            raise ValueError("dedupe_key must be a nonblank token")
        return value


class ProposeConstruction(ConstructionCommand):
    type: Literal["propose_construction"]
    owner_type: Literal["agent", "firm", "agency"]
    owner_id: Annotated[StrictInt, Field(gt=0)]
    region_id: Annotated[StrictInt, Field(gt=0)]
    site_key: str = Field(min_length=1, max_length=120)
    target_place_type: Literal[
        "private_home", "workplace", "public_facility",
    ]
    name: str = Field(min_length=1, max_length=160)
    required_funding_cents: Annotated[
        StrictInt, Field(gt=0, le=1_000_000_000_000)]
    required_work_units: Annotated[StrictInt, Field(gt=0, le=1_000_000)]

    @field_validator("site_key", "name")
    @classmethod
    def normalized_construction_label(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("value cannot be blank")
        return value


class ApplyConstructionPermit(ConstructionCommand):
    type: Literal["apply_construction_permit"]
    project_id: Annotated[StrictInt, Field(gt=0)]


class DecideConstructionPermit(ConstructionCommand):
    type: Literal["decide_construction_permit"]
    case_id: Annotated[StrictInt, Field(gt=0)]
    decision: Literal["approve", "deny"]
    reason_code: Literal["requirements_verified", "requirements_failed"]


class ContributeConstructionFunding(ConstructionCommand):
    type: Literal["contribute_construction_funding"]
    project_id: Annotated[StrictInt, Field(gt=0)]
    amount_cents: Annotated[StrictInt, Field(gt=0, le=1_000_000_000_000)]


class PerformConstructionWork(ConstructionCommand):
    type: Literal["perform_construction_work"]
    project_id: Annotated[StrictInt, Field(gt=0)]
    work_units: Annotated[StrictInt, Field(gt=0, le=1_000_000)]
    wage_cents: Annotated[
        StrictInt, Field(ge=0, le=1_000_000_000_000)] = 0
    procurement_cents: Annotated[
        StrictInt, Field(ge=0, le=1_000_000_000_000)] = 0


class SpecifyConstructionMaterials(ConstructionCommand):
    type: Literal["specify_construction_materials"]
    project_id: Annotated[StrictInt, Field(gt=0)]
    product_key: str = Field(min_length=1, max_length=96)
    units_per_work: Annotated[StrictInt, Field(ge=1, le=1000)]
    daily_rent_cents: Annotated[StrictInt, Field(ge=1, le=1_000_000_000)] | None = None


class MaterialConstructionWork(PerformConstructionWork):
    supplier_firm_id: Annotated[StrictInt, Field(gt=0)] | None = None


class RentConstructionHome(ConstructionCommand):
    type: Literal["rent_construction_home"]
    project_id: Annotated[StrictInt, Field(gt=0)]
    quoted_rent_cents: Annotated[StrictInt, Field(ge=1, le=1_000_000_000)]


class CancelConstruction(ConstructionCommand):
    type: Literal["cancel_construction"]
    project_id: Annotated[StrictInt, Field(gt=0)]
    reason_code: Literal[
        "owner_cancelled", "site_unavailable", "funding_failed",
    ]


class DirectAudience(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["direct"]
    agent_ids: list[int] = Field(min_length=1, max_length=20)

    @field_validator("agent_ids", mode="before")
    @classmethod
    def positive_unique_ids(cls, value: list[int]) -> list[int]:
        if not isinstance(value, list) or any(
                isinstance(item, bool) or not isinstance(item, int) or item <= 0
                for item in value):
            raise ValueError("direct audience agent ids must be positive integers")
        if len(set(value)) != len(value):
            raise ValueError("direct audience agent ids must be unique")
        return value


class OrganizationAudience(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["organization"]
    organization_kind: Literal["firm", "bank", "government", "outlet"]
    organization_id: Annotated[StrictInt, Field(gt=0)]


class PublicAudience(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["public"]


Audience = Annotated[
    DirectAudience | OrganizationAudience | PublicAudience,
    Field(discriminator="kind"),
]


class SendMessage(CommandBase):
    type: Literal["send_message"]
    audience: Audience
    subject: str = Field(min_length=1, max_length=160)
    body: str = Field(min_length=1, max_length=2000)

    @field_validator("subject")
    @classmethod
    def subject_not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("subject cannot be blank")
        return value

    @field_validator("body")
    @classmethod
    def body_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("body cannot be blank")
        return value


class ReplyMessage(CommandBase):
    type: Literal["reply_message"]
    parent_message_id: Annotated[StrictInt, Field(gt=0)]
    body: str = Field(min_length=1, max_length=2000)

    @field_validator("body")
    @classmethod
    def body_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("body cannot be blank")
        return value


class ForwardMessage(CommandBase):
    type: Literal["forward_message"]
    source_message_id: Annotated[StrictInt, Field(gt=0)]
    audience: Audience
    note: str = Field(default="", max_length=1000)


class UrbanConstructionCommand(CommandBase):
    request_key: str = Field(min_length=1, max_length=120, pattern=r".*\S.*")

class ConstructBuilding(UrbanConstructionCommand):
    type: Literal["construct_building"]
    firm_id: Annotated[StrictInt, Field(gt=0)]
    parcel_id: Annotated[StrictInt, Field(gt=0)]
    template_key: Literal["workplace"]

class CancelUrbanConstruction(UrbanConstructionCommand):
    type: Literal["cancel_urban_construction"]
    project_id: Annotated[StrictInt, Field(gt=0)]

class DemolishBuilding(UrbanConstructionCommand):
    type: Literal["demolish_building"]
    project_id: Annotated[StrictInt, Field(gt=0)]
