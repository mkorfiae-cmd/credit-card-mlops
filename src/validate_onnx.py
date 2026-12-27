import json
from contextlib import closing

import joblib
import numpy as np
import torch

from src.export_onnx import FP32, INT8
from src.features import ROOT, load_params
from src.runtime import Runtime
from src.scoring_mlp import V3, checksum, load_network, probabilities, transform
from src.train_model import evaluate, load_part

REPORT = ROOT / "artifacts/validation_onnx"


def compare(reference, candidate, tolerance):
    if reference.shape != candidate.shape or not np.isfinite(candidate).all():
        raise ValueError("Invalid ONNX output")
    difference = float(np.max(np.abs(reference - candidate)))
    if difference > tolerance:
        raise ValueError(f"FP32 max error {difference} > {tolerance}")
    return difference


def validate():
    torch.set_num_threads(1)
    config = load_params()["onnx"]
    info = json.loads((V3 / "model.json").read_text())
    threshold = info["threshold"]
    data, labels = load_part("test")
    inputs = transform(joblib.load(V3 / "preprocessor.joblib"), data)
    model = load_network()
    reference = probabilities(model, inputs)
    nearest = np.argsort(abs(reference - threshold))[:32]

    with closing(Runtime(FP32)) as full, closing(Runtime(INT8)) as quant:
        errors = []
        for batch in (inputs[:1], inputs[nearest], inputs):
            errors.append(compare(probabilities(model, batch), full(batch), config["max_abs_error"]))
        fp32 = full(inputs)
        # Для динамической квантизации проверяем также режим API по одной заявке.
        predictions = {
            "fp32": fp32,
            "int8_single": np.concatenate([quant(row[None, :]) for row in inputs]),
            "int8_batch32": np.concatenate([quant(inputs[i:i + 32]) for i in range(0, len(inputs), 32)]),
        }
        version = full.version

    baseline = evaluate(labels, reference, threshold)
    results = {}
    for name, scores in predictions.items():
        metrics = evaluate(labels, scores, threshold)
        delta = {key: value - baseline[key] for key, value in metrics.items()}
        accepted = (delta["roc_auc"] >= -config["max_auc_loss"]
                    and delta["recall"] >= -config["max_recall_loss"]
                    and delta["f1"] >= -config["max_f1_loss"])
        results[name] = {
            "metrics": metrics, "delta": delta, "accepted": accepted,
            "changed_classes": int(np.count_nonzero((scores >= threshold) != (reference >= threshold))),
        }

    manifest = {
        "model_version": "v3", "threshold": threshold, "features": info["features"],
        "width": info["width"], "output": "probability", "runtime": version,
        "max_abs_error": max(errors), "baseline": baseline, "results": results,
        "int8_accepted": all(results[k]["accepted"] for k in ("int8_single", "int8_batch32")),
        "sha256": {file.relative_to(ROOT / "artifacts").as_posix(): checksum(file)
                   for file in (V3 / "preprocessor.joblib", V3 / "model.json", FP32, INT8)},
    }
    REPORT.mkdir(exist_ok=True)
    (REPORT / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print("Maximum FP32 error:", max(errors))
    print("Quality checks:", results)


if __name__ == "__main__":
    validate()
