"""Проверка кеша в одноразовом проекте Compose с настоящим Redis."""
import json
import os
from pathlib import Path
import secrets
import subprocess
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "cache-test-" + secrets.token_hex(5)


def compose(*args):
    command = ["docker", "compose", "-p", PROJECT, "-f", "docker-compose.yml",
               "-f", "docker-compose.redis.yml", *args]
    return subprocess.check_output(command, cwd=ROOT, text=True).strip()


def predict(url, status):
    payload = (ROOT / "tests/sample.json").read_bytes()
    request = Request(url + "/predict", payload, {"Content-Type": "application/json"})
    with urlopen(request, timeout=15) as response:
        result = json.load(response)
        if response.headers.get("X-Cache") != status or result["model_version"] != os.environ["MODEL_VERSION"]:
            raise RuntimeError(f"Expected {status}, got {response.headers.get('X-Cache')}")
    return result


def main():
    os.environ.update(API_PORT="0", REDIS_PASSWORD=secrets.token_hex(32),
                      CACHE_KEY_SECRET=secrets.token_hex(32), CACHE_TTL_SECONDS="300")
    compose("config", "--quiet")
    compose("build", "backend")
    try:
        compose("up", "--wait", "--wait-timeout", "90", "redis")
        for version in ("pd01", "v3"):
            # Оставляем Redis запущенным при смене модели.
            os.environ["MODEL_VERSION"] = version
            compose("up", "--wait", "--wait-timeout", "120", "--no-deps", "backend")
            url = "http://" + compose("port", "backend", "8000")
            first = predict(url, "miss")
            if predict(url, "hit") != first:
                raise RuntimeError("Cached prediction changed")
            print("Cache miss and hit verified:", version)
        compose("stop", "redis")
        if predict(url, "unavailable") != first:
            raise RuntimeError("Prediction changed after stopping Redis")
    finally:
        compose("down", "--volumes", "--timeout", "5")
    print("Redis check passed:", PROJECT)


if __name__ == "__main__":
    main()
