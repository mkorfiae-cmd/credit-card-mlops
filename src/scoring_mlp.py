import hashlib
import json

import numpy as np
import torch
from torch import nn

from src.features import ROOT

V3 = ROOT / "artifacts/v3"


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def build_network(width, hidden):
    layers = []
    for size in hidden:
        layers.extend([nn.Linear(width, size), nn.ReLU()])
        width = size
    return nn.Sequential(*layers, nn.Linear(width, 1))


def load_network():
    info = json.loads((V3 / "model.json").read_text())
    model = build_network(info["width"], info["params"]["hidden"])
    model.load_state_dict(torch.load(V3 / "weights.pt", map_location="cpu", weights_only=True))
    return model.eval()


def transform(processor, frame):
    values = np.ascontiguousarray(processor.transform(frame), dtype=np.float32)
    if not np.isfinite(values).all():
        raise ValueError("Non-finite model inputs")
    return values


@torch.inference_mode()
def probabilities(model, inputs):
    return model(torch.from_numpy(inputs)).sigmoid().flatten().numpy()
