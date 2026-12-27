import json
from contextlib import closing

import numpy as np
import pytest

from src.export_onnx import FP32, INT8
from src.features import ROOT
from src.runtime import Runtime
from src.scoring_mlp import checksum
from src.validate_onnx import REPORT, compare


def test_reject_incorrect_conversion():
    with pytest.raises(ValueError):
        compare(np.array([0.5]), np.array([0.55]), 1e-5)


def test_manifest():
    manifest = json.loads((REPORT / "manifest.json").read_text())
    assert manifest["max_abs_error"] <= 1e-5
    assert INT8.stat().st_size < FP32.stat().st_size
    for name, digest in manifest["sha256"].items():
        assert checksum(ROOT / "artifacts" / name) == digest
    for path in (FP32, INT8):
        with closing(Runtime(path)) as session:
            for size in (1, 32):
                scores = session(np.zeros((size, manifest["width"]), dtype=np.float32))
                assert scores.shape == (size,)
                assert np.all((0 <= scores) & (scores <= 1))
