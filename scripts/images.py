"""Сборка, автономная проверка и публикация одного комплекта образов."""
import argparse
import json
import os
import re
import subprocess
from pathlib import Path
from time import sleep
from urllib.request import Request, urlopen

OUT = Path("out")
SERVICES = ("frontend", "backend", "trainer", "backend-gpu")


def docker(*command):
    return subprocess.check_output(["docker", *command], text=True).strip()


def build(release):
    registry = os.environ["REGISTRY_ID"]
    if not re.fullmatch("[a-z0-9]+", registry):
        raise ValueError("Invalid registry")
    release["images"] = {}
    for service in SERVICES:
        tag = f"cr.yandex/{registry}/credit-{service}:{release['sha']}-v3-{release['release']}"
        subprocess.run(["docker", "build", "-t", tag, "-f", "docker/Dockerfile", "--target", service,
                        "--build-arg", "SOURCE_SHA=" + release["sha"],
                        "--label", "org.opencontainers.image.revision=" + release["sha"],
                        "--label", "scoring.model=" + release["model_hash"], "."], check=True)
        release["images"][service] = {"tag": tag, "id": docker("image", "inspect", "-f", "{{.Id}}", tag)}
    docker("save", "-o", str(OUT / "images.tar"), *(r["tag"] for r in release["images"].values()))


def smoke(release):
    tag = release["images"]["backend"]["tag"]
    container = docker("run", "-d", "--rm", "-p", "127.0.0.1::8000", "-e", "MODEL_VERSION=v3", tag)
    try:
        base = "http://" + docker("port", container, "8000/tcp")
        for _ in range(60):
            try:
                with urlopen(base + "/health/ready", timeout=2) as reply:
                    if reply.status == 200:
                        break
            except OSError:
                sleep(1)
        else:
            raise RuntimeError("Image failed readiness")
        with urlopen(base + "/model/info", timeout=5) as reply:
            info = json.load(reply)
        for key in ("sha", "model_version", "model_hash", "processor_hash", "threshold"):
            if info.get(key) != release[key]:
                raise ValueError(f"Image mismatch: {key}")
        sample = Path("tests/sample.json").read_bytes()
        request = Request(base + "/predict", sample, {"Content-Type": "application/json"})
        with urlopen(request, timeout=5) as reply:
            result = json.load(reply)
        if not 0 <= result["probability"] <= 1 or result["model_version"] != "v3":
            raise ValueError("Invalid prediction")
    finally:
        docker("stop", container)
    docker("run", "--rm", release["images"]["frontend"]["tag"], "test", "-s", "/usr/share/nginx/html/index.html")
    docker("run", "--rm", release["images"]["trainer"]["tag"], "dvc", "--version")


def publish(image):
    tag = image["tag"]
    repository = tag.split(":")[0]
    docker("push", tag)
    refs = json.loads(docker("image", "inspect", "-f", "{{json .RepoDigests}}", tag))
    digest, = [ref for ref in refs if ref.startswith(repository + "@sha256:")]
    image["digest"] = digest
    print("Published:", digest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("step", choices=["build", "test", "publish"])
    step = parser.parse_args().step
    path = OUT / "release.json"
    release = json.loads(path.read_text())
    if release["sha"] != os.environ["GITHUB_SHA"]:
        raise ValueError("Unexpected revision")
    if step == "build":
        build(release)
    else:
        docker("load", "-i", str(OUT / "images.tar"))
        for image in release["images"].values():
            if docker("image", "inspect", "-f", "{{.Id}}", image["tag"]) != image["id"]:
                raise ValueError("Image ID changed")
        if step == "test":
            smoke(release)
        else:
            for image in release["images"].values():
                publish(image)
    path.write_text(json.dumps(release, indent=2))
    print("Completed:", step)
