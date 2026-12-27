"""Выпуск по digest и возврат последнего проверенного комплекта."""
import argparse
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
from time import monotonic

import yaml

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "out"
LIMITS = yaml.safe_load((ROOT / "delivery.yaml").read_text())
FIELDS = ("sha", "model_version", "model_hash", "processor_hash", "threshold")


def render(environment, host, release):
    if not re.fullmatch(r"[a-z0-9.-]+", host) or host.endswith(".invalid"):
        raise ValueError("Invalid host")
    raw = subprocess.check_output(["kubectl", "kustomize", str(ROOT / "k8s/overlays" / environment)])
    objects = []
    for obj in yaml.safe_load_all(raw):
        kind = obj["kind"]
        if kind == "Namespace":
            continue
        if kind == "Ingress":
            obj["spec"]["rules"][0]["host"] = host
        if kind == "ConfigMap":
            obj["data"]["MODEL_VERSION"] = release["model_version"]
        if kind == "Deployment":
            service = obj["metadata"]["name"]
            digest = release["images"][service]["digest"]
            if not re.fullmatch(r"cr\.yandex/[a-z0-9]+/credit-" + service + r"@sha256:[a-f0-9]{64}", digest):
                raise ValueError("Expected immutable image")
            template = obj["spec"]["template"]
            template["spec"]["containers"][0]["image"] = digest
            template["metadata"]["annotations"] = {"scoring/revision": release["sha"],
                                                   "scoring/model": release["model_hash"]}
        objects.append(obj)
    return {"release": release, "objects": objects}


def check_limits(count, errors, p95):
    if count < LIMITS["min_predictions"] or errors / count > LIMITS["max_error_rate"]:
        raise RuntimeError("Insufficient traffic or high error rate")
    if p95 is None or not 0 <= p95 <= LIMITS["max_p95_ms"]:
        raise RuntimeError("High latency")


def verify(report, release):
    if any(report["info"].get(key) != release[key] for key in FIELDS):
        raise RuntimeError("Unexpected running model or revision")
    prediction = report["prediction"]
    if (prediction["model_version"] != release["model_version"]
            or not 0 <= prediction["probability"] <= 1
            or prediction["prediction"] != int(prediction["probability"] >= release["threshold"])):
        raise RuntimeError("Invalid prediction")
    check_limits(report["count"], report["errors"], report["p95"])


# Команда запускается внутри каждого pod. Считаем прирост счётчиков за окно.
PROBE = """
import json, sys, time
from urllib.request import Request, urlopen
from prometheus_client.parser import text_string_to_metric_families
base = "http://127.0.0.1:8000"
body = sys.stdin.buffer.read()
def metrics():
    text = urlopen(base + "/metrics", timeout=5).read().decode()
    count = errors = 0
    buckets = {}
    for family in text_string_to_metric_families(text):
        for sample in family.samples:
            if sample.labels.get("route") != "/predict":
                continue
            if sample.name == "scoring_requests_total":
                count += sample.value
                if sample.labels["status"].startswith("5"):
                    errors += sample.value
            if sample.name == "scoring_duration_seconds_bucket":
                bound = float(sample.labels["le"])
                buckets[bound] = buckets.get(bound, 0) + sample.value
    return count, errors, buckets

json.load(urlopen(base + "/health/ready", timeout=5))
info = json.load(urlopen(base + "/model/info", timeout=5))
start, failures, before = metrics()
end = time.monotonic() + int(sys.argv[1])
while time.monotonic() < end:
    request = Request(base + "/predict", body, {"Content-Type":"application/json"})
    prediction = json.load(urlopen(request, timeout=5))
    time.sleep(1)
count, errors, buckets = metrics()
count -= start
p95 = next((b * 1000 for b in sorted(buckets) if buckets[b] - before.get(b, 0) >= .95 * count), 1e9)
print(json.dumps(dict(info=info, prediction=prediction, count=count, errors=errors-failures, p95=p95)))
"""


