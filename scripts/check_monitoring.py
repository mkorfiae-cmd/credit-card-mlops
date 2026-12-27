import argparse
import json
from datetime import datetime, timezone

from check_k8s import KUBE, NAMESPACE, OUT, PROFILE, ROOT, kubectl, rollout, run, wait_until

OBS = ["kubectl", "--context", PROFILE, "-n", "scoring-observe"]


def install(context=PROFILE, namespace=NAMESPACE):
    observed = ["kubectl", "--context", context, "-n", "scoring-observe"]
    service = ["kubectl", "--context", context, "-n", namespace]

    # Учебный пароль задаём только для локального стенда Minikube.
    local_options = []
    if context == PROFILE and namespace == NAMESPACE:
        local_options = ["--set-string", "grafana.adminUser=admin,grafana.adminPassword=admin"]

    run("helm", "upgrade", "--install", "scoring", "kube-prometheus-stack",
        "--repo", "https://prometheus-community.github.io/helm-charts",
        "--kube-context", context, "-n", "scoring-observe", "--create-namespace",
        "-f", "monitoring/stack.yaml", *local_options, "--wait", "--timeout", "12m")
    run(*service, "apply", "-f", "monitoring/read-logs.yaml")
    status = ROOT / "artifacts/monitoring/status.json"
    if status.exists() and namespace == NAMESPACE:
        window = kubectl("create", "configmap", "scoring-window", "--dry-run=client",
                         "--from-file=" + str(status), "-o", "json")
        run(*KUBE, "apply", "-f", "-", input=window, text=True)
    run(*observed, "apply", "-k", "monitoring")
    for service in ("test-channel", "loki", "alloy"):
        run(*observed, "rollout", "status", f"deployment/{service}", "--timeout=180s")


def now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def notification(name, state, since, start=None, namespace=NAMESPACE, on_poll=None):
    matched = []

    def received():
        if on_poll:
            on_poll()
        logs = run(*OBS, "logs", "deployment/test-channel", "--since-time", since,
                   capture_output=True, text=True).stdout
        for line in logs.splitlines():
            if line.startswith("{"):
                row = json.loads(line)
                if (row["alert"] == name and row["state"] == state and row["namespace"] == namespace
                        and (start is None or start == row["start"])):
                    matched.append(row)
                    return True

    wait_until(received, timeout=420)
    return matched[0]


def probe():
    data = (ROOT / "tests/sample.json").read_bytes()
    code = ("import json,urllib.request as u;"
            f"r=u.urlopen(u.Request('http://127.0.0.1:8000/predict',{data!r},"
            "{'Content-Type':'application/json'}),timeout=10);"
            "print(json.dumps([r.status,r.headers['X-Request-ID'],json.load(r)['model_version']]))")
    return json.loads(kubectl("exec", "deployment/backend", "--", "python", "-c", code))


def incident(name):
    rollout()
    before = probe()
    since = now()
    if name == "ScoringUnavailable":
        count = kubectl("get", "deployment/backend", "-o", "jsonpath={.spec.replicas}")
        hpa = json.loads(kubectl("get", "hpa/backend", "-o", "json"))
        # При повторном создании сохраняем метки стенда, но не служебные поля Kubernetes.
        hpa["metadata"] = {"name": "backend", "labels": hpa["metadata"].get("labels", {})}
        hpa.pop("status", None)
        kubectl("delete", "hpa/backend")
        try:
            kubectl("scale", "deployment/backend", "--replicas=0")
            firing = notification(name, "firing", since)
        finally:
            try:
                kubectl("scale", "deployment/backend", f"--replicas={count}")
            finally:
                run(*KUBE, "apply", "-f", "-", input=json.dumps(hpa), text=True)
    else:
        revision = json.loads(kubectl("get", "deployment/backend", "-o", "json"))[
            "metadata"]["annotations"]["deployment.kubernetes.io/revision"]
        kubectl("set", "env", "deployment/backend", "MODEL_VERSION=invalid")
        try:
            firing = notification(name, "firing", since)
        finally:
            kubectl("rollout", "undo", "deployment/backend", f"--to-revision={revision}")
    rollout()
    resolved = notification(name, "resolved", since, firing["start"])
    after = probe()
    if after[0] != 200 or not after[1] or after[2] != before[2]:
        raise RuntimeError(after)
    return {"firing": firing, "resolved": resolved, "recovered": now(), "probe": after}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--incidents", action="store_true", help="Interrupt scoring-local in credit-lab")
    args = parser.parse_args()
    install()
    if args.incidents:
        OUT.mkdir(parents=True, exist_ok=True)
        for alert in ("ScoringUnavailable", "ScoringModelLoadFailed"):
            evidence = incident(alert)
            (OUT / f"{alert}.json").write_text(json.dumps(evidence, indent=2))
            print(alert, evidence)
    print("Monitoring installed in", PROFILE)
