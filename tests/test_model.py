import json

import joblib
import numpy as np
import pytest

from src.features import FEATURES, MODELS
from src.train_model import evaluate, load_part


@pytest.mark.parametrize("name", ["logistic", "forest"])
def test_round_trip(name, tmp_path):
    model = joblib.load(MODELS / f"{name}.joblib")
    assert list(model.feature_names_in_) == FEATURES
    x, _ = load_part("validation")
    before = model.predict_proba(x.iloc[:32])[:, 1]
    assert np.all((0 <= before) & (before <= 1))
    path = tmp_path / "roundtrip.joblib"
    joblib.dump(model, path)
    after = joblib.load(path).predict_proba(x.iloc[:32])[:, 1]
    np.testing.assert_array_equal(before, after)


def test_winner():
    info = json.loads((MODELS / "pd01.json").read_text())
    scores = info["validation_auc"]
    assert info["winner"] == max(scores, key=scores.get)
    assert info["threshold"] == 0.5
    x, y = load_part("test")
    model = joblib.load(MODELS / (info["winner"] + ".joblib"))
    assert evaluate(y, model.predict_proba(x)[:, 1], 0.5) == pytest.approx(info["test"])
