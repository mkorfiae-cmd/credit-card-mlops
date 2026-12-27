import json

import joblib
import numpy as np
import pytest
import torch

from src.features import FEATURES
from src.scoring_mlp import V3, checksum, load_network, probabilities, transform
from src.train_model import evaluate, load_part
from src.train_nn import best_threshold


def test_v3_artifacts():
    info = json.loads((V3 / "model.json").read_text())
    for name, digest in info["files"].items():
        assert checksum(V3 / name) == digest
    pre = joblib.load(V3 / "preprocessor.joblib")
    train, _ = load_part("train")
    assert list(pre.feature_names_in_) == FEATURES
    assert pre.named_transformers_["numeric"][1].n_samples_seen_ == len(train)
    model = load_network()
    assert not model.training
    assert all(torch.isfinite(value).all() for value in model.parameters())
    for name in ("validation", "test"):
        frame, y = load_part(name)
        x = transform(pre, frame)
        assert x.dtype == np.float32 and x.shape == (len(y), info["width"])
        scores = probabilities(model, x)
        assert np.isfinite(scores).all()
        expected = info["test"] if name == "test" else info["validation"]["v3"]
        assert evaluate(y, scores, info["threshold"]) == pytest.approx(expected)
        if name == "validation":
            assert best_threshold(y, scores) == pytest.approx(info["threshold"])
        np.testing.assert_allclose(scores, probabilities(load_network(), x), atol=1e-6)


def test_threshold():
    assert best_threshold([0, 0, 1, 1], [0.1, 0.2, 0.3, 0.9]) == pytest.approx(0.3)
