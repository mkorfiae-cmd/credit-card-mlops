"""Запуск Locust против локального API или отдельного профиля Minikube."""
import argparse
import csv
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "artifacts/load"
HOST = "http://127.0.0.1:18081"
INGRESS_API = HOST + "/api"
PROFILE = "credit-lab"
NAMESPACE = "scoring-local"
KUBE = ["kubectl", "--context", PROFILE, "-n", NAMESPACE]
MANIFESTS = "k8s/overlays/local"
LOCUST = ROOT / ".venv-monitor/Scripts/python.exe"


def run(*command, **kwargs):
    return subprocess.run(command, cwd=ROOT, check=True, **kwargs)


def kubectl(*args):
    return run(*KUBE, *args, capture_output=True, text=True).stdout.strip()


def wait_until(check, timeout=180):
    end = time.monotonic() + timeout
    last_error = ""
    while time.monotonic() < end:
        try:
            if check():
                return
        except (OSError, subprocess.CalledProcessError) as error:
            last_error = (getattr(error, "stderr", None) or str(error)).strip()
        time.sleep(3)
    raise RuntimeError(f"Timeout: {check}. {last_error}")


def predict(host=HOST):
    body = (ROOT / "tests/sample.json").read_bytes()
    req = Request(host + "/predict", body, {"Content-Type": "application/json"})
    with urlopen(req, timeout=5) as response:
        return json.load(response)["model_version"]


def load(label, seconds, users=20, host=HOST, spawn_rate=2):
    prefix = OUT / label
    return subprocess.Popen([
        str(LOCUST if LOCUST.exists() else sys.executable), "-m", "locust",
        "-f", "tests/load/locustfile.py", "--headless", "-H", host,
        "-u", str(users), "-r", str(spawn_rate), "-t", f"{seconds}s", "--only-summary",
        "--csv", str(prefix), "--csv-full-history", "--exit-code-on-error", "1",
        "--stop-timeout", "10",
    ], cwd=ROOT)


def finish(process, label):
    code = process.wait()
    if code:
        failures = OUT / f"{label}_failures.csv"
        if failures.exists():
            with failures.open(encoding="utf-8-sig") as file:
                for row in csv.DictReader(file):
                    print(row["Method"], row["Name"], row["Error"], "count:", row["Occurrences"])
        raise RuntimeError(f"Failed load test: {label} (exit {code}). See {failures}")
    with (OUT / f"{label}_stats.csv").open(encoding="utf-8-sig") as file:
        rows = list(csv.DictReader(file))
    total = rows[-1]
    seen = {row["Name"] for row in rows if int(row["Request Count"]) > 0}
    if not {"/model/info", "/predict"} <= seen or int(total["Failure Count"]):
        raise RuntimeError(total)
    for row in rows:
        print(label, row["Name"], {k: row[k] for k in ("Request Count", "Failure Count", "Requests/s", "95%", "99%")})


def backend_metrics(count=None):
    # После rollout старые pod ещё видны в top. Сверяем имена с готовыми pod.
    selector = ("-l", "app=backend", "--request-timeout=5s")
    pods = json.loads(kubectl("get", "pods", *selector, "-o", "json"))["items"]
    ready = {
        pod["metadata"]["name"] for pod in pods
        if not pod["metadata"].get("deletionTimestamp")
        and any(c["type"] == "Ready" and c["status"] == "True"
                for c in pod["status"].get("conditions", []))
    }
    if not ready or (count is not None and len(ready) != count):
        return []
    rows = kubectl("top", "pods", *selector, "--no-headers").splitlines()
    samples = [row.split() for row in rows if row.strip()]
    samples = [row for row in samples if len(row) == 3 and row[0] in ready and "<unknown>" not in row]
    if count is not None and {row[0] for row in samples} != ready:
        return []
    return samples


