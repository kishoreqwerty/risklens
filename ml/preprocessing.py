"""Training-fitted encoding, saved as JSON and versioned with the models.

numpy-only so the API can load it without pandas. Accepts pandas objects as input too.
"""

import json
from dataclasses import asdict, dataclass

import numpy as np

from app.features import FEATURE_SCHEMA_VERSION, NUMERIC_FEATURES, OTHER_CATEGORY, feature_names


@dataclass
class Preprocessor:
    feature_schema_version: str
    categories: list[str]
    feature_names: list[str]
    means: list[float]
    scales: list[float]

    @classmethod
    def fit(cls, features, categories):
        observed = {str(value) for value in np.asarray(categories, dtype=object)}
        vocabulary = sorted(observed - {OTHER_CATEGORY}) + [OTHER_CATEGORY]
        unfitted = cls(FEATURE_SCHEMA_VERSION, vocabulary, feature_names(vocabulary), [], [])
        matrix = unfitted.transform(features, categories)
        scales = matrix.std(axis=0)
        unfitted.means = matrix.mean(axis=0).tolist()
        unfitted.scales = np.where(scales > 0, scales, 1.0).tolist()
        return unfitted

    def transform(self, features, categories) -> np.ndarray:
        """Unscaled design matrix for tree models. `features` is indexable by feature name."""
        values = np.asarray(categories, dtype=object)
        known = np.where(np.isin(values, self.categories), values, OTHER_CATEGORY)
        one_hot = (known[:, None] == np.array(self.categories, dtype=object)[None, :]).astype(float)
        numeric = np.column_stack([np.asarray(features[name], dtype=float) for name in NUMERIC_FEATURES])
        return np.hstack([numeric, one_hot])

    def scale(self, matrix: np.ndarray) -> np.ndarray:
        """Standardized design matrix for the linear baseline (training statistics only)."""
        return (matrix - np.array(self.means)) / np.array(self.scales)

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, sort_keys=True)

    @classmethod
    def from_json(cls, text: str):
        values = json.loads(text)
        if values["feature_schema_version"] != FEATURE_SCHEMA_VERSION:
            raise ValueError(f"Unsupported feature schema {values['feature_schema_version']}")
        return cls(**values)
