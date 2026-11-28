"""Versioned model bundles: preprocessing + models + manifest, saved and loaded together.

Load only bundles you produced locally. joblib files are pickles and can execute code
when loaded, so every artifact checksum is verified against manifest.json first.
XGBoost and the logistic baseline use JSON formats that do not execute code.
"""

import json
from dataclasses import dataclass
from pathlib import Path

import joblib
import numpy as np
import xgboost

from ml.checksums import sha256_file
from ml.preprocessing import Preprocessor

ARTIFACT_FILES = {
    "preprocessor": "preprocessor.json",
    "xgboost": "xgboost.json",
    "logistic": "logistic.json",
    "isolation_forest": "isolation_forest.joblib",
}


def logistic_scores(parameters: dict, scaled: np.ndarray) -> np.ndarray:
    logits = scaled @ np.array(parameters["coef"]) + parameters["intercept"]
    return 1.0 / (1.0 + np.exp(-logits))


@dataclass
class Bundle:
    directory: Path
    manifest: dict
    preprocessor: Preprocessor
    booster: xgboost.Booster
    logistic: dict
    isolation_forest: object

    @property
    def version(self) -> str:
        return self.manifest["model_version"]

    def fraud_probability(self, matrix: np.ndarray) -> np.ndarray:
        return self.booster.inplace_predict(matrix)

    def logistic_probability(self, matrix: np.ndarray) -> np.ndarray:
        return logistic_scores(self.logistic, self.preprocessor.scale(matrix))

    def anomaly_score(self, matrix: np.ndarray) -> np.ndarray:
        """Higher is more anomalous. Not a probability."""
        return -self.isolation_forest.score_samples(matrix)


def write_bundle(directory: Path, preprocessor, booster, logistic: dict, isolation_forest, manifest: dict):
    directory.mkdir(parents=True, exist_ok=False)
    (directory / ARTIFACT_FILES["preprocessor"]).write_text(preprocessor.to_json())
    booster.save_model(directory / ARTIFACT_FILES["xgboost"])
    (directory / ARTIFACT_FILES["logistic"]).write_text(json.dumps(logistic, indent=2, sort_keys=True))
    joblib.dump(isolation_forest, directory / ARTIFACT_FILES["isolation_forest"])
    manifest = dict(manifest)
    manifest["artifacts"] = {
        name: {"file": file, "sha256": sha256_file(directory / file)} for name, file in ARTIFACT_FILES.items()
    }
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True))
    return manifest


def load_bundle(directory: Path) -> Bundle:
    directory = Path(directory).resolve()
    manifest = json.loads((directory / "manifest.json").read_text())
    for name, entry in manifest["artifacts"].items():
        path = (directory / entry["file"]).resolve()
        if path.parent != directory:
            raise ValueError(f"Artifact {name} points outside the bundle directory")
        if sha256_file(path) != entry["sha256"]:
            raise ValueError(f"Checksum mismatch for artifact {name}; refusing to load")
    files = {name: directory / entry["file"] for name, entry in manifest["artifacts"].items()}
    preprocessor = Preprocessor.from_json(files["preprocessor"].read_text())
    if preprocessor.feature_names != manifest["feature_names"]:
        raise ValueError("Preprocessor feature names do not match manifest")
    booster = xgboost.Booster()
    booster.load_model(files["xgboost"])
    return Bundle(
        directory=directory,
        manifest=manifest,
        preprocessor=preprocessor,
        booster=booster,
        logistic=json.loads(files["logistic"].read_text()),
        isolation_forest=joblib.load(files["isolation_forest"]),
    )
