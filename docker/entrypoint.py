import os
import subprocess
import sys

remote = os.getenv("DVC_REMOTE_URL", "/dvc-store")
subprocess.run(["dvc", "remote", "add", "--local", "-f", "-d", "shared", remote], check=True)
if endpoint := os.getenv("DVC_ENDPOINT_URL"):
    subprocess.run(["dvc", "remote", "modify", "--local", "shared", "endpointurl", endpoint],
                   check=True)
os.execvp(sys.argv[1], sys.argv[1:])
