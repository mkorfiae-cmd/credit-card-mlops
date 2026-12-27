import json
import os
from time import perf_counter
from unittest.mock import patch

import numpy as np
import yaml
from fastapi.testclient import TestClient

from app.api import app
from app.model_handler import Scorer
from src.features import MODELS, ROOT
from src.train_model import evaluate, load_part


def main():
    limits = yaml.safe_load((ROOT / "retrain.yaml").read_text())
    data, labels = load_part("test")
    primary = Scorer(MODELS)
    baseline = evaluate(labels, primary.pipeline.predict_proba(data)[:, 1], primary.threshold)
    artifacts = ROOT / "artifacts"
    manifest = json.loads((artifacts / "validation_onnx/manifest.json").read_text())
    onnx = manifest["results"]["fp32"]
    latencies = []
    ok = True
    env = {"MODEL_VERSION": "v3", "MODEL_DEVICE": "cpu", "EXPERIMENT_ID": ""}
    with patch.dict(os.environ, env), TestClient(app) as client:
        for row in data.head(limits["api_samples"]).astype(int).to_dict("records"):
            start = perf_counter()
            response = client.post("/predict", json=row)
            latencies.append(1000 * (perf_counter() - start))
            result = response.json()
            ok &= (response.status_code == 200 and result.get("model_version") == "v3"
                   and 0 <= result["probability"] <= 1
                   and result["prediction"] == int(result["probability"] >= manifest["threshold"]))

    report = {"current": baseline, "candidate": onnx["metrics"], "n": len(data),
              "api_ok": ok, "p95_ms": float(np.percentile(latencies, 95)),
              "bytes": sum((artifacts / path).stat().st_size for path in manifest["sha256"]),
              "onnx_ok": onnx["accepted"]}
    (ROOT / "evaluation.json").write_text(json.dumps(report, indent=2, allow_nan=False))
    print("Candidate evaluation:", report)


if __name__ == "__main__":
    main()
