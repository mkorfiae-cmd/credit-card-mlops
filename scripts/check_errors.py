"""Проверка ScoringErrors на отдельной копии API в Minikube."""
import json
import subprocess
from uuid import uuid4

import requests
import yaml

from check_k8s import OUT, PROFILE, ROOT, kubectl, run
from check_monitoring import notification, now, probe

FAIL_EVERY = 5


# Только тестовый процесс возвращает 503 для специально отмеченных прогнозов.
SERVER = """
import uvicorn
import app.api as api
from fastapi import HTTPException

original = api.get_scorer
def test_scorer(request):
    if request.headers.get("X-Test-Error") == "1":
        raise HTTPException(503, "Simulated scoring failure")
    return original(request)

api.get_scorer = test_scorer
uvicorn.run(api.app, host="0.0.0.0", port=8000, access_log=False)
"""


def resources(namespace, image):
    # У отдельного pod нет Service и Ingress. Правило алерта остаётся штатным.
    pod = {
        "apiVersion": "v1", "kind": "Pod",
        "metadata": {"name": "probe", "labels": {"app": "backend"}},
        "spec": {"automountServiceAccountToken": False, "restartPolicy": "Never",
                 "containers": [{"name": "backend", "image": image, "imagePullPolicy": "Never",
                                 "command": ["python", "-c", SERVER],
                                 "ports": [{"name": "http", "containerPort": 8000}],
                                 "readinessProbe": {"httpGet": {"path": "/health/ready", "port": 8000},
                                                    "periodSeconds": 2}}]},
    }
    objects = yaml.safe_load_all((ROOT / "monitoring/targets.yaml").read_text(encoding="utf-8"))
    monitor = next(item for item in objects if item["kind"] == "PodMonitor")
    monitor["spec"]["namespaceSelector"]["matchNames"] = [namespace]
    return yaml.safe_dump_all([pod, monitor])


def exercise(namespace, url):
    data = (ROOT / "tests/sample.json").read_bytes()
    counts = {200: 0, 503: 0}
    since = now()

    def request(fail=False):
        headers = {"Content-Type": "application/json", "X-Test-Error": str(int(fail))}
        response = requests.post(url + "/predict", data=data, headers=headers, timeout=5)
        expected = 503 if fail else 200
        if response.status_code != expected or not response.headers.get("X-Request-ID"):
            raise RuntimeError(f"Expected {expected}, received {response.status_code}")
        counts[expected] += 1

    # Каждый пятый запрос завершается ошибкой. После firing оставляем только успешные.
    def traffic():
        request(fail=sum(counts.values()) % FAIL_EVERY == 0)

    firing = notification("ScoringErrors", "firing", since, namespace=namespace, on_poll=traffic)
    at_firing = dict(counts)
    print("Firing:", firing, at_firing, flush=True)
    healthy = probe()
    resolved = notification("ScoringErrors", "resolved", since, start=firing["start"],
                            namespace=namespace, on_poll=request)
    if not counts[503] or not counts[200] or healthy[0] != 200:
        raise RuntimeError("Incomplete HTTP checks")
    return {"firing": firing, "resolved": resolved, "requests_at_firing": at_firing,
            "requests": counts, "main_probe": healthy}


def main():
    namespace = "credit-errors-" + uuid4().hex[:10]
    base = ["kubectl", "--context", PROFILE]
    kube = [*base, "-n", namespace]
    image = kubectl("get", "deployment/backend", "-o", "jsonpath={.spec.template.spec.containers[0].image}")
    before = probe()
    run(*base, "create", "namespace", namespace)
    try:
        run(*kube, "create", "-f", "-", input=resources(namespace, image), text=True)
        run(*kube, "wait", "pod/probe", "--for=condition=Ready", "--timeout=90s")
        forward = subprocess.Popen([*kube, "port-forward", "--address", "127.0.0.1",
                                    "pod/probe", ":8000"], stdout=subprocess.PIPE, text=True)
        try:
            line = forward.stdout.readline()
            if not line.startswith("Forwarding from 127.0.0.1:"):
                raise RuntimeError("Port forwarding failed")
            evidence = exercise(namespace, "http://" + line.split()[2])
        finally:
            forward.terminate()
            forward.wait(timeout=10)
    finally:
        run(*base, "delete", "namespace", namespace, "--timeout=120s")

    after = probe()
    if before[2] != after[2] or after[0] != 200:
        raise RuntimeError("Unexpected change to the main API")
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "ScoringErrors.json").write_text(json.dumps(evidence, indent=2))
    print("ScoringErrors passed:", evidence)


if __name__ == "__main__":
    main()
