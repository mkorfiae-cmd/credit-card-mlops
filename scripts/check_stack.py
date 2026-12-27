"""Интеграционные проверки только для режима Full."""
import base64
import json
import os
import re
import subprocess
import sys
import time
import zipfile
from contextlib import contextmanager
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from local_cycle import save
from verify_results import read, require

KUBE = ("kubectl", "--context", "credit-lab")


def wait(check, timeout, description, interval=5):
    deadline = time.monotonic() + timeout
    error = ""
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except (URLError, TimeoutError, ConnectionError) as exc:
            error = str(exc)
        time.sleep(interval)
    raise RuntimeError(f"Не дождались {description}. {error}")


def request(url, data=None, grafana=False):
    headers = {"Content-Type": "application/json"}
    if grafana:
        headers["Authorization"] = "Basic " + base64.b64encode(b"admin:admin").decode()
    with urlopen(Request(url, data, headers), timeout=12) as response:
        return response.read(), response.headers


def get(url):
    return json.loads(request(url)[0])


def invalid_input(url):
    try:
        request(url, b"{}")
    except HTTPError as error:
        if error.code == 422:
            return
        raise
    raise ValueError("Пустая заявка должна вернуть 422")


def containers(cycle):
    cycle.stage("Compose, API и Redis")
    web = ("docker", "compose", "-p", "cc-web-" + cycle.project)
    env = dict(os.environ, MODEL_VERSION="v3")
    try:
        cycle.cmd(*web, "up", "-d", "--build", "--wait", "--wait-timeout", "180",
                  "backend", "frontend", env=env)
        body = (cycle.root / "tests/sample.json").read_bytes()
        api = "http://127.0.0.1:8000"
        require(get(api + "/health/live")["status"] == "alive"
                and get(api + "/health/ready")["status"] == "ready", "Backend не готов")
        info = get(api + "/model/info")
        raw, headers = request(api + "/predict", body)
        pred = json.loads(raw)
        proxy = json.loads(request("http://127.0.0.1:8080/api/predict", body)[0])
        require(pred == proxy and info["model_version"] == pred["model_version"] == "v3"
                and headers.get("X-Request-ID") and 0 <= pred["probability"] <= 1
                and pred["prediction"] == int(pred["probability"] >= info["threshold"]), "Ответ API")
        invalid_input(api + "/predict")
        metrics = request(api + "/metrics")[0]
        require(re.search(rb"(?m)^scoring_ready 1(\.0)?\s*$", metrics), "Нет scoring_ready")
        save(cycle.results / "prediction.json", pred)
        (cycle.results / "api-metrics.txt").write_bytes(metrics)
    finally:
        cycle.cmd(*web, "down", env=env)
    cycle.cmd(cycle.py, "scripts/check_compose.py")
    cycle.cmd(cycle.py, "scripts/check_redis.py")

    # Отдельный Redis для повторного pytest, как в CI.
    name = "cc-redis-" + cycle.project
    cycle.cmd("docker", "run", "-d", "--name", name, "-p", "127.0.0.1::6379", "redis:7.4-alpine")
    try:
        addr = subprocess.check_output(["docker", "port", name, "6379/tcp"], text=True).strip()
        require(re.fullmatch(r"127\.0\.0\.1:\d+", addr), "Неизвестный порт Redis")
        wait(lambda: subprocess.run(["docker", "exec", name, "redis-cli", "ping"],
                                    capture_output=True, text=True).stdout.strip() == "PONG", 60, "Redis", 2)
        cycle.cmd(cycle.py, "-m", "pytest", "-q", "-rs", f"--junitxml={cycle.results / 'pytest-redis.xml'}",
                  env=dict(os.environ, TEST_REDIS_PORT=addr.split(":")[1]))
    finally:
        cycle.cmd("docker", "rm", "-f", "-v", name)


