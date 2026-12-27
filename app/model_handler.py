import hashlib
import json
import os
from pathlib import Path

import joblib
import pandas as pd

from src.features import FEATURES, clean_features


class Scorer:
    backend = "sklearn"

    def __init__(self, directory: Path):
        info = json.loads((directory / "pd01.json").read_text(encoding="utf-8"))
        if info["model_version"] != "pd01" or info["winner"] not in {"forest", "logistic"}:
            raise ValueError("Неизвестная версия модели")
        self.version = info["model_version"]
        self.threshold = float(info["threshold"])
        path = directory / (info["winner"] + ".joblib")
        # У pd01 препроцессор и классификатор сохранены одним Pipeline.
        with path.open("rb") as stream:
            self.model_hash = hashlib.file_digest(stream, "sha256").hexdigest()
        self.processor_hash = self.model_hash
        self.pipeline = joblib.load(path)
        if info["features"] != FEATURES or list(self.pipeline.feature_names_in_) != FEATURES:
            raise ValueError("Схема признаков не совпадает с моделью")
        if not 0 <= self.threshold <= 1 or list(self.pipeline.classes_) != [0, 1]:
            raise ValueError("Проверьте порог и классы модели")

    def predict(self, values: dict):
        inputs = clean_features(pd.DataFrame([values]))
        probability = float(self.pipeline.predict_proba(inputs)[0, 1])
        return {
            "prediction": int(probability >= self.threshold),
            "probability": probability,
            "model_version": self.version,
        }


class OnnxScorer:
    backend = "onnxruntime"

    def __init__(self, root: Path, version: str):
        from src.runtime import Runtime

        variants = {"v3": "onnx_fp32/model.onnx", "v3-int8": "onnx_int8/model.onnx"}
        graph = variants[version]
        info = json.loads((root / "validation_onnx/manifest.json").read_text())
        if version == "v3-int8" and not info["int8_accepted"]:
            raise ValueError("INT8 quality check failed")
        if not info["results"]["fp32"]["accepted"]:
            raise ValueError("FP32 quality check failed")
        for name in (graph, "v3/preprocessor.joblib", "v3/model.json"):
            with (root / name).open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != info["sha256"][name]:
                    raise ValueError(f"Incorrect checksum: {name}")
        model = json.loads((root / "v3/model.json").read_text())
        self.threshold = float(info["threshold"])
        self.version = version
        self.model_hash = info["sha256"][graph]
        self.processor_hash = info["sha256"]["v3/preprocessor.joblib"]
        if (info["features"] != FEATURES or info["model_version"] != "v3"
                or model["threshold"] != self.threshold or not 0 <= self.threshold <= 1):
            raise ValueError("Invalid v3 manifest")
        self.processor = joblib.load(root / "v3/preprocessor.joblib")
        self.device = os.getenv("MODEL_DEVICE", "cpu")
        if self.device not in ("cpu", "cuda"):
            raise ValueError("Invalid MODEL_DEVICE")
        if self.device == "cuda":
            import onnxruntime as ort
            ort.preload_dlls(directory="")
        self.engine = Runtime(root / graph, device=self.device)
        self.predict(dict.fromkeys(FEATURES, 1))

    def predict(self, values: dict):
        matrix = self.processor.transform(clean_features(pd.DataFrame([values])))
        probability = float(self.engine(matrix)[0])
        if not 0 <= probability <= 1:
            raise ValueError("Invalid probability")
        return {
            "prediction": int(probability >= self.threshold),
            "probability": probability,
            "model_version": self.version,
        }