def sample_resources(process, label, count=None):
    peak = 0
    # При обновлении Metrics Server допускаем краткий перерыв, но не пустой отчёт.
    attempts = 0
    max_attempts = 6
    measured = False
    try:
        with (OUT / f"{label}_resources.csv").open("w", newline="") as file:
            writer = csv.writer(file)
            writer.writerow(["time", "pod", "cpu", "memory"] + (["ready"] if label == "hpa" else []))
            while process.poll() is None:
                reason = "No metrics for ready backend pods"
                try:
                    rows = backend_metrics(count)
                except subprocess.CalledProcessError as error:
                    reason = (error.stderr or str(error)).strip()
                    rows = []
                if not rows:
                    attempts += 1
                    print(f"{label}: metrics {attempts}/{max_attempts}: {reason}", flush=True)
                    if attempts >= max_attempts:
                        raise RuntimeError(f"{label}: {reason}")
                    time.sleep(5)
                    continue
                attempts = 0
                extra = []
                if label == "hpa":
                    # Метрики top могут ещё содержать удалённые pod после отката.
                    ready = int(kubectl("get", "deployment/backend", "-o",
                                        "jsonpath={.status.readyReplicas}") or 0)
                    peak = max(peak, ready)
                    extra = [ready]
                timestamp = time.time()
                for row in rows:
                    writer.writerow([timestamp, *row, *extra])
                measured = True
                file.flush()
                time.sleep(5)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=15)
    finish(process, label)
    if not measured:
        raise RuntimeError(f"{label}: no backend metrics recorded")
    return peak


def rollout():
    kubectl("rollout", "status", "deployment/backend", "--timeout=180s")


def deploy():
    run("minikube", "start", "-p", PROFILE, "--driver=docker", "--keep-context")
    for addon in ("ingress", "metrics-server"):
        run("minikube", "-p", PROFILE, "addons", "enable", addon)
    for service in ("backend", "frontend"):
        image = f"scoring-{service}:local"
        run("docker", "build", "--target", service, "-f", "docker/Dockerfile", "-t", image, ".")
        run("minikube", "-p", PROFILE, "image", "load", image, "--overwrite=true")
    run("kubectl", "--context", PROFILE, "apply", "-f", MANIFESTS + "/namespace.yaml")
    if not kubectl("get", "secret/scoring-private", "--ignore-not-found", "-o", "name"):
        payload = {"apiVersion": "v1", "kind": "Secret",
                   "metadata": {"name": "scoring-private"},
                   "stringData": {"salt": secrets.token_hex(32)}}
        run(*KUBE, "create", "-f", "-", input=json.dumps(payload), text=True)
    kubectl("apply", "-k", MANIFESTS)
    kubectl("rollout", "restart", "deployment/backend", "deployment/frontend")
    rollout()
    kubectl("rollout", "status", "deployment/frontend", "--timeout=180s")


def ingress_load(label, seconds, users=20, spawn_rate=2):
    # Через Ingress оба маршрута Locust доступны под общим префиксом /api.
    return load(label, seconds, users, host=INGRESS_API, spawn_rate=spawn_rate)


def hpa_idle():
    hpa = json.loads(kubectl("get", "hpa/backend", "-o", "json"))
    status = hpa.get("status", {})
    target = next(m["resource"]["target"]["averageUtilization"] for m in hpa["spec"]["metrics"]
                  if m.get("resource", {}).get("name") == "cpu")
    deployment = json.loads(kubectl("get", "deployment/backend", "-o", "json"))
    pods = deployment["status"]
    return (status.get("currentReplicas") == status.get("desiredReplicas") == 1
            and deployment["spec"]["replicas"] == pods.get("replicas") == pods.get("readyReplicas") == 1
            and any(m.get("resource", {}).get("name") == "cpu"
                    and m["resource"].get("current", {}).get("averageUtilization", target) < target
                    for m in status.get("currentMetrics", [])))


def check_hpa():
    # Начинаем с одной готовой реплики, когда спадёт нагрузка от rolling update.
    print("Waiting for one idle backend replica", flush=True)
    wait_until(hpa_idle, timeout=360)
    # 120 секунд на рост до 60 пользователей, затем минута пиковой нагрузки.
    users = 60
    traffic = ingress_load("hpa", 180, users, spawn_rate=0.5)
    peak = sample_resources(traffic, "hpa")
    with (OUT / "hpa_stats_history.csv").open(encoding="utf-8-sig") as file:
        if not any(int(row["User Count"]) >= users for row in csv.DictReader(file)):
            raise RuntimeError(f"Locust did not reach {users} users")
    if peak < 2:
        raise RuntimeError("No HPA scale-out")
    print(f"HPA peak: {peak}. Waiting for scale-down", flush=True)
    wait_until(hpa_idle, timeout=360)
    print(f"HPA ready replicas: 1 -> {peak} -> 1")


