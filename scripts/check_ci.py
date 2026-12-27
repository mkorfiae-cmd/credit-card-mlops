"""Проверки GitHub Actions без облачных ключей, CSV и весов моделей."""
import os
from pathlib import Path
import secrets
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "out/ci/pytest.xml"

# Указываем только сценарии, которым не нужны модели из DVC.
TESTS = [
    "tests/test_k8s.py",
    "tests/test_local_cycle.py",
    "tests/test_scaling.py",
    "tests/test_cloud.py::test_infra_boundaries",
    "tests/test_cloud.py::test_hardware_manifest",
    "tests/test_cloud.py::test_reject_gpu_fallback_and_compare_prices",
    "tests/test_delivery.py::test_actions_gates",
    "tests/test_delivery.py::test_wrong_revision",
    "tests/test_delivery.py::test_signed_event",
    "tests/test_monitoring.py::test_grafana_local_login",
    "tests/test_monitoring.py::test_restore_hpa_when_notification_times_out",
    "tests/test_monitoring.py::test_error_probe_isolation",
    "tests/test_monitoring.py::test_notification_matches_only_one_incident",
    "tests/test_monitoring.py::test_model_load_incident",
    "tests/test_monitoring.py::test_monitoring_configuration",
    "tests/test_monitoring.py::test_alerts_link_to_runbook",
]


def run(*args, **kwargs):
    print(">", *args, flush=True)
    subprocess.run(args, cwd=ROOT, check=True, **kwargs)


def check_compose():
    # Compose подставляет переменные при проверке конфигурации. Контейнеры не запускаются.
    env = dict(os.environ, COMPOSE_DISABLE_ENV_FILE="1",
               REDIS_PASSWORD=secrets.token_hex(32), CACHE_KEY_SECRET=secrets.token_hex(32))
    base = ["docker", "compose", "-f", "docker-compose.yml"]
    run(*base, "--profile", "training", "config", "--quiet", env=env)
    for overlay in ("gpu", "redis"):
        run(*base, "-f", f"docker-compose.{overlay}.yml", "config", "--quiet", env=env)
    run("docker", "compose", "-f", "docker-compose.airflow.yml", "config", "--quiet", env=env)


def main():
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    check_compose()

    # Собираем манифесты локально. Terraform запускается без удалённого состояния.
    for folder in ("k8s/overlays/local", "k8s/overlays/staging", "k8s/overlays/production", "monitoring"):
        run("kubectl", "kustomize", folder, stdout=subprocess.DEVNULL)
    run(sys.executable, "scripts/check_terraform.py")
    run(sys.executable, "-m", "pytest", "-q", "-rs", f"--junitxml={REPORT}", *TESTS)
    print("Проверки CI завершены. Отчёт:", REPORT)


if __name__ == "__main__":
    main()
