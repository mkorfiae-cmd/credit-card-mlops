import json
import subprocess
import sys

import pandas as pd
import pytest

from src import retrain
from src.drift import trigger
from src.features import FEATURES, LABEL, PREPARED


def sample_window():
    return pd.read_csv(PREPARED / "reserve.csv").rename(columns={"target": LABEL})


def test_labels_and_schema(tmp_path):
    data = sample_window()
    data.drop(columns=[LABEL]).to_csv(tmp_path / "window.csv", index=False)
    assert retrain.prepare_window(tmp_path, retrain.BASE) == "missing_labels"
    with pytest.raises(ValueError):
        retrain.validate_window(data.drop(columns=["AGE"]))
    with pytest.raises(ValueError):
        retrain.validate_window(data.assign(ID=1))
    with pytest.raises(ValueError):
        retrain.validate_window(data.assign(**{LABEL: 3}))
    data.loc[0, LABEL] = None
    assert retrain.validate_window(data) is None


def test_control_is_held_out(tmp_path, monkeypatch):
    data = sample_window()
    data.to_csv(tmp_path / "window.csv", index=False)
    historical = tmp_path / "historical"
    historical.mkdir()
    for part in PREPARED.glob("*.csv"):
        (historical / part.name).write_bytes(part.read_bytes())
    assert retrain.prepare_window(tmp_path, "1" * 32) == "insufficient_new_rows"
    data.assign(ID=data.ID + 100000).to_csv(tmp_path / "window.csv", index=False)
    assert retrain.prepare_window(tmp_path, "2" * 32) == "insufficient_new_rows"
    data.to_csv(tmp_path / "window.csv", index=False)
    assert retrain.prepare_window(tmp_path, retrain.BASE) is None
    folder = tmp_path / "artifacts/prepared"
    control = pd.read_csv(folder / "test.csv")
    assert set(control.ID) <= set(data.ID)
    for name in ("train", "validation"):
        part = pd.read_csv(folder / f"{name}.csv")
        assert not set(part.ID).intersection(control.ID)
        assert control.merge(part, on=FEATURES).empty
    monkeypatch.setitem(retrain.CONFIG, "min_control", len(data))
    assert retrain.prepare_window(tmp_path, retrain.BASE) == "insufficient_new_rows"


def test_release_gates():
    base = {"roc_auc": .78, "recall": .55}
    report = {"current": base, "candidate": base.copy(), "n": 1000, "api_ok": True,
              "p95_ms": 10, "bytes": 100000, "onnx_ok": True}
    assert not retrain.reasons(report, retrain.CONFIG)
    report["candidate"] = {"roc_auc": .55, "recall": .3}
    assert retrain.reasons(report, retrain.CONFIG) == ["auc", "recall"]
    report.update(n=30, api_ok=False, onnx_ok=False, p95_ms=5000, bytes=10**9)
    assert len(retrain.reasons(report, retrain.CONFIG)) == 7


def test_duplicate_events(tmp_path, monkeypatch):
    monkeypatch.setattr(retrain, "HOME", tmp_path)
    calls = []

    def execute(job, digest):
        calls.append(digest)
        return {"status": "prepared"}

    monkeypatch.setattr(retrain, "execute", execute)
    for cause in ("data", "drift"):
        retrain.enqueue(cause, retrain.BASE)
        monkeypatch.setattr(sys, "argv", ["retrain", cause, "--consume"])
        retrain.main()
        outcome = retrain.read(tmp_path / f"processed/{cause}/{retrain.BASE}.json")
        assert outcome["status"] == ("prepared" if cause == "data" else "duplicate")
    assert retrain.run("schedule", retrain.BASE)["status"] == "duplicate"
    assert calls == [retrain.BASE]
    with pytest.raises(ValueError):
        retrain.run("schedule", "../invalid")


