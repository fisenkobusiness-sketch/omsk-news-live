"""Tests that model files are parsed once and refreshed after atomic updates."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import ml_model  # noqa: E402


def model_payload(samples: int, intercept: float = 0.0) -> dict:
    return {
        "data_version": ml_model.DATA_VERSION,
        "features": list(ml_model.FEATURES),
        "coefficients": [intercept] + [0.0] * len(ml_model.FEATURES),
        "samples": samples,
        "score_scale": 1.0,
    }


class ModelCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        ml_model._MODEL_CACHE.clear()

    def test_repeated_predictions_parse_one_unchanged_model(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.json"
            path.write_text(json.dumps(model_payload(31)), encoding="utf-8")

            with patch("ml_model.json.loads", wraps=json.loads) as parse:
                first = ml_model.predict([0.0] * len(ml_model.FEATURES), model_path=path)
                second = ml_model.predict([0.0] * len(ml_model.FEATURES), model_path=path)

            self.assertEqual(first, second)
            self.assertEqual(first[1], 31)
            self.assertEqual(parse.call_count, 1)

    def test_model_is_reloaded_after_file_changes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.json"
            features = [0.0] * len(ml_model.FEATURES)
            path.write_text(json.dumps(model_payload(31, 0.0)), encoding="utf-8")
            first = ml_model.predict(features, model_path=path)

            # A different size also makes the test reliable on filesystems with
            # coarse timestamp precision.
            path.write_text(json.dumps(model_payload(132, 0.1)), encoding="utf-8")
            second = ml_model.predict(features, model_path=path)

            self.assertEqual(first[1], 31)
            self.assertEqual(second[1], 132)
            self.assertGreater(second[0], first[0])

    def test_missing_model_is_retried_after_file_appears(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.json"
            features = [0.0] * len(ml_model.FEATURES)
            self.assertEqual(ml_model.predict(features, model_path=path), (None, 0, 1.0))

            path.write_text(json.dumps(model_payload(31)), encoding="utf-8")
            self.assertEqual(ml_model.predict(features, model_path=path)[1], 31)


if __name__ == "__main__":
    unittest.main()

