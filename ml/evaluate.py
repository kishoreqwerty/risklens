"""Evaluation helpers: thresholds under a review budget, metrics, account-level bootstrap."""

import math

import numpy as np
from sklearn.metrics import average_precision_score, roc_auc_score


def threshold_for_budget(scores: np.ndarray, budget: float) -> float:
    """Lowest threshold whose flagged share (scores >= threshold) does not exceed budget."""
    allowed = math.floor(budget * len(scores))
    if allowed <= 0:
        return math.inf
    ordered = np.sort(scores)[::-1]
    threshold = float(ordered[allowed - 1])
    while (scores >= threshold).sum() > allowed:  # ties at the boundary
        threshold = float(np.nextafter(threshold, math.inf))
    return threshold


def flag_metrics(labels: np.ndarray, flagged: np.ndarray) -> dict:
    labels = labels.astype(bool)
    flagged = flagged.astype(bool)
    tp = int((labels & flagged).sum())
    fp = int((~labels & flagged).sum())
    fn = int((labels & ~flagged).sum())
    legit = int((~labels).sum())
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    return {
        "flagged": int(flagged.sum()),
        "true_positives": tp,
        "false_positives": fp,
        "false_negatives": fn,
        "precision": precision,
        "recall": recall,
        "f1": 2 * precision * recall / (precision + recall) if precision + recall else 0.0,
        "review_rate": float(flagged.mean()),
        "false_positives_per_1000_legit": 1000 * fp / legit if legit else 0.0,
    }


def ranking_metrics(labels: np.ndarray, scores: np.ndarray) -> dict:
    return {
        "pr_auc": float(average_precision_score(labels, scores)),
        "roc_auc": float(roc_auc_score(labels, scores)),
        "prevalence": float(labels.mean()),
    }


def account_bootstrap(
    labels: np.ndarray,
    scores: np.ndarray,
    accounts: np.ndarray,
    threshold: float,
    replicates: int,
    seed: int,
) -> dict:
    """95% percentile intervals, resampling whole accounts to respect within-account correlation."""
    codes = np.unique(accounts, return_inverse=True)[1]
    order = np.argsort(codes, kind="stable")
    groups = np.split(order, np.flatnonzero(np.diff(codes[order])) + 1)
    rng = np.random.default_rng(seed)
    pr_auc, recall, precision = [], [], []
    for _ in range(replicates):
        chosen = rng.integers(0, len(groups), len(groups))
        index = np.concatenate([groups[i] for i in chosen])
        sample_labels = labels[index]
        if sample_labels.min() == sample_labels.max():
            continue
        sample_scores = scores[index]
        pr_auc.append(average_precision_score(sample_labels, sample_scores))
        metrics = flag_metrics(sample_labels, sample_scores >= threshold)
        recall.append(metrics["recall"])
        precision.append(metrics["precision"])

    def interval(values):
        return [float(np.percentile(values, 2.5)), float(np.percentile(values, 97.5))]

    return {
        "replicates_used": len(pr_auc),
        "pr_auc_95ci": interval(pr_auc),
        "recall_95ci": interval(recall),
        "precision_95ci": interval(precision),
    }
