"""Проверка без создания ресурсов. --state проверяет уже применённую конфигурацию."""
import argparse
import os
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "infra"


def check(directory, bucket=None):
    with tempfile.TemporaryDirectory() as cache:
        env = dict(os.environ, TF_DATA_DIR=cache, TF_IN_AUTOMATION="1", TF_INPUT="0")
        command = ["terraform", f"-chdir={directory}"]
        backend = f"-backend-config=bucket={bucket}" if bucket else "-backend=false"
        subprocess.run([*command, "init", backend], check=True, env=env)
        subprocess.run([*command, "validate"], check=True, env=env)
        if bucket:
            subprocess.run([*command, "state", "list"], check=True, env=env)
            subprocess.run([*command, "plan", "-detailed-exitcode", "-lock-timeout=60s"],
                           check=True, env=env)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", choices=["staging", "production"])
    args = parser.parse_args()
    subprocess.run(["terraform", "fmt", "-check", "-recursive", str(ROOT)], check=True)
    if args.state:
        check(ROOT / "envs" / args.state, os.environ["TF_STATE_BUCKET"])
    else:
        for folder in ("bootstrap", "envs/staging", "envs/production"):
            check(ROOT / folder)
    print("Terraform checks passed")
