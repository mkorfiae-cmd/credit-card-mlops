"""Запуск только на переданном тестовом кластере с уже созданными узлами."""
import argparse
import csv
import json
import re
import subprocess
import time
from uuid import uuid4

import yaml

from check_k8s import HOST, OUT, ROOT, load, run, wait_until
from check_monitoring import install


def select(results, target, max_latency):
    models = {row["profile"]["model_hash"] for row in results if row.get("version") == "v3"}
    processors = {row["profile"]["processor_hash"] for row in results if "profile" in row}
    if len(models) > 1 or len(processors) > 1:
        raise ValueError("Incompatible model bundles")
    passed = [row for row in results if row["errors"] == 0 and row["rps"] >= target
              and row["p95"] <= max_latency]
    return min(passed, key=lambda row: row["cost_per_1000"], default=None)


def manifests(namespace, images, version, hardware, replicas):
    rendered = run("kubectl", "kustomize", "k8s/cloud", capture_output=True).stdout
    resources = []
    for obj in yaml.safe_load_all(rendered):
        name = obj["metadata"]["name"]
        if obj["kind"] in ("Ingress", "HorizontalPodAutoscaler"):
            continue
        obj["metadata"]["namespace"] = namespace
        if obj["kind"] == "Deployment":
            pod = obj["spec"]["template"]["spec"]
            container = pod["containers"][0]
            container["image"] = images[name]
            if name == "backend":
                obj["spec"]["replicas"] = replicas
                pod["nodeSelector"]["hardware"] = hardware
                container["env"] = [{"name": "MODEL_VERSION", "value": version},
                                    {"name": "MODEL_DEVICE", "value": "cuda" if hardware == "gpu" else "cpu"}]
                if hardware == "gpu":
                    pod["tolerations"] = [{"key": "hardware", "value": "gpu", "effect": "NoSchedule"}]
                    container["resources"]["limits"]["nvidia.com/gpu"] = 1
                    container["resources"]["limits"]["memory"] = "6Gi"
        resources.append(obj)
    return yaml.safe_dump_all(resources)


