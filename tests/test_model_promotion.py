"""Model promotion and rollback tooling (Phase 7): GET /health/model, scripts/model_promote.py validate/verify/previous.
No database: the endpoint and the validator run without one (the app is not entered, so no pool is opened)."""

import json
import shutil

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.settings import Settings
from scripts import model_promote

KEYS = {"promo-merchant": "promotion-test-key-at-least-24"}


def app_for(bundle=None, **overrides):
    settings = Settings(database_url="postgresql://unused/unused", merchant_api_keys=KEYS, _env_file=None,
                        model_bundle_path=bundle, **overrides)
    return TestClient(create_app(settings))


def test_health_model_reports_rules_only_by_default():
    model = app_for().get("/health/model").json()
    assert model["status"] == "unavailable" and model["reason"] == "MODEL_NOT_CONFIGURED"
    assert model["model_version"] is None and model["anomaly_policy"] == "shadow"


def test_health_model_reports_the_loaded_bundle_with_isolation_forest_in_shadow(model_bundles):
    model = app_for(model_bundles["v1"]).get("/health/model").json()
    assert (model["status"], model["model_version"], model["anomaly_policy"]) == ("loaded", "test-model-v1", "shadow")
    assert model["fraud_review_threshold"] == 0.5 and model["feature_schema_version"] == "txn-features-v1"
    assert model["bundle_directory"] == "v1"


def test_health_model_shows_a_load_failure(model_bundles, tmp_path):
    broken = tmp_path / "broken"
    shutil.copytree(model_bundles["v1"], broken)
    (broken / "xgboost.json").write_text("{}")
    model = app_for(broken).get("/health/model").json()
    assert (model["status"], model["reason"]) == ("unavailable", "MODEL_LOAD_FAILED")


@pytest.fixture
def api_env(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused/unused")
    monkeypatch.setenv("MERCHANT_API_KEYS", json.dumps(KEYS))
    for name in ("MODEL_BUNDLE_PATH", "MODEL_REQUIRED", "MODEL_FRAUD_REVIEW_THRESHOLD", "MODEL_ANOMALY_REVIEW_THRESHOLD"):
        monkeypatch.delenv(name, raising=False)


def test_validate_accepts_a_valid_bundle_and_reports_its_version(api_env, model_bundles, capsys):
    assert model_promote.validate(str(model_bundles["v2"])) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["valid"] is True and out["model_version"] == "test-model-v2" and out["anomaly_policy"] == "shadow"


@pytest.mark.parametrize("damage, message", [
    ("checksum", "Checksum mismatch for artifact xgboost"),
    ("schema", "Bundle feature schema does not match the serving contract"),
    ("threshold", "fraud_review threshold"),
    ("missing", "No such file"),
])
def test_validate_refuses_invalid_or_incompatible_bundles_with_a_clear_reason(api_env, model_bundles, tmp_path,
                                                                              capsys, damage, message):
    candidate = tmp_path / "candidate"
    if damage != "missing":
        shutil.copytree(model_bundles["v2"], candidate)
    if damage == "checksum":
        with open(candidate / "xgboost.json", "ab") as handle:
            handle.write(b" ")
    elif damage in ("schema", "threshold"):
        manifest = json.loads((candidate / "manifest.json").read_text())
        if damage == "schema":
            manifest["feature_schema_version"] = "txn-features-v0"
        else:
            manifest["thresholds"].pop("fraud_review")
        (candidate / "manifest.json").write_text(json.dumps(manifest))
    assert model_promote.validate(str(candidate)) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "INVALID candidate" in captured.err and message in captured.err


def test_verify_compares_the_serving_version(monkeypatch, capsys):
    served = {"status": "loaded", "reason": None, "model_version": "m-a"}
    monkeypatch.setattr(model_promote, "serving", lambda api: served)
    assert model_promote.verify("http://x", "m-a") == 0
    assert model_promote.verify("http://x", "m-b") == 1 and "MISMATCH" in capsys.readouterr().err
    served.update(status="unavailable", reason="MODEL_LOAD_FAILED", model_version=None)
    assert model_promote.verify("http://x", "rules-only") == 1  # a load failure is not the rules-only default
    served.update(reason="MODEL_NOT_CONFIGURED")
    assert model_promote.verify("http://x", "rules-only") == 0


def test_previous_undoes_promotions_in_order(tmp_path, capsys):
    log = str(tmp_path / "promotions.jsonl")
    assert model_promote.previous(log) == 1  # no history: nothing to roll back to
    model_promote.record(log, "promote", "", "artifacts/a", "m-a", "rules-only")
    model_promote.record(log, "promote", "artifacts/a", "artifacts/b", "m-b", "m-a")
    capsys.readouterr()

    def target():
        assert model_promote.previous(log) == 0
        return json.loads(capsys.readouterr().out)

    assert target() == {"path": "artifacts/a", "version": "m-a", "undoes": "m-b"}
    model_promote.record(log, "rollback", "artifacts/b", "artifacts/a", "m-a", "m-b")
    capsys.readouterr()
    assert target() == {"path": "", "version": "rules-only", "undoes": "m-a"}  # a second rollback: rules-only
    model_promote.record(log, "rollback", "artifacts/a", "", "rules-only", "m-a")
    assert model_promote.previous(log) == 1  # nothing left in effect
