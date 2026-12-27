import json
import os
from contextlib import redirect_stdout
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

import pandas as pd
from fastapi.testclient import TestClient

from app.api import app
from app.model_handler import Scorer
from src.features import FEATURES, MODELS, PREPARED, load_params
from src.retrain import BASE, shifted_reserve

OUT = MODELS.parent / "monitoring"


def send_requests(client, reserve):
    # В API уходят только признаки. ID передаём отдельно, метки оставляем для проверки.
    event_ids = []
    latency = {}
    applications = reserve[FEATURES].astype(int).to_dict("records")
    started = perf_counter()
    for subject, values in zip(reserve["ID"], applications, strict=True):
        response = client.post("/predict", json=values, headers={"X-Subject-ID": str(subject)})
        response.raise_for_status()
        event_id = response.headers["X-Request-ID"]
        event_ids.append(event_id)
        latency[event_id] = float(response.headers["X-Duration-Ms"])
    return event_ids, latency, perf_counter() - started


def summarize(events, latency, elapsed):
    report = {"initial": {"status": "waiting", "coverage": 0}, "seconds": elapsed, "groups": {}}
    report["coverage"] = float(events.target.notna().mean())
    for arm, part in events.groupby("arm"):
        durations = pd.Series([latency[key] for key in part.index])
        report["groups"][arm] = {
            "n": len(part),
            "rps": len(part) / elapsed,
            "errors": int((part.status != 200).sum()),
            "p95_ms": float(durations.quantile(0.95)),
        }
    return report


def save_windows(run, reserve):
    # Для анализа дрейфа фиксируем одну модель во всех окнах.
    model = Scorer(MODELS)
    shifted = shifted_reserve(reserve)
    for name, frame in [("train", pd.read_csv(PREPARED / "train.csv")),
                        ("control", pd.read_csv(PREPARED / "test.csv")),
                        ("normal", reserve), ("shifted", shifted)]:
        frame["risk"] = model.pipeline.predict_proba(frame[FEATURES])[:, 1]
        frame["prediction"] = (frame.risk >= model.threshold).astype(int)
        frame.drop(columns="ID").to_csv(run / f"{name}.csv", index=False)


def replay():
    run = OUT / uuid4().hex
    run.mkdir(parents=True, mode=0o700)
    reserve = pd.read_csv(PREPARED / "reserve.csv")
    # В учебном повторе разделение воспроизводимо, а база событий каждый раз новая.
    experiment = "uci-reserve-v1"
    config = {
        "EVENT_DB": str(run / "events.sqlite"),
        "EXPERIMENT_ID": experiment,
        "EXPERIMENT_SALT": str(load_params()["seed"]),
        "MODEL_VERSION": "pd01",
    }
    status = OUT / "status.json"
    status.write_text(json.dumps({"coverage": 0, "status": "waiting"}))
    with patch.dict(os.environ, config), (run / "requests.jsonl").open("w") as log:
        with redirect_stdout(log), TestClient(app) as client:
            store = app.state.store
            event_ids, latency, elapsed = send_requests(client, reserve)

    events = pd.DataFrame(store.rows(experiment))
    assert len(events) == len(reserve) and events.target.isna().all()

    # Повторная доставка тех же меток не должна удваивать число наблюдений.
    pairs = list(zip(event_ids, reserve.target, strict=True))
    store.attach(pairs)
    store.attach(pairs)
    events = pd.DataFrame(store.rows(experiment)).set_index("id").loc[event_ids]
    assert events.target.tolist() == reserve.target.tolist()

    report = summarize(events, latency, elapsed)
    report["md5"] = BASE
    events.drop(columns="features").to_csv(run / "ab.csv")
    (run / "replay.json").write_text(json.dumps(report, indent=2))
    save_windows(run, reserve)
    (OUT / "latest").write_text(run.name)
    print("Группы A/B:", report["groups"])
    print("Доля сопоставленных меток:", report["coverage"])


if __name__ == "__main__":
    replay()