def check_cluster(reuse=False, hpa_only=False):
    if hpa_only:
        kubectl("get", "hpa/backend", "deployment/backend", "deployment/frontend")
    elif reuse:
        kubectl("get", "deployment/backend", "deployment/frontend")
        kubectl("apply", "-k", MANIFESTS)
        rollout()
        kubectl("rollout", "status", "deployment/frontend", "--timeout=180s")
    else:
        deploy()
    forward = subprocess.Popen(["kubectl", "--context", PROFILE, "-n", "ingress-nginx",
                                "port-forward", "service/ingress-nginx-controller", "18081:80"],
                               stdout=subprocess.DEVNULL)
    try:
        wait_until(lambda: predict() == "pd01")
        if forward.poll() is not None:
            raise RuntimeError("Ingress port-forward failed")
        with urlopen(HOST, timeout=10) as page:
            if b"application" not in page.read():
                raise RuntimeError("Missing frontend")
        with urlopen(INGRESS_API + "/model/info", timeout=10) as reply:
            if json.load(reply)["model_version"] != "pd01":
                raise RuntimeError("Unexpected model behind /api/model/info")
        if predict(INGRESS_API) != "pd01":
            raise RuntimeError("Unexpected model behind /api/predict")
        if hpa_only:
            check_hpa()
            return
        kubectl("delete", "hpa/backend", "--ignore-not-found")
        for count in (1, 2):
            kubectl("scale", "deployment/backend", f"--replicas={count}")
            rollout()
            label = f"pods_{count}"
            print(f"{label}: waiting for metrics from {count} ready backend pod(s)", flush=True)
            wait_until(lambda: backend_metrics(count))
            sample_resources(ingress_load(label, 60), label, count)

        traffic = ingress_load("rolling", 120)
        rollback = False
        try:
            time.sleep(12)
            kubectl("set", "env", "deployment/backend", "MODEL_VERSION=v3")
            rollback = True
            rollout()
            wait_until(lambda: predict() == "v3")
            kubectl("rollout", "undo", "deployment/backend")
            rollback = False
            rollout()
            wait_until(lambda: predict() == "pd01")
            kubectl("set", "env", "deployment/backend", "MODEL_VERSION=invalid")
            rollback = True
            time.sleep(15)
            pods = json.loads(kubectl("get", "pods", "-l", "app=backend", "-o", "json"))
            invalid = [p for p in pods["items"] if any(e.get("value") == "invalid"
                       for e in p["spec"]["containers"][0]["env"])]
            if not invalid or any(c["type"] == "Ready" and c["status"] == "True"
                                  for p in invalid for c in p["status"].get("conditions", [])):
                raise RuntimeError("Invalid pod was not isolated")
            if traffic.poll() is not None or any(predict() != "pd01" for _ in range(10)):
                raise RuntimeError("Rollout did not finish under healthy traffic")
        finally:
            # Восстанавливаем ссылку на ConfigMap вместе с исходным шаблоном pod.
            if rollback:
                kubectl("rollout", "undo", "deployment/backend")
                rollout()
        finish(traffic, "rolling")
        kubectl("scale", "deployment/backend", "--replicas=1")
        rollout()
        kubectl("apply", "-f", "k8s/base/hpa.yaml")
        check_hpa()
    finally:
        forward.terminate()
        forward.wait(timeout=15)
        if not hpa_only:
            kubectl("apply", "-k", MANIFESTS)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--cluster", action="store_true")
    parser.add_argument("--hpa-only", action="store_true", help="Test the existing credit-lab HPA only")
    parser.add_argument("--reuse", action="store_true", help="Use the running credit-lab deployment")
    parser.add_argument("--version", choices=["pd01", "v3", "v3-int8"],
                        help="Model for the local HTTP load test")
    args = parser.parse_args()
    if args.hpa_only and (args.cluster or args.reuse or args.version):
        parser.error("--hpa-only runs independently on the existing cluster")
    if args.reuse and not args.cluster:
        parser.error("--reuse requires --cluster")
    if args.cluster and args.version:
        parser.error("--cluster checks its own sequence of versions")
    OUT.mkdir(parents=True, exist_ok=True)
    if args.hpa_only:
        check_cluster(hpa_only=True)
    elif args.cluster:
        check_cluster(reuse=args.reuse)
        print("Minikube checks passed")
    else:
        version = args.version or "pd01"
        label = "local_api_" + version if args.version else "local_api"
        # Сравниваем сами модели при одинаковой нагрузке без кеша и A/B.
        env = dict(os.environ, MODEL_VERSION=version, REDIS_HOST="", EXPERIMENT_ID="",
                   MODEL_DEVICE="cpu")
        process = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.api:app",
                                    "--host", "127.0.0.1", "--port", "18081", "--no-access-log"], cwd=ROOT, env=env)
        try:
            wait_until(lambda: process.poll() is None and predict() == version, 60)
            finish(load(label, 30), label)
        finally:
            process.terminate()
            process.wait(timeout=15)


if __name__ == "__main__":
    main()
