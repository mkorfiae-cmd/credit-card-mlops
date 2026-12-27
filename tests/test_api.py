import json
from pathlib import Path

import joblib
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app import api
from src.features import FEATURES, MODELS, clean_features


def test_application_schema(sample):
    assert list(api.Application.model_fields) == FEATURES
    assert set(sample) == set(FEATURES)


@pytest.fixture
def sample():
    return json.loads(Path(__file__).with_name("sample.json").read_text())


@pytest.fixture(scope="module")
def client():
    with TestClient(api.app) as session:
        yield session


def test_readiness(client):
    result = client.get("/health/ready")
    assert result.status_code == 200
    assert result.json() == {"status": "ready", "model_version": "pd01"}


@pytest.mark.parametrize("changes", [{}, {"EDUCATION": 6, "MARRIAGE": 0}])
def test_prediction(client, sample, changes):
    sample.update(changes)
    info = json.loads((MODELS / "pd01.json").read_text())
    model = joblib.load(MODELS / (info["winner"] + ".joblib"))
    probability = model.predict_proba(clean_features(pd.DataFrame([sample])))[0, 1]
    result = client.post("/predict", json=sample)
    assert result.status_code == 200
    assert result.json() == {
        "prediction": int(probability >= info["threshold"]),
        "probability": pytest.approx(probability, abs=1e-12),
        "model_version": "pd01",
    }


def test_invalid_requests(client, sample):
    for payload in ({"AGE": 24}, dict(sample, target=1), dict(sample, AGE="24")):
        assert client.post("/predict", json=payload).status_code == 422


def test_missing_model(monkeypatch, tmp_path, sample):
    monkeypatch.setattr(api, "MODELS", tmp_path)
    with TestClient(api.app) as session:
        assert session.get("/health/ready").status_code == 503
        assert session.post("/predict", json=sample).status_code == 503


@pytest.mark.parametrize("version", ["v3", "v3-int8"])
def test_onnx_api(monkeypatch, sample, version):
    from app.model_handler import OnnxScorer

    monkeypatch.setenv("MODEL_VERSION", version)
    with TestClient(api.app) as session:
        result = session.post("/predict?model_version=pd01", json=sample)
        assert result.status_code == 200
        assert result.json()["model_version"] == version
        assert session.get("/model/info").json()["model_version"] == version
        assert result.headers["X-Request-ID"]
        assert float(result.headers["X-Duration-Ms"]) >= 0
        direct = OnnxScorer(MODELS.parent, version)
        assert result.json() == direct.predict(sample)
        direct.engine.close()


def test_corrupt_bundle(monkeypatch, tmp_path):
    import shutil

    for folder in ("validation_onnx", "v3", "onnx_fp32"):
        shutil.copytree(MODELS.parent / folder, tmp_path / folder)
    (tmp_path / "onnx_fp32/model.onnx").write_bytes(b"bad")
    monkeypatch.setattr(api, "MODELS", tmp_path / "model")
    monkeypatch.setenv("MODEL_VERSION", "v3")
    with TestClient(api.app) as session:
        assert session.get("/health/ready").status_code == 503


def test_invalid_device(monkeypatch):
    monkeypatch.setenv("MODEL_VERSION", "v3")
    monkeypatch.setenv("MODEL_DEVICE", "invalid")
    with TestClient(api.app) as session:
        assert session.get("/health/ready").status_code == 503
