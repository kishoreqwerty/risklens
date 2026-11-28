import hashlib
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas import TransactionInput


class Thresholds(BaseModel):
    model_config = ConfigDict(extra="forbid")
    review_amount_minor: int = Field(strict=True, gt=0)
    block_amount_minor: int = Field(strict=True, gt=0)

    @model_validator(mode="after")
    def ordered(self):
        if self.review_amount_minor >= self.block_amount_minor:
            raise ValueError("Review threshold must be below block threshold")
        return self


class Rules(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = Field(min_length=1)
    currencies: dict[str, Thresholds] = Field(min_length=1)
    review_categories: list[str]

    @classmethod
    def load(cls, path: Path):
        return cls.model_validate_json(path.read_text())

    @property
    def digest(self):
        canonical = json.dumps(self.model_dump(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    def evaluate(self, transaction: TransactionInput):
        limits = self.currencies.get(transaction.currency)
        if limits is None:
            return "review", ["UNSUPPORTED_CURRENCY"]
        if transaction.amount_minor >= limits.block_amount_minor:
            return "block", ["AMOUNT_BLOCK_THRESHOLD"]
        reasons = []
        if transaction.amount_minor >= limits.review_amount_minor:
            reasons.append("AMOUNT_REVIEW_THRESHOLD")
        if transaction.merchant_category in self.review_categories:
            reasons.append("CATEGORY_REQUIRES_REVIEW")
        return ("review", reasons) if reasons else ("allow", ["NO_RULE_TRIGGERED"])
