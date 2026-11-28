"""Decision policy combining rule outcomes with model scores.

1. Rules run first. Rule-triggered review and block outcomes, and their reason codes,
   are never changed.
2. Only an otherwise allowed transaction can be escalated, and only to review:
   XGBoost fraud probability >= fraud_review_threshold -> review, MODEL_FRAUD_SCORE_REVIEW.
3. The Isolation Forest anomaly score is a separate signal, not a probability. With
   anomaly_policy_enabled false (the default, "shadow mode") it is recorded but never
   changes the decision. When enabled, an allowed transaction whose anomaly score meets
   anomaly_review_threshold and whose fraud score did not trigger -> review,
   ANOMALY_ONLY_REVIEW. Do not enable it until the anomaly signal is redesigned and
   evaluated (docs/MODEL_REPORT.md).
4. Rule-only fallback: when no fraud probability is available (model unavailable,
   stale or invalid features), the rule decision is returned unchanged. The reason is
   recorded in model_assessment.fallback_reason, not in reason_codes.
5. The model never blocks.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class PolicyConfig:
    fraud_review_threshold: float
    anomaly_review_threshold: float
    anomaly_policy_enabled: bool = False


def apply_policy(
    rule_action: str,
    rule_reasons: list[str],
    fraud_probability: float | None,
    anomaly_score: float | None,
    config: PolicyConfig | None,
) -> tuple[str, list[str]]:
    if config is None or fraud_probability is None or rule_action != "allow":
        return rule_action, list(rule_reasons)
    if fraud_probability >= config.fraud_review_threshold:
        return "review", ["MODEL_FRAUD_SCORE_REVIEW"]
    if (
        config.anomaly_policy_enabled
        and anomaly_score is not None
        and anomaly_score >= config.anomaly_review_threshold
    ):
        return "review", ["ANOMALY_ONLY_REVIEW"]
    return rule_action, list(rule_reasons)
