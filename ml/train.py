"""Train and evaluate Phase 2 models on the verified dataset.

    python -m ml.train [--config config/training.json] [--output-root artifacts/models]

Steps: verify dataset checksums, build txn-features-v1 for every row, split by time with
a label-maturity gap, fit preprocessing on training rows only, train logistic regression,
XGBoost and Isolation Forest, choose thresholds on validation, evaluate once on test,
check training/serving feature parity, save a versioned bundle, reload it, and confirm
the reloaded bundle reproduces the evaluated scores.
"""

import argparse
import hashlib
import itertools
import json
import math
import platform
import time
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import sklearn
import xgboost
from sklearn.ensemble import IsolationForest
from sklearn.linear_model import LogisticRegression

from app.features import FEATURE_SCHEMA_VERSION, NUMERIC_FEATURES, PriorTransaction, compute_features
from app.model_policy import PolicyConfig, apply_policy
from app.rules import Rules
from app.schemas import TransactionInput
from ml.checksums import sha256_file
from ml.dataset import load_dataset, load_spec
from ml.evaluate import account_bootstrap, flag_metrics, ranking_metrics, threshold_for_budget
from ml.features import build_features
from ml.preprocessing import Preprocessor
from ml.registry import load_bundle, logistic_scores, write_bundle

SOURCE_FILES = [
    "app/features.py",
    "app/model_policy.py",
    "app/rules.py",
    "ml/checksums.py",
    "ml/dataset.py",
    "ml/evaluate.py",
    "ml/features.py",
    "ml/preprocessing.py",
    "ml/registry.py",
    "ml/train.py",
]
AMOUNT_BANDS_MINOR = [0, 2_000, 10_000, 50_000, 100_000, math.inf]


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def split_masks(occurred_at: pd.Series, splits: dict):
    validation_start = pd.Timestamp(splits["validation_start"])
    test_start = pd.Timestamp(splits["test_start"])
    gap = pd.Timedelta(days=splits["label_maturity_days"])
    if not validation_start < test_start - gap:
        raise ValueError("Validation window is empty")
    masks = {
        "train": occurred_at < validation_start - gap,
        "validation": (occurred_at >= validation_start) & (occurred_at < test_start - gap),
        "test": occurred_at >= test_start,
    }
    boundaries = {
        "train": [None, str(validation_start - gap)],
        "validation": [str(validation_start), str(test_start - gap)],
        "test": [str(test_start), None],
        "unused_label_maturity_gaps": [
            [str(validation_start - gap), str(validation_start)],
            [str(test_start - gap), str(test_start)],
        ],
    }
    return masks, boundaries


def split_summary(frame: pd.DataFrame, mask: pd.Series) -> dict:
    part = frame[mask]
    return {
        "rows": len(part),
        "fraud": int(part["label"].sum()),
        "prevalence": float(part["label"].mean()),
        "accounts": int(part["account_id"].nunique()),
        "first": str(part["occurred_at"].min()),
        "last": str(part["occurred_at"].max()),
    }


def rule_outcomes(rules: Rules, frame: pd.DataFrame):
    outcomes = []
    for row in frame.itertuples(index=False):
        transaction = TransactionInput.model_construct(
            external_id=row.event_id,
            account_id=row.account_id,
            amount_minor=int(row.amount_minor),
            currency=row.currency,
            merchant_category=row.merchant_category,
            occurred_at=row.occurred_at.to_pydatetime(),
        )
        outcomes.append(rules.evaluate(transaction))
    return outcomes