@contextmanager
def tunnel(cycle, namespace, service, port):
    log = cycle.results / (service + ".log")
    with log.open("wb") as stream:
        process = subprocess.Popen([*KUBE, "-n", namespace, "port-forward", "--address", "127.0.0.1",
                                    "service/" + service, f"{port}:80"], cwd=cycle.root,
                                   stdout=stream, stderr=subprocess.STDOUT)
        try:
            wait(lambda: process.poll() is None and b"Forwarding from" in log.read_bytes(),
                 40, service, 1)
            yield f"http://127.0.0.1:{port}"
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=10)


def dashboard(cycle):
    # Создаём трафик через frontend, затем ищем конкретный запрос в Loki.
    with tunnel(cycle, "scoring-local", "frontend", 18082) as frontend:
        url = frontend + "/api/predict"
        data = (cycle.root / "tests/sample.json").read_bytes()
        for _ in range(120):
            raw, headers = request(url, data)
            require(json.loads(raw)["model_version"] == "pd01", "Неверная версия в Minikube")
            time.sleep(.25)
        request_id = headers["X-Request-ID"]
        require(request_id, "Нет ID запроса в ответе frontend")
        for _ in range(3):
            invalid_input(url)
        save(cycle.results / "traffic.json", dict(http200=120, http422=3, request_id=request_id))

    with tunnel(cycle, "scoring-observe", "scoring-grafana", 13000) as grafana:
        def query(path):
            return json.loads(request(grafana + "/api/" + path, grafana=True)[0])

        def check():
            panels = query("dashboards/uid/credit-scoring")["dashboard"]["panels"]
            counts = {}
            matches = 0
            for panel in panels:
                uid = panel["datasource"]["uid"]
                counts[panel["title"]] = []
                for target in panel["targets"]:
                    expr = target["expr"].replace("$namespace", "scoring-local").replace("$request_id", request_id)
                    base = f"datasources/proxy/uid/{uid}/"
                    if uid == "scoring-loki":
                        path = "loki/api/v1/query_range?" + urlencode({"query": expr, "since": "5m"})
                    else:
                        path = "api/v1/query?" + urlencode({"query": expr})
                    rows = query(base + path)["data"]["result"]
                    counts[panel["title"]].append(len(rows))
                    if uid == "scoring-loki":
                        matches += sum(request_id in line for row in rows for _, line in row["values"])
            ready_rows = query("datasources/proxy/uid/prometheus/api/v1/query?" + urlencode(
                {"query": 'max(scoring_ready{namespace="scoring-local"})'}))["data"]["result"]
            ready = bool(ready_rows and float(ready_rows[0]["value"][1]) == 1)
            save(cycle.results / "grafana-check.json",
                 dict(series_counts=counts, request_id=request_id, loki_matches=matches, ready=ready))
            return len(counts) >= 11 and ready and matches and all(v and all(v) for v in counts.values())

        wait(check, 240, "метрик Grafana и записи Loki", 10)


def cluster(cycle):
    cycle.stage("Minikube, rolling update, откат, HPA")
    cycle.cmd(cycle.py, "scripts/check_k8s.py", "--cluster")
    cycle.stage("Prometheus, Grafana и Loki")
    cycle.cmd(cycle.py, "scripts/check_monitoring.py")
    dashboard(cycle)
    cycle.stage("Остановка backend, ошибка модели и HTTP 503")
    cycle.cmd(cycle.py, "scripts/check_monitoring.py", "--incidents")
    cycle.cmd(cycle.py, "scripts/check_errors.py")
    cycle.cmd(*KUBE, "-n", "scoring-local", "rollout", "status", "deployment/backend", "--timeout=180s")
    cycle.cmd(*KUBE, "-n", "scoring-local", "get", "hpa/backend")
    with (cycle.results / "notifications.log").open("wb") as log:
        cycle.cmd(*KUBE, "-n", "scoring-observe", "logs", "deployment/test-channel",
                  "--timestamps", "--since=1h", output=log)


