"""Проверка выбранной ревизии и комплекта v3 перед сборкой."""
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.request import Request, urlopen

import yaml

from src.features import FEATURES, ROOT
from src.retrain import BASE, CONFIG, dvc, read, reasons, version, write

BRANCH = "main"
FILES = ["v3/model.json", "v3/preprocessor.joblib", "onnx_fp32/model.onnx", "onnx_int8/model.onnx"]


def check_revision(branch, expected, actual):
    if branch != BRANCH or expected != actual or not re.fullmatch("[a-f0-9]{40}", actual):
        raise ValueError("Unexpected branch or commit")


def sign(payload, secret):
    if not secret:
        raise ValueError("Missing signing key")
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def verify_event(payload, signature, secret, sha):
    if not hmac.compare_digest(sign(payload, secret), signature):
        raise ValueError("Invalid Airflow signature")
    event = json.loads(payload)
    source = event["source"]
    check_revision(BRANCH, source["sha"], sha)
    if source["simulation"] or version(source["md5"]) == BASE:
        raise ValueError("Demo data cannot be released")
    if source["cause"] not in ("data", "drift", "schedule") or reasons(event["evaluation"], CONFIG):
        raise ValueError("Candidate rejected")
    manifest = event["manifest"]
    fp32 = manifest["results"]["fp32"]
    if not fp32["accepted"] or event["evaluation"]["candidate"] != fp32["metrics"]:
        raise ValueError("Metrics do not match the candidate")
    if not re.fullmatch("[0-9a-f]{24}", event["release"]):
        raise ValueError("Invalid release ID")
    pointer, = event["dvc"]["outs"]
    if pointer["path"] != "bundle" or not re.fullmatch(r"[a-f0-9]{32}\.dir", pointer["md5"]):
        raise ValueError("Invalid DVC pointer")
    return event


def notify(job, release):
    # Локальный режим завершается записью манифеста без обращения к GitHub.
    repo = os.getenv("DELIVERY_REPOSITORY")
    if not repo or release["source"]["simulation"] or (job / "sent").exists():
        return
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise ValueError("Invalid repository")
    sha = release["source"]["sha"]
    payload = json.dumps(release, sort_keys=True)
    secret = os.environ["RELEASE_SIGNING_KEY"]
    signature = sign(payload, secret)
    verify_event(payload, signature, secret, sha)
    if sha != os.environ["SOURCE_SHA"]:
        raise ValueError("Trainer version changed")

    dvc(job, "push", "-r", "source", "bundle.dvc")
    inputs = {"revision": sha, "candidate": payload, "signature": signature}
    body = json.dumps({"ref": BRANCH, "inputs": inputs}).encode()
    url = f"https://api.github.com/repos/{repo}/actions/workflows/delivery.yml/dispatches"
    request = Request(url, body, {"Authorization": "Bearer " + os.environ["DELIVERY_TOKEN"],
                                  "Content-Type": "application/json"})
    with urlopen(request, timeout=30) as reply:
        if reply.status not in (200, 204):
            raise RuntimeError("Dispatch failed")
    (job / "sent").touch()


def verify_files(root, manifest):
    if manifest["features"] != FEATURES or manifest["model_version"] != "v3":
        raise ValueError("Schema mismatch")
    if not manifest["results"]["fp32"]["accepted"] or set(manifest["sha256"]) != set(FILES):
        raise ValueError("Unverified model")
    for name in FILES:
        with (root / name).open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != manifest["sha256"][name]:
            raise ValueError(f"Invalid digest: {name}")
    if read(root / "v3/model.json")["threshold"] != manifest["threshold"]:
        raise ValueError("Threshold mismatch")


def restore(event, artifacts):
    # Распаковываем только в чистом рабочем каталоге CI.
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        job = Path(folder)
        dvc(job, "init", "--no-scm")
        dvc(job, "remote", "add", "--local", "-d", "source", os.environ["DVC_REMOTE_URL"])
        dvc(job, "remote", "modify", "--local", "source", "endpointurl", os.environ["DVC_ENDPOINT_URL"])
        (job / "bundle.dvc").write_text(yaml.safe_dump(event["dvc"]))
        dvc(job, "pull", "bundle.dvc")
        bundle = job / "bundle"
        manifest = read(bundle / "validation_onnx/manifest.json")
        if manifest != event["manifest"]:
            raise ValueError("Manifest mismatch")
        verify_files(bundle, manifest)
        for name in FILES + ["validation_onnx/manifest.json"]:
            temp = artifacts / (name + ".new")
            shutil.copyfile(bundle / name, temp)
            temp.replace(artifacts / name)


def main():
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    check_revision(os.environ["GITHUB_REF_NAME"], os.environ["REVISION"], sha)
    if os.environ["GITHUB_SHA"] != sha or os.environ["GITHUB_EVENT_NAME"] != "workflow_dispatch":
        raise ValueError("Release requires an explicit dispatch")
    artifacts = ROOT / "artifacts"
    payload = os.getenv("CANDIDATE")
    release = "baseline"
    if payload:
        event = verify_event(payload, os.environ["SIGNATURE"], os.environ["RELEASE_SIGNING_KEY"], sha)
        release = event["release"]
        restore(event, artifacts)
    elif os.getenv("SIGNATURE"):
        raise ValueError("Missing signed payload")
    manifest = read(artifacts / "validation_onnx/manifest.json")
    verify_files(artifacts, manifest)
    hashes = manifest["sha256"]
    result = {"sha": sha, "release": release, "model_version": "v3",
              "threshold": manifest["threshold"], "model_hash": hashes["onnx_fp32/model.onnx"],
              "processor_hash": hashes["v3/preprocessor.joblib"],
              "dvc_lock": hashlib.sha256((ROOT / "dvc.lock").read_bytes()).hexdigest()}
    write(ROOT / "out/release.json", result)
    print("Verified release:", result)


if __name__ == "__main__":
    main()