def test_evidently_decision(tmp_path, monkeypatch):
    monkeypatch.setattr(retrain, "HOME", tmp_path)
    window = "a" * 32
    data = pd.read_csv(PREPARED / "reserve.csv")
    metrics = {"coverage": 1, "status": "measured", "drift": {"share": 0.0}}
    assert trigger(window, retrain.BASE, data, metrics)["decision"] == "stable"
    metrics["conditional_change"] = True
    metrics["coverage"] = 0.8
    assert trigger(window, retrain.BASE, data, metrics)["decision"] == "waiting"
    assert not (tmp_path / "inbox").exists()

    # Новая запись latest.json не должна менять версию уже измеренного окна.
    retrain.enqueue("data", "b" * 32)
    metrics["coverage"] = 1
    event = trigger(window, retrain.BASE, data, metrics)
    assert event["evidently"]["reason"] == "conditional_change"
    pending = retrain.read(tmp_path / f"inbox/drift/observed-{window}.json")
    assert pending["md5"] == retrain.BASE
    assert not pending["evidently"]["shifted"]


def test_drift_dag_and_schedule_use_different_samples(tmp_path, monkeypatch):
    monkeypatch.setattr(retrain, "HOME", tmp_path)
    monkeypatch.setenv("AIRFLOW_CTX_DAG_RUN_ID", "scheduled__test")
    monkeypatch.delenv("DELIVERY_REPOSITORY", raising=False)
    window = "c" * 32
    data = retrain.shifted_reserve(pd.read_csv(PREPARED / "reserve.csv"))
    metrics = {"coverage": 1, "status": "measured", "drift": {"share": retrain.CONFIG["drift_share"]}}

    def detect():
        return trigger(window, retrain.BASE, data, metrics, shifted=True)["decision"]

    monkeypatch.setattr(retrain, "execute", lambda job, digest: {"status": "prepared"})
    regular = retrain.run("schedule", retrain.BASE)
    assert detect() == "queued"
    assert detect() == "duplicate"
    monkeypatch.setattr(sys, "argv", ["retrain", "drift", "--consume"])
    retrain.main()
    processed = retrain.read(tmp_path / f"processed/drift/shifted-{window}.json")
    assert processed["run_id"] == "scheduled__test"
    assert processed["status"] == "prepared"
    assert processed["key"] != regular["key"]
    source = retrain.read(tmp_path / "jobs" / processed["key"] / "source.json")
    assert source["simulation"] and source["evidently"] == processed["evidently"]
    assert detect() == "duplicate"
    assert not list((tmp_path / "inbox/drift").glob("*.json"))


def test_shifted_training_matches_the_report(tmp_path):
    reserve = pd.read_csv(PREPARED / "reserve.csv")
    shifted = retrain.shifted_reserve(reserve)
    signal = {"shifted": True, "sha256": retrain.window_hash(shifted)}
    reserve.rename(columns={"target": LABEL}).to_csv(tmp_path / "window.csv", index=False)
    history = tmp_path / "historical"
    history.mkdir()
    for path in PREPARED.glob("*.csv"):
        (history / path.name).write_bytes(path.read_bytes())
    assert retrain.prepare_window(tmp_path, retrain.BASE, signal) is None
    control = pd.read_csv(tmp_path / "artifacts/prepared/test.csv")
    expected = shifted.set_index("ID").loc[control.ID, FEATURES]
    pd.testing.assert_frame_equal(control.set_index("ID")[FEATURES], expected)
    signal["sha256"] = retrain.window_hash(reserve)
    with pytest.raises(ValueError, match="Evidently window differs"):
        retrain.prepare_window(tmp_path, retrain.BASE, signal)


def test_retry_keeps_completed_steps(tmp_path, monkeypatch):
    (tmp_path / "prepared").touch()
    calls = []

    def command(cmd, **kwargs):
        stage = cmd[-1]
        calls.append(stage)
        if len(calls) == 2:
            raise subprocess.CalledProcessError(1, cmd)
        if stage == "src.check_candidate":
            (tmp_path / "evaluation.json").write_text(json.dumps({"api_ok": False}))

    monkeypatch.setattr(subprocess, "run", command)
    monkeypatch.setattr(retrain, "reasons", lambda report, config: ["api"])
    with pytest.raises(subprocess.CalledProcessError):
        retrain.execute(tmp_path, retrain.BASE)
    assert retrain.execute(tmp_path, retrain.BASE)["status"] == "rejected"
    assert calls.count("src.train_nn") == 1
    assert calls.count("src.export_onnx") == 2
    assert not (tmp_path / "bundle").exists()
