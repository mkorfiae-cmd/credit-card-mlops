import json
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app import api
from src.drift import ab_quality, compare
from src.experiments import EventStore, assign
from src.features import FEATURES

SAMPLE = json.loads(Path(__file__).with_name("sample.json").read_text())


def test_stable_assignment_and_labels(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("EXPERIMENT_ID", "trial")
    monkeypatch.setenv("EXPERIMENT_SALT", "secret")
    path = tmp_path / "events.db"
    monkeypatch.setenv("EVENT_DB", str(path))
    groups = [assign(str(i), "trial", "secret") for i in range(3000)]
    assert 1350 <= groups.count("A") <= 1650
    for _ in range(2):
        with TestClient(api.app) as client:
            assert client.get("/model/info").json()["experiment_enabled"]
            assert client.post("/predict", json=SAMPLE).status_code == 422
            for arm in ("A", "B"):
                subject = str(groups.index(arm))
                result = client.post("/predict", json=SAMPLE, headers={"X-Subject-ID": subject})
                assert result.json()["model_version"] == {"A": "pd01", "B": "v3"}[arm]
                selected = api.app.state.scorer if arm == "A" else api.app.state.candidate
                assert result.headers["X-Model-Hash"] == selected.model_hash
    store = EventStore(path)
    rows = store.rows("trial")
    assert [r["arm"] for r in rows] == ["A", "B"] * 2
    assert "subject" not in str(rows) + capsys.readouterr().out
    assert set(json.loads(rows[0]["features"])) == set(FEATURES)
    store.attach([(rows[0]["id"], 0)] * 2)
    for conflict in [(rows[0]["id"], 1), ("unknown", 1)]:
        with pytest.raises(ValueError):
            store.attach([(rows[1]["id"], 1), conflict])
    assert [r["target"] for r in store.rows("trial")] == [0, None, None, None]
    assert ab_quality(pd.DataFrame(rows))["status"] == "insufficient_data"
    assert compare(None, pd.DataFrame(rows)) == {"coverage": 0, "status": "waiting"}


def test_ab_requires_salt(monkeypatch):
    monkeypatch.setenv("EXPERIMENT_ID", "trial")
    monkeypatch.delenv("EXPERIMENT_SALT", raising=False)
    with pytest.raises(ValueError, match="EXPERIMENT_SALT"):
        with TestClient(api.app):
            pass
