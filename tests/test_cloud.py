import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
import yaml

from src.device_test import verify_provider

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from check_cloud import manifests, select


def test_infra_boundaries():
    infra = ROOT / "infra"
    for env in ["staging", "production"]:
        config = (infra / f"envs/{env}/main.tf").read_text(encoding="utf-8")
        assert f"credit/{env}/terraform.tfstate" in config
        assert "use_lockfile" in config and "default = null" in config
        for module in ("vpc", "monitoring", "kubernetes"):
            assert f"../../modules/{module}" in config
    for folder in ("bootstrap", "modules/storage"):
        config = (infra / folder / "main.tf").read_text(encoding="utf-8")
        assert "prevent_destroy = true" in config and "versioning" in config
        assert "system:allUsers" not in config
    for path in infra.rglob("*.tf"):
        body = path.read_text(encoding="utf-8")
        assert body.count("{") == body.count("}")
        assert "secret_key" not in body and "access_key" not in body


@pytest.mark.skipif(not shutil.which("kubectl"), reason="kubectl required")
@pytest.mark.parametrize("device", ["cpu", "gpu"])
def test_hardware_manifest(device):
    data = manifests("bench", {"frontend": "web", "backend": "api"}, "v3", device, 2)
    objects = {(obj["kind"], obj["metadata"]["name"]): obj for obj in yaml.safe_load_all(data)}
    assert ("Ingress", "scoring") not in objects
    policy = objects["NetworkPolicy", "backend-access"]["spec"]
    assert policy["ingress"][0]["from"][0]["podSelector"]["matchLabels"]["app"] == "frontend"
    deploy = objects["Deployment", "backend"]["spec"]
    assert deploy["replicas"] == 2
    pod = deploy["template"]["spec"]
    assert pod["nodeSelector"]["hardware"] == device
    limits = pod["containers"][0]["resources"]["limits"]
    assert limits.get("nvidia.com/gpu", 0) == int(device == "gpu")


@pytest.mark.parametrize("version", ["v3", "v3-int8"])
def test_cpu_profile(version):
    env = dict(os.environ, MODEL_DEVICE="cpu", MODEL_VERSION=version)
    sample = (ROOT / "tests/sample.json").read_text()
    output = subprocess.check_output([sys.executable, "-m", "src.device_test", sample], env=env, cwd=ROOT)
    result = json.loads(output)
    assert result["provider"] == "CPUExecutionProvider"
    assert [row["batch"] for row in result["batches"]] == [1, 32]


def test_reject_gpu_fallback_and_compare_prices():
    with pytest.raises(RuntimeError):
        verify_provider([{"cat": "Node", "args": {"provider": "CPUExecutionProvider"}}], "cuda")
    row = dict(errors=0, rps=30, p95=120, cost_per_1000=3)
    assert select([dict(row, errors=1, cost_per_1000=1), row], 20, 150) == row
    assert select([row], 40, 150) is None
    cpu = dict(row, version="v3", profile={"model_hash": "cpu-1", "processor_hash": "pre"})
    gpu = dict(row, version="v3", profile={"model_hash": "gpu-2", "processor_hash": "pre"})
    with pytest.raises(ValueError, match="Incompatible"):
        select([cpu, gpu], 20, 150)
