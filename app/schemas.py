from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

Identifier = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.:-]+$")]


class TransactionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    external_id: Identifier
    account_id: Identifier
    amount_minor: int = Field(strict=True, gt=0, le=10**12)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    merchant_category: str = Field(min_length=1, max_length=80)
    occurred_at: AwareDatetime

    @field_validator("occurred_at")
    @classmethod
    def utc_timestamp(cls, value):
        return value.astimezone(UTC)


AssessmentStatus = Literal["scored", "unavailable", "stale_features", "invalid_features"]


class ModelAssessment(BaseModel):
    """Model provenance and scores for one decision. Missing scores are null, never zero."""

    status: AssessmentStatus
    model_version: str | None = None
    feature_schema_version: str | None = None
    feature_as_of: datetime | None = None
    # Absent on Phase 2 decisions, which always used PostgreSQL history.
    feature_source: Literal["postgres", "redis"] | None = None
    fraud_probability: float | None = Field(default=None, ge=0, le=1)
    fraud_review_threshold: float | None = None
    anomaly_score: float | None = None
    anomaly_policy_enabled: bool = False
    fallback_reason: str | None = None

    @model_validator(mode="after")
    def consistent(self):
        if self.status == "scored":
            if self.fraud_probability is None or self.fallback_reason is not None:
                raise ValueError("A scored assessment needs a fraud probability and no fallback reason")
            if self.model_version is None or self.feature_schema_version is None or self.feature_as_of is None:
                raise ValueError("A scored assessment needs model and feature provenance")
        elif self.fraud_probability is not None or self.anomaly_score is not None or not self.fallback_reason:
            raise ValueError("An unscored assessment has no scores and must state a fallback reason")
        return self


class Decision(BaseModel):
    transaction_id: str
    external_id: str
    decision: Literal["allow", "review", "block"]
    action_mode: Literal["simulated"] = "simulated"
    reason_codes: list[str]
    rules_version: str
    rules_digest: str
    created_at: datetime
    # Absent on decisions stored before model scoring existed (returned as null).
    model_assessment: ModelAssessment | None = None


class CaseView(BaseModel):
    case_id: str
    transaction_id: str
    account_id: str
    decision: Literal["review", "block"]
    simulated_action: Literal["none", "simulated_block"]
    reason_codes: list[str]
    rules_version: str
    rules_digest: str
    model_assessment: dict | None
    case_status: str
    analyst_disposition: str | None
    created_by: str
    decision_created_at: datetime
    created_at: datetime


class InvestigationView(BaseModel):
    job_id: str
    case_id: str
    kind: Literal["investigation", "question"]
    status: Literal["queued", "running", "completed", "incomplete", "failed"]
    status_reason: str | None
    question: dict | None
    attempts: int
    versions: dict
    result: dict | None
    usage: dict
    actions: list[dict]
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
