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


class LatestInvestigation(BaseModel):
    job_id: str
    status: str
    status_reason: str | None
    provider: str | None


class CaseView(BaseModel):
    case_id: str
    transaction_id: str
    account_id: str
    external_id: str | None = None
    decision: Literal["review", "block"]
    simulated_action: Literal["none", "simulated_block"]
    reason_codes: list[str]
    rules_version: str
    rules_digest: str
    model_assessment: dict | None
    case_status: Literal["open", "in_review", "escalated", "closed"]
    analyst_disposition: str | None
    disposition_by: str | None = None
    disposition_at: datetime | None = None
    closed_at: datetime | None = None
    version: int = 1
    created_by: str
    decision_created_at: datetime
    created_at: datetime
    merchant_category: str | None = None
    occurred_at: str | None = None
    amount_minor: int | None = None
    amount_major: str | None = None
    currency: str | None = None
    amount_major_note: str | None = None
    allowed_actions: list[str] = []
    latest_investigation: LatestInvestigation | None = None


class TransactionSummary(BaseModel):
    """Dashboard row for one stored decision. case_id is null for allowed transactions and until the
    asynchronous case consumer has created the case."""

    transaction_id: str
    external_id: str
    account_id: str
    merchant_category: str | None = None
    occurred_at: str | None = None
    amount_minor: int
    amount_major: str | None = None
    currency: str
    amount_major_note: str | None = None
    decision: Literal["allow", "review", "block"]
    simulated_action: Literal["none", "simulated_block"]
    reason_codes: list[str]
    rules_version: str
    model_status: str | None = None
    fraud_probability: float | None = None
    decided_at: datetime
    case_id: str | None = None
    case_status: str | None = None


class DispositionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["confirm_fraud", "false_positive", "escalate", "close"]
    expected_version: int = Field(ge=1)
    note: str | None = Field(default=None, max_length=500)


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
    # Versions the API requested the job for; a worker runs it only if they match its own. For jobs
    # created before migration 007 they are derived from the idempotency key (recorded = false).
    requested_versions: dict | None = None
    requested_versions_recorded: bool = False
    # Why no worker runs this waiting job (Phase 7): VERSION_MISMATCH (requested for other versions
    # than the running worker's; detail has both) or LEGACY_UNVERSIONED (a question created before
    # versions were recorded; never run automatically). Recorded by the refusing worker; cleared on claim.
    waiting_reason: Literal["VERSION_MISMATCH", "LEGACY_UNVERSIONED"] | None = None
    waiting_detail: dict | None = None
    waiting_since: datetime | None = None
