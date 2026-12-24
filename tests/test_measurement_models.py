"""Regression tests for publication-age training and independent targets."""
import json
from contextlib import closing
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import ml_model
import smm_poiskovik_engagement_tracker as tracker
from measurement_timing import checkpoint_clause


class MeasurementModelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "tracker.sqlite3"
        self.model = Path(self.tmp.name) / "metric.json"
        tracker.init_db(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_store_splits_cluster_by_publication(self):
        topic = {"members": [{"id": 1, "timestamp": 1000, "text": "first"},
                             {"id": 2, "timestamp": 2000, "text": "second"}]}
        self.assertEqual(tracker.store_observations(self.db, "golos", [topic]), 2)
        self.assertEqual(tracker.store_observations(self.db, "golos", [topic]), 0)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT published_at FROM observations ORDER BY published_at").fetchall(),
                             [(1000,), (2000,)])

    def test_training_rejects_late_legacy_measurements_and_missing_reach(self):
        with closing(sqlite3.connect(self.db)) as db:
            for i in range(35):
                stamp = 100000 + i * 10000
                db.execute("""INSERT INTO observations
                    (observation_id,audience,audience_name,member_posts_json,member_ids_json,
                     predicted_at,published_at,score,prediction,created_at,
                     completed_3h,measured_at_3h,views_at_3h,likes_at_3h)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (str(i), "golos", "Голос", json.dumps([{"timestamp": stamp, "text": "новость"}]),
                     json.dumps([i]), stamp, stamp, 1, "test", stamp,
                     1, stamp + 10800 + (2000 if i == 34 else 0), 100+i, i % 4))
            db.commit()
        result = ml_model.train_metric(self.db, self.model, metric="likes", horizon=3, audience="golos")
        self.assertEqual(result["samples"], 34)
        self.assertTrue(result["trained"])
        reach = ml_model.train_metric(self.db, self.model, metric="reach_non_subscribers", horizon=3, audience="golos")
        self.assertEqual(reach["samples"], 0)
        self.assertFalse(reach["trained"])
        value, samples, _, _ = ml_model.predict_metric([0.0]*len(ml_model.FEATURES),
                                                     metric="likes", horizon=3, model_path=self.model)
        self.assertIsNotNone(value)
        self.assertEqual(samples, 34)

    def test_old_models_are_not_used_after_clock_change(self):
        self.model.write_text(json.dumps({"features": list(ml_model.FEATURES),
                                          "samples": 100, "coefficients": [1.0]*20}), encoding="utf-8")
        self.assertEqual(ml_model.predict([0.0]*len(ml_model.FEATURES), model_path=self.model),
                         (None, 0, 1.0))

    def test_invalid_horizon_is_rejected(self):
        with self.assertRaises(ValueError):
            checkpoint_clause(2)


if __name__ == "__main__":
    unittest.main()

