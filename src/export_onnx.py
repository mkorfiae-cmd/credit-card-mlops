import json

import onnx
import torch
from torch import nn

from src.features import ROOT
from src.scoring_mlp import V3, checksum, load_network

FP32 = ROOT / "artifacts/onnx_fp32/model.onnx"
INT8 = ROOT / "artifacts/onnx_int8/model.onnx"


def export(model, path):
    info = json.loads((V3 / "model.json").read_text())
    for name, digest in info["files"].items():
        if checksum(V3 / name) != digest:
            raise ValueError(f"Incorrect checksum: {name}")
    # Размер пакета можно менять, число входных признаков фиксировано.
    dummy_input = torch.zeros(1, info["width"])
    path.parent.mkdir(parents=True, exist_ok=True)
    torch.onnx.export(
        model.eval(),
        dummy_input,
        str(path),
        input_names=["features"],
        output_names=["probability"],
        dynamic_axes={"features": {0: "batch"}, "probability": {0: "batch"}},
        opset_version=18,
        dynamo=False,
        external_data=False,
    )
    onnx.checker.check_model(str(path), full_check=True)
    print("FP32 bytes:", path.stat().st_size)


if __name__ == "__main__":
    export(nn.Sequential(load_network(), nn.Sigmoid()), FP32)
