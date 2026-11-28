"""Load the Sparkov dataset, verify checksums, and map it onto the transaction contract."""

import json
from pathlib import Path

import pandas as pd

from ml.checksums import sha256_file

# Only these source columns are read. Personal/location/merchant-name fields are never loaded.
SOURCE_COLUMNS = ["trans_date_trans_time", "cc_num", "category", "amt", "trans_num", "is_fraud"]
CONTRACT_COLUMNS = [
    "event_id",
    "account_id",
    "amount_minor",
    "currency",
    "merchant_category",
    "occurred_at",
    "label",
]


def load_spec(path: Path) -> dict:
    return json.loads(path.read_text())


def verify_files(spec: dict, raw_dir: Path) -> dict[str, str]:
    missing = [name for name in spec["files"] if not (raw_dir / name).is_file()]
    if missing:
        raise FileNotFoundError(
            f"Missing dataset files in {raw_dir}: {missing}. See docs/DATA_CARD.md for download steps."
        )
    observed = {name: sha256_file(raw_dir / name) for name in spec["files"]}
    for name, expected in spec["files"].items():
        if observed[name] != expected:
            raise ValueError(f"Checksum mismatch for {name}: expected {expected}, got {observed[name]}")
    return observed


def to_contract(frame: pd.DataFrame) -> pd.DataFrame:
    """Normalize source rows to API-compatible fields. Raises on contract violations."""
    amount_minor = (frame["amt"] * 100).round()
    if ((frame["amt"] * 100 - amount_minor).abs() > 1e-6).any():
        raise ValueError("Amounts with more than two decimal places")
    result = pd.DataFrame(
        {
            "event_id": frame["trans_num"].astype(str),
            "account_id": "card-" + frame["cc_num"].astype(str),
            "amount_minor": amount_minor.astype("int64"),
            "currency": "USD",
            "merchant_category": frame["category"].astype(str),
            # Source timestamps are naive. Interpret as UTC for ordering and durations.
            "occurred_at": pd.to_datetime(frame["trans_date_trans_time"], format="%Y-%m-%d %H:%M:%S").dt.tz_localize(
                "UTC"
            ),
            "label": frame["is_fraud"].astype("int8"),
        }
    )
    if result.isna().any().any():
        raise ValueError("Null values in contract columns")
    if not result["amount_minor"].gt(0).all():
        raise ValueError("Non-positive amounts")
    if not result["label"].isin([0, 1]).all():
        raise ValueError("Labels outside {0, 1}")
    if result["event_id"].duplicated().any():
        raise ValueError("Duplicate event IDs")
    # Deterministic order: account, time, then event ID to break timestamp ties.
    return (
        result.sort_values(["account_id", "occurred_at", "event_id"], kind="mergesort")
        .reset_index(drop=True)[CONTRACT_COLUMNS]
    )


def load_dataset(spec: dict, raw_dir: Path) -> pd.DataFrame:
    verify_files(spec, raw_dir)
    frames = [
        pd.read_csv(raw_dir / name, usecols=SOURCE_COLUMNS, dtype={"cc_num": str, "trans_num": str})
        for name in sorted(spec["files"])
    ]
    return to_contract(pd.concat(frames, ignore_index=True))
