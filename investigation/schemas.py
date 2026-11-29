"""Structured outputs submitted by the agent through the submit_findings tool.

Outcome semantics (result schema investigation-result-v2):
- complete: the evidence required for this kind of request was retrieved and summarized, with
  limitations and unresolved questions recorded. It does NOT require a fraud verdict; uncertain
  or conflicting evidence is a normal complete result for analyst review.
- insufficient_evidence: required evidence was unavailable or unusable, so the task could not
  be done. The application checks required-evidence availability itself (investigation/agent.py)
  and does not accept either outcome on the model's word alone.
"""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

RESULT_SCHEMA_VERSION = "investigation-result-v2"

OUTCOME_DESCRIPTION = (
    "complete = the required evidence was retrieved and summarized; use it even when the evidence neither confirms "
    "nor rules out fraud, or when it conflicts (describe that in conflicting_evidence and limitations). "
    "insufficient_evidence = required evidence could not be retrieved or was unusable. No fraud verdict is required.")

EvidenceId = str


class Signal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    signal: str = Field(min_length=1, max_length=300)
    evidence_ids: list[EvidenceId] = Field(min_length=1, max_length=10)


class Explanation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    explanation: str = Field(min_length=1, max_length=300,
                             description="A possibility to check, phrased as such (could, may, possibly)")
    evidence_ids: list[EvidenceId] = Field(default_factory=list, max_length=10)


class Conflict(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: str = Field(min_length=1, max_length=300,
                             description="What disagrees and why it matters for review; do not resolve it by guessing")
    evidence_ids: list[EvidenceId] = Field(min_length=2, max_length=10)


class _Cited(BaseModel):
    def cited_ids(self) -> set[str]:
        return set()

    @model_validator(mode="after")
    def references_cover_citations(self):
        missing = self.cited_ids() - set(self.evidence_references)
        if missing:
            raise ValueError(f"evidence_references must include every cited ID; missing {sorted(missing)}")
        return self


class InvestigationResult(_Cited):
    model_config = ConfigDict(extra="forbid")
    case_id: UUID
    outcome: Literal["complete", "insufficient_evidence"] = Field(description=OUTCOME_DESCRIPTION)
    summary: str = Field(min_length=1, max_length=1500,
                         description="Describe novelty only within the retrieved window (e.g. not seen in the "
                                     "retrieved 30 days); never first-time or first-ever")
    observed_signals: list[Signal] = Field(max_length=10)
    evidence_references: list[EvidenceId] = Field(max_length=60)
    plausible_legitimate_explanations: list[Explanation] = Field(max_length=8)
    conflicting_evidence: list[Conflict] = Field(default_factory=list, max_length=5)
    recommended_analyst_checks: list[str] = Field(max_length=8)
    missing_information: list[str] = Field(max_length=8)
    limitations: list[str] = Field(max_length=8)

    def cited_ids(self) -> set[str]:
        return ({e for s in self.observed_signals for e in s.evidence_ids}
                | {e for x in self.plausible_legitimate_explanations for e in x.evidence_ids}
                | {e for c in self.conflicting_evidence for e in c.evidence_ids})


class QuestionAnswer(_Cited):
    model_config = ConfigDict(extra="forbid")
    case_id: UUID
    outcome: Literal["complete", "insufficient_evidence"] = Field(description=OUTCOME_DESCRIPTION)
    answer: str = Field(min_length=1, max_length=1000)
    supporting_evidence: list[Signal] = Field(max_length=8)
    evidence_references: list[EvidenceId] = Field(max_length=40)
    missing_information: list[str] = Field(max_length=8)
    limitations: list[str] = Field(max_length=8)

    def cited_ids(self) -> set[str]:
        return {e for s in self.supporting_evidence for e in s.evidence_ids}


# Evidence each request must have before it can be complete (checked in application code).
# Guidance stays optional except for the guidance intent, whose purpose is retrieval.
REQUIRED_EVIDENCE = {
    "investigation": ("decision", "request", "history"),
    "explain_decision": ("decision", "request"),
    "account_activity": ("decision", "request", "history"),
    "pattern_check": ("decision", "request", "patterns"),
    "guidance": ("decision", "request", "guidance"),
}
EVIDENCE_TOOLS = {"decision": "get_transaction_evidence", "request": "get_transaction_evidence",
                  "history": "get_account_history", "patterns": "inspect_fraud_patterns",
                  "guidance": "retrieve_guidance"}

QUESTION_INTENTS = {
    # Bounded intent schema: each intent may use only these tools.
    "explain_decision": ["get_transaction_evidence", "inspect_fraud_patterns"],
    "account_activity": ["get_transaction_evidence", "get_account_history"],
    "pattern_check": ["get_transaction_evidence", "get_account_history", "inspect_fraud_patterns"],
    "guidance": ["get_transaction_evidence", "retrieve_guidance"],
}


class CaseQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["explain_decision", "account_activity", "pattern_check", "guidance"]
    question: str = Field(min_length=3, max_length=300)
