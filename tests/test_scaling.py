from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_separate_state_and_cpu_capacity():
    infra = ROOT / "infra"
    module = (infra / "modules/kubernetes/main.tf").read_text(encoding="utf-8")
    assert 'dynamic "auto_scale"' in module and "max     = var.cpu_max_count" in module
    for env in ["staging", "production"]:
        config = (infra / "envs" / env / "main.tf").read_text(encoding="utf-8")
        assert f"credit/{env}/terraform.tfstate" in config
        values = {row.split()[0]: int(row.split()[-1]) for row in config.splitlines()
                  if row.strip().startswith(("cpu_count ", "cpu_max_count "))}
        assert values["cpu_max_count"] > values["cpu_count"]
