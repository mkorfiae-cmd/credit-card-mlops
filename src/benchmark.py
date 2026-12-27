import argparse
import json
import platform
from contextlib import closing
from time import perf_counter_ns

import joblib
import numpy as np
import torch

from src.export_onnx import FP32, INT8
from src.features import ROOT, clean_features, load_params
from src.runtime import Runtime
from src.scoring_mlp import V3, load_network, probabilities, transform
from src.train_model import load_part


def measure(call, size, config):
    for _ in range(config["warmup"]):
        call()
    elapsed = []
    for _ in range(config["repeats"]):
        start = perf_counter_ns()
        call()
        elapsed.append((perf_counter_ns() - start) / 1e6)
    return {
        "p50_ms": float(np.percentile(elapsed, 50)),
        "p95_ms": float(np.percentile(elapsed, 95)),
        "p99_ms": float(np.percentile(elapsed, 99)),
        "rows_per_second": float(size * 1000 / np.mean(elapsed)),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--device", choices=["cpu"], default="cpu")
    parser.add_argument("--batch-sizes", type=int, nargs="+", default=[1, 32])
    args = parser.parse_args()
    torch.set_num_threads(1)
    config = load_params()["onnx"]
    model = load_network()
    processor = joblib.load(V3 / "preprocessor.joblib")
    test, _ = load_part("test")
    results = []
    with closing(Runtime(FP32)) as full, closing(Runtime(INT8)) as quant:
        engines = [
            ("torch", V3 / "weights.pt", lambda x: probabilities(model, x)),
            ("fp32", FP32, full),
            ("int8", INT8, quant),
        ]
        for size in args.batch_sizes:
            if not 1 <= size <= len(test):
                raise ValueError("Invalid batch size")
            batch = test.iloc[:size]
            inputs = transform(processor, batch)
            for name, path, infer in engines:
                # Отдельно измеряем время самой модели и время с подготовкой признаков.
                def predict_batch():
                    features = clean_features(batch)
                    return infer(transform(processor, features))

                results.append({
                    "engine": name, "bytes": path.stat().st_size, "batch": size,
                    "inference": measure(lambda: infer(inputs), size, config),
                    "with_preprocessing": measure(predict_batch, size, config),
                })
    report = {
        "device": args.device, "cpu": platform.processor(), "threads": 1,
        "torch": torch.__version__, "onnxruntime": full.version,
        "warmup": config["warmup"], "repeats": config["repeats"], "results": results,
    }
    output = ROOT / "artifacts/benchmark_cpu.json"
    output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    for row in results:
        print(row["engine"], row["batch"], "p95 ms:", row["inference"]["p95_ms"])


if __name__ == "__main__":
    main()