def airflow(cycle, window):
    cycle.stage("Airflow, автоматический дрейф и восстановление двух кандидатов")
    compose = ("docker", "compose", "-p", "cc-air-" + cycle.project, "-f", "docker-compose.airflow.yml")
    execute = (*compose, "exec", "-T", "airflow")
    home = cycle.root / "artifacts/retraining"
    home.mkdir(exist_ok=True)
    require(not (home / "processed").exists(), "Старая очередь Airflow")

    def healthy():
        health = get("http://127.0.0.1:18080/health")
        if all(health[name]["status"] == "healthy" for name in ("metadatabase", "scheduler")):
            save(cycle.results / "airflow-health.json", health)
            return True

    try:
        cycle.cmd(*compose, "up", "-d", "--build")
        wait(healthy, 480, "запуска Airflow")
        cycle.cmd(*execute, "airflow", "dags", "list")
        cycle.cmd(*execute, "airflow", "dags", "list-import-errors")
        cycle.cmd(*execute, "/opt/venv/bin/python", "-m", "src.retrain", "data", "--enqueue")
        cycle.cmd(cycle.monitor, "-m", "src.drift", "--simulate-drift")
        signal = read(cycle.root / "artifacts/monitoring" / window / "report.json")["retraining"]
        require(signal["decision"] == "queued", "Evidently не создал событие")
        data = home / "processed/data" / (cycle.info["data"] + ".json")
        drift = home / "processed/drift" / f"shifted-{window}.json"
        print("Ожидаем планировщик. Интервал опроса очереди Airflow — пять минут.", flush=True)
        wait(lambda: data.exists() and drift.exists(), 1800, "обоих событий Airflow", 15)
        # Файлы появляются перед тем, как планировщик запишет статус задачи в БД.
        def confirmed():
            try:
                cycle.cmd(*execute, "/opt/airflow/bin/python", "scripts/check_airflow.py", "--window", window)
                return True
            except subprocess.CalledProcessError:
                return False
        wait(confirmed, 300, "проверки DAG", 30)
        report = read(home / "airflow-check.json")
        for key in (report["release"], report["drift"]["release"]):
            cycle.cmd(cycle.py, "scripts/check_retraining.py", "--release", key)
    finally:
        cycle.cmd(*compose, "down")


def audit(cycle):
    cycle.stage("Terraform, Kustomize, Trivy и pip-audit")
    cycle.cmd(cycle.py, "scripts/check_terraform.py")
    for folder in ("k8s/overlays/local", "k8s/overlays/staging", "k8s/overlays/production", "monitoring"):
        subprocess.run(["kubectl", "kustomize", folder], cwd=cycle.root, check=True, stdout=subprocess.DEVNULL)
    archive = cycle.run / "source.zip"
    cycle.cmd("git", "archive", "--format=zip", f"--output={archive}", cycle.sha)
    with zipfile.ZipFile(archive) as source:
        source.extractall(cycle.run / "scan")
    cycle.cmd("trivy", "fs", "--scanners", "secret,misconfig,vuln", "--severity", "HIGH,CRITICAL",
              "--exit-code", "1", "--format", "json", "--output", cycle.results / "trivy.json",
              cycle.run / "scan")
    py = cycle.run / "audit/Scripts/python.exe"
    cycle.cmd(sys.executable, "-m", "venv", py.parents[1])
    cycle.cmd(py, "-m", "pip", "install", "-q", "pip-audit")
    installed = subprocess.check_output([cycle.py, "-m", "pip", "freeze", "--exclude-editable"], text=True)
    packages = cycle.run / "installed.txt"
    packages.write_text(installed.replace("+cpu\n", "\n"), encoding="utf-8")
    # Отдельный кеш не зависит от настроек пути к общему кешу pip в Windows.
    cycle.cmd(py, "-m", "pip_audit", "--cache-dir", cycle.run / "audit-cache",
              "--disable-pip", "--no-deps", "-r", packages,
              "-f", "json", "-o", cycle.results / "pip-audit.json")


def infrastructure(cycle, window):
    cluster(cycle)
    airflow(cycle, window)
    audit(cycle)