class Cluster:
    def __init__(self, environment):
        self.namespace = "scoring-" + environment
        self.command = ["kubectl", "--context", os.environ["KUBE_CONTEXT"], "-n", self.namespace]

    def kubectl(self, *args, data=None):
        return subprocess.run([*self.command, *args], input=data, text=True, stdout=subprocess.PIPE,
                              check=True, timeout=360).stdout.strip()

    def prepare(self):
        self.kubectl("get", "namespace", self.namespace)
        if not self.kubectl("get", "secret/scoring-cache", "--ignore-not-found", "-o", "name"):
            secret = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "scoring-cache"},
                      "stringData": {"password": secrets.token_hex(32), "key": secrets.token_hex(32)}}
            self.kubectl("create", "-f", "-", data=json.dumps(secret))
        if not self.kubectl("get", "secret/scoring-private", "--ignore-not-found", "-o", "name"):
            secret = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "scoring-private"},
                      "stringData": {"salt": secrets.token_hex(32)}}
            self.kubectl("create", "-f", "-", data=json.dumps(secret))
        saved = self.kubectl("get", "configmap/scoring-last-good", "--ignore-not-found", "-o", "json")
        if saved:
            return json.loads(json.loads(saved)["data"]["snapshot"])
        if self.kubectl("get", "deployment/backend", "deployment/frontend", "--ignore-not-found", "-o", "name"):
            raise RuntimeError("Existing installation has no verified rollback snapshot")
        return None

    def apply(self, snapshot):
        print("Applying:", snapshot["release"]["images"]["backend"]["digest"], flush=True)
        self.kubectl("apply", "-f", "-", data=yaml.safe_dump_all(snapshot["objects"]))
        for app in ("backend", "frontend"):
            self.kubectl("rollout", "status", "deployment/" + app, "--timeout=300s")

    def monitor(self, snapshot):
        release = snapshot["release"]
        sample = (ROOT / "tests/sample.json").read_text()
        pods = json.loads(self.kubectl("get", "pods", "-l", "app=backend", "-o", "json"))["items"]
        reports = []
        for pod in pods:
            if pod["metadata"].get("deletionTimestamp"):
                continue
            if pod["spec"]["containers"][0]["image"] != release["images"]["backend"]["digest"]:
                raise RuntimeError("Unexpected pod image")
            report = json.loads(self.kubectl("exec", "-i", pod["metadata"]["name"], "-c", "backend",
                                             "--", "python", "-c", PROBE, str(LIMITS["window_seconds"]),
                                             data=sample))
            verify(report, release)
            reports.append(report)
        if not reports:
            raise RuntimeError("No backend pods")
        response = self.kubectl("exec", "deploy/frontend", "-c", "frontend", "--", "wget", "-qO-",
                                "--header=Content-Type: application/json", "--post-data=" + sample.strip().replace("\n", ""),
                                "http://127.0.0.1/api/predict")
        if json.loads(response)["model_version"] != release["model_version"]:
            raise RuntimeError("Frontend proxy failed")
        return reports

    def confirm(self, snapshot):
        obj = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "scoring-last-good"},
               "data": {"snapshot": json.dumps(snapshot)}}
        self.kubectl("apply", "-f", "-", data=json.dumps(obj))


def restore(cluster, previous, snapshot, history):
    started = monotonic()
    history["status"] = "failed"
    if previous:
        cluster.apply(previous)
        history["restored"] = cluster.monitor(previous)
        history["status"] = "rolled_back"
    else:
        cluster.kubectl("delete", "--ignore-not-found", "-f", "-", data=yaml.safe_dump_all(snapshot["objects"]))
        history["status"] = "first_install_removed"
    history["recovery_seconds"] = monotonic() - started


def deploy(cluster, snapshot, history):
    previous = cluster.prepare()
    try:
        cluster.apply(snapshot)
        history["measurements"] = cluster.monitor(snapshot)
        cluster.confirm(snapshot)
        history["status"] = "confirmed"
    except Exception:
        restore(cluster, previous, snapshot, history)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("environment", choices=["staging", "production"])
    env = parser.parse_args().environment
    release = json.loads((OUT / "release.json").read_text())
    if release["sha"] != os.environ["GITHUB_SHA"]:
        raise RuntimeError("Unexpected revision")
    history = {"environment": env, "release": release}
    try:
        snapshot = render(env, os.environ["SCORING_HOST"], release)
        deploy(Cluster(env), snapshot, history)
    finally:
        (OUT / f"{env}.json").write_text(json.dumps(history, indent=2))
    print("Verified:", env, release["sha"])