def measure(args, hardware, version, replicas):
    namespace = "credit-bench-" + uuid4().hex[:10]
    base = ["kubectl", "--context", args.context]
    kube = [*base, "-n", namespace]
    images = {"backend": getattr(args, hardware), "frontend": args.frontend}
    label = f"{namespace}-{hardware}-{version}-{replicas}"
    run(*base, "create", "namespace", namespace)
    forward = traffic = None

    def output(*command):
        return run(*kube, *command, capture_output=True, text=True).stdout.strip()

    try:
        run(*kube, "apply", "-f", "-", input=manifests(namespace, images, version, hardware, replicas),
            text=True)
        for service in ("backend", "frontend"):
            output("rollout", "status", f"deployment/{service}", "--timeout=480s")
        sample = (ROOT / "tests/sample.json").read_text()
        probe = json.loads(output("exec", "deploy/backend", "--", "python", "-m", "src.device_test", sample))
        pods = json.loads(output("get", "pods", "-l", "app=backend", "-o", "json"))["items"]
        nodes = sorted({pod["spec"]["nodeName"] for pod in pods})
        node_info = []
        for node in nodes:
            info = json.loads(output("get", "node", node, "-o", "json"))
            node_info.append({"name": node, "type": info["metadata"]["labels"]["node.kubernetes.io/instance-type"],
                              "capacity": info["status"]["capacity"]})

        # Контрольный pod без метки frontend не должен подключиться к backend.
        address = output("get", "svc/backend", "-o", "jsonpath={.spec.clusterIP}")
        code = ("import socket; s=socket.socket(); s.settimeout(4); "
                f"assert s.connect_ex(('{address}',8000)) != 0; print('BLOCKED')")
        blocked = output("run", "denied", "--restart=Never", "--image=" + images["backend"],
                         "--attach", "--command", "--", "python", "-c", code)
        if "BLOCKED" not in blocked:
            raise RuntimeError("NetworkPolicy check failed")

        forward = subprocess.Popen([*kube, "port-forward", "service/frontend", "18081:80"],
                                   stdout=subprocess.DEVNULL)
        from urllib.request import urlopen

        def healthy():
            if forward.poll() is not None:
                raise RuntimeError("Port forwarding failed")
            with urlopen(HOST + "/api/model/info", timeout=3) as reply:
                return json.load(reply)["model_version"] == version

        wait_until(healthy)
        traffic = load(label, args.seconds, args.users, HOST + "/api")
        samples = []
        while traffic.poll() is None:
            snapshot = {"time": time.time(), "pods": output("top", "pods", "-l", "app=backend")}
            if hardware == "gpu":
                snapshot["gpu"] = [output("exec", pod["metadata"]["name"], "--", "nvidia-smi",
                    "--query-gpu=utilization.gpu,memory.used", "--format=csv,noheader,nounits") for pod in pods]
            samples.append(snapshot)
            time.sleep(5)
        with (OUT / f"{label}_stats.csv").open(encoding="utf-8-sig") as file:
            rows = list(csv.DictReader(file))
        row = next(item for item in rows if item["Name"] == "/predict")
        errors = int(rows[-1]["Failure Count"])
        if not samples or not int(row["Request Count"]) or (traffic.returncode and not errors):
            raise RuntimeError("No valid measurements")
        rps = float(row["Requests/s"])
        cost = getattr(args, hardware + "_hour") * len(nodes)
        result = dict(hardware=hardware, version=version, replicas=replicas, nodes=node_info,
                      images=images, profile=probe, samples=samples, users=args.users, seconds=args.seconds,
                      errors=errors, rps=rps, p50=float(row["50%"]), p95=float(row["95%"]),
                      p99=float(row["99%"]), cost_per_1000=cost * 1000 / (3600 * rps))
        (OUT / f"{label}.json").write_text(json.dumps(result, indent=2))
        return result
    finally:
        for process in (traffic, forward):
            if process and process.poll() is None:
                process.terminate()
                process.wait(timeout=15)
        run(*base, "delete", "namespace", namespace, "--timeout=180s")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--context", required=True)
    parser.add_argument("--environment", choices=["staging", "production"], default="staging")
    parser.add_argument("--install-monitoring", action="store_true")
    parser.add_argument("--frontend")
    parser.add_argument("--cpu")
    parser.add_argument("--gpu")
    parser.add_argument("--cpu-hour", type=float)
    parser.add_argument("--gpu-hour", type=float)
    parser.add_argument("--target-rps", type=float)
    parser.add_argument("--max-p95", type=float)
    parser.add_argument("--users", type=int, default=20)
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--replicas", type=int, nargs="+", default=[1])
    args = parser.parse_args()
    if args.install_monitoring:
        run("kubectl", "--context", args.context, "apply", "-f",
            f"k8s/overlays/{args.environment}/namespace.yaml")
        return install(args.context, "scoring-" + args.environment)
    if args.environment != "staging":
        parser.error("Use a staging cluster for load tests")
    current = run("kubectl", "--context", args.context, "get", "namespace", "scoring-production",
                  "--ignore-not-found", "-o", "name", capture_output=True, text=True)
    if current.stdout.strip():
        parser.error("Production cluster detected")
    run("kubectl", "--context", args.context, "get", "namespace", "scoring-staging")
    devices = ["cpu", "gpu"] if args.gpu else ["cpu"]
    for image in [args.frontend, *(getattr(args, device) for device in devices)]:
        if not re.fullmatch(r"[a-z0-9./:_-]+@sha256:[0-9a-f]{64}", image or ""):
            parser.error("Use immutable image digests")
    for value in [args.target_rps, args.max_p95, args.users, *args.replicas,
                  *(getattr(args, d + "_hour") for d in devices)]:
        if not value or value <= 0 or args.seconds < 30:
            parser.error("Set positive hourly prices, targets and load parameters")
    OUT.mkdir(parents=True, exist_ok=True)
    results = []
    for count in args.replicas:
        for device in devices:
            results.append(measure(args, device, "v3", count))
        results.append(measure(args, "cpu", "v3-int8", count))
    best = select(results, args.target_rps, args.max_p95)
    if not best:
        raise RuntimeError("No configuration met the targets")
    repeat = measure(args, best["hardware"], best["version"], best["replicas"])
    if not select([repeat], args.target_rps, args.max_p95):
        raise RuntimeError("Repeat test failed")
    print("Compared:", devices, "Verified:", repeat["hardware"], repeat["version"], repeat["replicas"])
    print("Compute cost per 1000 predictions:", repeat["cost_per_1000"])


if __name__ == "__main__":
    main()
