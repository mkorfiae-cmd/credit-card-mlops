"""Проверка трёх контейнеров в отдельном проекте Docker Compose."""
import json
import os
from pathlib import Path
import subprocess
import time
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
API = "http://127.0.0.1:18000"
WEB = "http://127.0.0.1:18080"
COMPOSE = ["docker", "compose", "-p", "credit-check-" + str(os.getpid()), "--profile", "training"]


def compose(*args):
    subprocess.run([*COMPOSE, *args], cwd=ROOT, check=True)


def call(url, payload=None):
    req = Request(url, data=payload, headers={"Content-Type": "application/json"})
    with urlopen(req, timeout=10) as response:
        return response.read()


def check_service(version, payload):
    for _ in range(40):
        try:
            if b"application" in call(WEB + "/") and b"/api/" in call(WEB + "/app.js"):
                break
        except OSError:
            pass
        time.sleep(1)
    else:
        raise RuntimeError("Frontend not ready")
    info = json.loads(call(API + "/model/info"))
    direct = json.loads(call(API + "/predict", payload))
    proxied = json.loads(call(WEB + "/api/predict", payload))
    if direct != proxied or info["model_version"] != version or direct["model_version"] != version:
        raise RuntimeError("Version or proxy mismatch")
    if direct["prediction"] != int(direct["probability"] >= info["threshold"]):
        raise RuntimeError("Threshold mismatch")
    print("Verified:", direct, flush=True)
    return direct


def main():
    os.environ.update(API_PORT="18000", WEB_PORT="18080", MODEL_VERSION="pd01")
    payload = (ROOT / "tests/sample.json").read_bytes()
    compose("config", "--quiet")
    compose("build", "frontend", "backend", "trainer")
    try:
        compose("run", "--rm", "trainer", "dvc", "pull", "-r", "shared")
        for version in ("pd01", "v3"):
            os.environ["MODEL_VERSION"] = version
            compose("up", "--wait", "--force-recreate", "backend", "frontend")
            first = check_service(version, payload)
            compose("exec", "-T", "backend", "python", "-c",
                    "from pathlib import Path; assert not list(Path('/service').rglob('*.csv'))")
            compose("restart", "backend")
            compose("up", "--wait", "backend", "frontend")
            if check_service(version, payload) != first:
                raise RuntimeError("Prediction changed after restart")
    finally:
        compose("down")
    print("COMPOSE CHECK PASSED")


if __name__ == "__main__":
    main()