def parity_check(frame: pd.DataFrame, features: pd.DataFrame, positions: np.ndarray) -> dict:
    """Recompute features with the serving implementation and compare with bulk output."""
    seconds = (frame["occurred_at"] - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(seconds=1)
    seconds = seconds.to_numpy()
    groups = frame.groupby("account_id", sort=False).indices
    worst = {name: 0.0 for name in NUMERIC_FEATURES}
    for position in positions:
        row = frame.iloc[position]
        members = groups[row["account_id"]]
        age = seconds[position] - seconds[members]
        prior = members[(age > 0) & (age <= 30 * 86400 + 1)]
        history = [
            PriorTransaction(
                frame["occurred_at"].iat[i].to_pydatetime(),
                int(frame["amount_minor"].iat[i]),
                frame["merchant_category"].iat[i],
            )
            for i in prior
        ]
        expected = compute_features(
            int(row["amount_minor"]), row["merchant_category"], row["occurred_at"].to_pydatetime(), history
        )
        for name in NUMERIC_FEATURES:
            worst[name] = max(worst[name], abs(expected[name] - features[name].iat[position]))
    return {"rows_checked": len(positions), "max_abs_difference": worst, "passed": max(worst.values()) < 1e-9}


def slice_metrics(frame, labels, flagged, keys) -> list[dict]:
    rows = []
    for value in sorted(pd.unique(keys)):
        mask = keys == value
        metrics = flag_metrics(labels[mask], flagged[mask])
        rows.append({"slice": str(value), "rows": int(mask.sum()), "fraud": int(labels[mask].sum()), **metrics})
    return rows


def amount_band(amount_minor: np.ndarray) -> np.ndarray:
    labels = []
    for low, high in itertools.pairwise(AMOUNT_BANDS_MINOR):
        labels.append(f"[{low / 100:g}, {high / 100:g}) USD" if math.isfinite(high) else f">= {low / 100:g} USD")
    index = np.searchsorted(AMOUNT_BANDS_MINOR, amount_minor, side="right") - 1
    return np.array(labels)[index]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("config/training.json"))
    parser.add_argument("--output-root", type=Path, default=Path("artifacts/models"))
    parser.add_argument("--rules", type=Path, default=Path("config/rules.json"))
    args = parser.parse_args()
    timings = {}
    started = time.perf_counter()

    config = json.loads(args.config.read_text())
    spec = load_spec(Path(config["dataset_spec"]))
    frame = load_dataset(spec, Path(config["raw_dir"]))
    timings["load_and_verify_seconds"] = time.perf_counter() - started

    mark = time.perf_counter()
    features = build_features(frame)
    timings["features_seconds"] = time.perf_counter() - mark
    masks, boundaries = split_masks(frame["occurred_at"], config["splits"])
    splits = {name: split_summary(frame, mask) for name, mask in masks.items()}
    print(json.dumps({"splits": splits}, indent=2))

    train, validation, test = (masks[name].to_numpy() for name in ("train", "validation", "test"))
    preprocessor = Preprocessor.fit(features[train], frame.loc[train, "merchant_category"])
    matrix = {
        name: preprocessor.transform(features[mask], frame.loc[mask, "merchant_category"])
        for name, mask in (("train", train), ("validation", validation), ("test", test))
    }
    labels = {name: frame.loc[mask, "label"].to_numpy() for name, mask in (
        ("train", train), ("validation", validation), ("test", test))}
    seed, threads = config["seed"], config["threads"]

    mark = time.perf_counter()
    logistic = LogisticRegression(random_state=seed, **config["logistic_regression"])
    logistic.fit(preprocessor.scale(matrix["train"]), labels["train"])
    logistic_parameters = {"coef": logistic.coef_[0].tolist(), "intercept": float(logistic.intercept_[0])}
    timings["logistic_seconds"] = time.perf_counter() - mark

    mark = time.perf_counter()
    classifier = xgboost.XGBClassifier(random_state=seed, n_jobs=threads, **config["xgboost"])
    classifier.fit(matrix["train"], labels["train"], eval_set=[(matrix["validation"], labels["validation"])],
                   verbose=False)
    booster = classifier.get_booster()[: classifier.best_iteration + 1]
    timings["xgboost_seconds"] = time.perf_counter() - mark

    mark = time.perf_counter()
    forest_config = {key: value for key, value in config["isolation_forest"].items() if key != "reference_population"}
    forest = IsolationForest(random_state=seed, n_jobs=threads, **forest_config)
    forest.fit(matrix["train"])  # unlabeled reference population: all training-period rows
    timings["isolation_forest_seconds"] = time.perf_counter() - mark

    scores = {}
    for name in ("validation", "test"):
        scores[name] = {
            "logistic_regression": logistic_scores(logistic_parameters, preprocessor.scale(matrix[name])),
            "xgboost": booster.inplace_predict(matrix[name]),
            "isolation_forest": -forest.score_samples(matrix[name]),
        }

    thresholds = {
        "logistic_regression": threshold_for_budget(
            scores["validation"]["logistic_regression"], config["review_rate_budget"]),
        "xgboost": threshold_for_budget(scores["validation"]["xgboost"], config["review_rate_budget"]),
        "isolation_forest": threshold_for_budget(
            scores["validation"]["isolation_forest"], config["anomaly_rate_budget"]),
    }

    rules = Rules.load(args.rules)
    test_frame = frame[test].reset_index(drop=True)
    test_rules = rule_outcomes(rules, test_frame)
    validation_rules = rule_outcomes(rules, frame[validation])
    def policy(rule_list, split, anomaly_enabled):
        config = PolicyConfig(thresholds["xgboost"], thresholds["isolation_forest"], anomaly_enabled)
        actions, anomaly_only = [], []
        for index, (action, reasons) in enumerate(rule_list):
            final, final_reasons = apply_policy(action, reasons, float(scores[split]["xgboost"][index]),
                                                float(scores[split]["isolation_forest"][index]), config)
            actions.append(final)
            anomaly_only.append("ANOMALY_ONLY_REVIEW" in final_reasons)
        return np.array(actions), np.array(anomaly_only)

    evaluation = {"validation": {}, "test": {}}
    for split, rule_list in (("validation", validation_rules), ("test", test_rules)):
        y = labels[split]
        rule_actions = np.array([action for action, _ in rule_list])
        result = {"rules_baseline": {
            "rules_version": rules.version,
            "flagged_review_or_block": flag_metrics(y, rule_actions != "allow"),
            "decision_counts": {a: int((rule_actions == a).sum()) for a in ("allow", "review", "block")},
        }}
        for model in ("logistic_regression", "xgboost", "isolation_forest"):
            result[model] = {
                **ranking_metrics(y, scores[split][model]),
                "at_threshold": flag_metrics(y, scores[split][model] >= thresholds[model]),
            }
        # serving_policy: the API default (anomaly score in shadow mode).
        # anomaly_policy_enabled_reference: what enabling anomaly-only review would do.
        for key, anomaly_enabled in (("serving_policy", False), ("anomaly_policy_enabled_reference", True)):
            actions, anomaly_only = policy(rule_list, split, anomaly_enabled)
            result[key] = {
                "anomaly_policy_enabled": anomaly_enabled,
                "flagged_review_or_block": flag_metrics(y, actions != "allow"),
                "decision_counts": {a: int((actions == a).sum()) for a in ("allow", "review", "block")},
                "anomaly_only_review": {"count": int(anomaly_only.sum()), "fraud": int(y[anomaly_only].sum())},
            }
        evaluation[split] = result

    mark = time.perf_counter()
    test_accounts = test_frame["account_id"].to_numpy()
    for model in ("logistic_regression", "xgboost", "isolation_forest"):
        evaluation["test"][model]["account_bootstrap"] = account_bootstrap(
            labels["test"], scores["test"][model], test_accounts, thresholds[model],
            config["bootstrap"]["replicates"], seed)
    timings["bootstrap_seconds"] = time.perf_counter() - mark

    xgb_flags = scores["test"]["xgboost"] >= thresholds["xgboost"]
    train_accounts = set(frame.loc[train, "account_id"])
    unseen = ~np.isin(test_accounts, list(train_accounts))
    test_features = features[test].reset_index(drop=True)
    evaluation["test"]["xgboost_slices"] = {
        "merchant_category": slice_metrics(test_frame, labels["test"], xgb_flags,
                                           test_frame["merchant_category"].to_numpy()),
        "amount_band": slice_metrics(test_frame, labels["test"], xgb_flags,
                                     amount_band(test_frame["amount_minor"].to_numpy())),
        "has_prior_30d": slice_metrics(test_frame, labels["test"], xgb_flags,
                                       test_features["has_prior_30d"].to_numpy()),
        "account_seen_in_training": slice_metrics(test_frame, labels["test"], xgb_flags, ~unseen),
    }
    evaluation["account_overlap"] = {
        "test_accounts": len(set(test_accounts)),
        "test_accounts_not_in_training": len(set(test_accounts[unseen])),
        "note": "Temporal split, not group-disjoint: most test accounts also appear in training.",
    }
    gain = booster.get_score(importance_type="gain")
    names = preprocessor.feature_names
    evaluation["xgboost_gain_importance"] = sorted(
        ({"feature": names[int(key[1:])], "gain": value} for key, value in gain.items()),
        key=lambda item: -item["gain"])

    rng = np.random.default_rng(seed)
    test_positions = np.flatnonzero(test)
    ties = np.flatnonzero(frame.duplicated(["account_id", "occurred_at"], keep=False).to_numpy())
    sample = np.unique(np.concatenate([rng.choice(test_positions, 2000, replace=False),
                                       rng.choice(np.flatnonzero(train), 1000, replace=False), ties]))
    mark = time.perf_counter()
    evaluation["training_serving_parity"] = parity_check(frame, features, sample)
    timings["parity_seconds"] = time.perf_counter() - mark
    if not evaluation["training_serving_parity"]["passed"]:
        raise SystemExit("Training/serving feature parity check failed")

    versions = {
        "python": platform.python_version(),
        "numpy": np.__version__,
        "pandas": pd.__version__,
        "scikit-learn": sklearn.__version__,
        "xgboost": xgboost.__version__,
    }
    identity = {
        "dataset_files": spec["files"],
        "config": config,
        "rules_digest": rules.digest,
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
        "source_sha256": {path: sha256_file(Path(path)) for path in SOURCE_FILES},
        "library_versions": versions,
    }
    digest = hashlib.sha256(canonical(identity).encode()).hexdigest()
    model_version = f"fraud-{FEATURE_SCHEMA_VERSION}-{digest[:12]}"
    manifest = {
        "model_version": model_version,
        "identity_sha256": digest,
        "created_at": datetime.now(UTC).isoformat(),
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
        "feature_names": preprocessor.feature_names,
        "dataset": {key: spec[key] for key in ("dataset_id", "source", "kaggle_version", "license", "files")},
        "split_boundaries": boundaries,
        "split_summary": splits,
        "thresholds": {
            "fraud_review": thresholds["xgboost"],
            "anomaly_review": thresholds["isolation_forest"],
            "logistic_review": thresholds["logistic_regression"],
            "selected_on": "validation",
            "review_rate_budget": config["review_rate_budget"],
            "anomaly_rate_budget": config["anomaly_rate_budget"],
        },
        "xgboost_best_iteration": int(classifier.best_iteration),
        "identity": identity,
    }
    directory = args.output_root / model_version
    if directory.exists():
        raise SystemExit(f"{directory} already exists; identical inputs produce the same version")
    manifest = write_bundle(directory, preprocessor, booster, logistic_parameters, forest, manifest)

    bundle = load_bundle(directory)
    reloaded = {
        "xgboost": bundle.fraud_probability(matrix["test"]),
        "logistic_regression": bundle.logistic_probability(matrix["test"]),
        "isolation_forest": bundle.anomaly_score(matrix["test"]),
    }
    evaluation["bundle_reload_check"] = {
        model: float(np.max(np.abs(reloaded[model] - scores["test"][model]))) for model in reloaded
    }
    if max(evaluation["bundle_reload_check"].values()) > 1e-6:
        raise SystemExit("Reloaded bundle does not reproduce evaluated scores")
    timings["total_seconds"] = time.perf_counter() - started
    evaluation.update({"model_version": model_version, "thresholds": manifest["thresholds"],
                       "splits": splits, "split_boundaries": boundaries, "timings": timings})
    (directory / "evaluation.json").write_text(json.dumps(evaluation, indent=2, sort_keys=True))
    manifest["evaluation_report"] = {"file": "evaluation.json", "sha256": sha256_file(directory / "evaluation.json")}
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True))
    summary = {model: {key: evaluation["test"][model][key] for key in ("pr_auc", "roc_auc")}
               for model in ("logistic_regression", "xgboost", "isolation_forest")}
    print(json.dumps({"model_version": model_version, "directory": str(directory), "test": summary}, indent=2))


if __name__ == "__main__":
    main()
