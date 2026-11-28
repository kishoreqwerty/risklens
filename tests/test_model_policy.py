import pytest

from app.model_policy import PolicyConfig, apply_policy

SHADOW = PolicyConfig(fraud_review_threshold=0.5, anomaly_review_threshold=0.6, anomaly_policy_enabled=False)
ENABLED = PolicyConfig(fraud_review_threshold=0.5, anomaly_review_threshold=0.6, anomaly_policy_enabled=True)
RULES = {
    "allow": ["NO_RULE_TRIGGERED"],
    "review": ["AMOUNT_REVIEW_THRESHOLD"],
    "block": ["AMOUNT_BLOCK_THRESHOLD"],
}


@pytest.mark.parametrize(
    "rule,probability,anomaly,config,expected",
    [
        ("allow", 0.1, 0.1, SHADOW, ("allow", ["NO_RULE_TRIGGERED"])),
        ("allow", 0.5, 0.1, SHADOW, ("review", ["MODEL_FRAUD_SCORE_REVIEW"])),
        # Shadow mode: anomaly never changes the decision.
        ("allow", 0.1, 0.99, SHADOW, ("allow", ["NO_RULE_TRIGGERED"])),
        ("allow", 0.1, 0.99, ENABLED, ("review", ["ANOMALY_ONLY_REVIEW"])),
        ("allow", 0.9, 0.99, ENABLED, ("review", ["MODEL_FRAUD_SCORE_REVIEW"])),
        ("allow", 0.1, None, ENABLED, ("allow", ["NO_RULE_TRIGGERED"])),
        # Rule-triggered outcomes are preserved exactly.
        ("review", 0.99, 0.99, ENABLED, ("review", ["AMOUNT_REVIEW_THRESHOLD"])),
        ("block", 0.99, 0.99, ENABLED, ("block", ["AMOUNT_BLOCK_THRESHOLD"])),
        ("review", 0.0, 0.0, SHADOW, ("review", ["AMOUNT_REVIEW_THRESHOLD"])),
    ],
)
def test_policy(rule, probability, anomaly, config, expected):
    assert apply_policy(rule, RULES[rule], probability, anomaly, config) == expected


@pytest.mark.parametrize("config", [None, SHADOW])
def test_rule_only_fallback_without_probability(config):
    for rule, reasons in RULES.items():
        assert apply_policy(rule, reasons, None, 0.99, config) == (rule, reasons)


def test_model_never_blocks():
    assert apply_policy("allow", ["NO_RULE_TRIGGERED"], 1.0, 1.0, ENABLED)[0] == "review"
