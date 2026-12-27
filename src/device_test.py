"""Проверка ONNX внутри того же образа, который обслуживает прогнозы."""
import argparse
import json
import os
import subprocess
import tempfile
from pathlib import Path
from time import perf_counter

import numpy as np
import onnxruntime as ort
import pandas as pd

from app.model_handler import OnnxScorer
from src.features import MODELS, clean_features


def verify_provider(events, device):
    providers = {event.get("args", {}).get("provider") for event in events
                 if event.get("cat") == "Node"}
    providers.discard(None)
    expected = "CUDAExecutionProvider" if device == "cuda" else "CPUExecutionProvider"
    if providers != {expected}:
        raise RuntimeError(f"Unexpected execution providers: {providers}")
    return expected


def peak_memory():
    if os.name == "nt":
        import psutil
        return psutil.Process().memory_info().peak_wset // 1024
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("sample")
    args = parser.parse_args()
    version = os.environ["MODEL_VERSION"]
    device = os.environ["MODEL_DEVICE"]
    scorer = OnnxScorer(MODELS.parent, version)
    inputs = scorer.processor.transform(clean_features(pd.DataFrame([json.loads(args.sample)])))
    scorer.engine.close()
    variant = "onnx_int8" if version == "v3-int8" else "onnx_fp32"
    graph = MODELS.parent / variant / "model.onnx"
    provider = "CUDAExecutionProvider" if device == "cuda" else "CPUExecutionProvider"
    with tempfile.TemporaryDirectory() as folder:
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.enable_profiling = True
        options.profile_file_prefix = str(Path(folder) / "profile")
        session = ort.InferenceSession(str(graph), options, providers=[provider])
        session.disable_fallback()
        # Отделяем проверку провайдера от замеров времени.
        session.run(None, {"features": np.asarray(inputs, dtype=np.float32)})
        profile = json.loads(Path(session.end_profiling()).read_text())
        provider = verify_provider(profile, device)
        results = []
        for batch in (1, 32):
            feed = {"features": np.repeat(inputs, batch, axis=0).astype(np.float32)}
            for _ in range(10):
                session.run(None, feed)
            latency = []
            for _ in range(100):
                start = perf_counter()
                session.run(None, feed)
                latency.append((perf_counter() - start) * 1000)
            results.append({"batch": batch, "warmup": 10, "repeats": 100,
                            "p50_p95_p99_ms": np.percentile(latency, [50, 95, 99]).tolist()})
        report = {"provider": provider, "version": version, "batches": results,
                  "model_hash": scorer.model_hash, "processor_hash": scorer.processor_hash,
                  "peak_rss_kib": peak_memory()}
        if device == "cuda":
            report["gpu"] = subprocess.check_output([
                "nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total",
                "--format=csv,noheader,nounits"], text=True).strip()
            if not report["gpu"] or "N/A" in report["gpu"]:
                raise RuntimeError("Missing GPU telemetry")
        print(json.dumps(report))


if __name__ == "__main__":
    main()
