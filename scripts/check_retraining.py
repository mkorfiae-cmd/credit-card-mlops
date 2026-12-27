import argparse
import json
import sys
import tempfile
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.model_handler import OnnxScorer
from src.features import ROOT
from src.retrain import HOME, dvc, read


def restore(path):
    release = read(path)
    # Проверяем восстановление из DVC без доступа к кэшу обучения.
    with tempfile.TemporaryDirectory(dir=HOME, prefix="restore-") as temp:
        job = Path(temp)
        dvc(job, "init", "--no-scm")
        dvc(job, "remote", "add", "--local", "-d", "candidates", str(HOME / "store"))
        (job / "bundle.dvc").write_text(yaml.safe_dump(release["dvc"]))
        dvc(job, "pull", "bundle.dvc")
        bundle = job / "bundle"
        if read(bundle / "validation_onnx/manifest.json") != release["manifest"]:
            raise ValueError("Manifest mismatch")
        scorer = OnnxScorer(bundle, "v3")
        try:
            result = scorer.predict(json.loads((ROOT / "tests/sample.json").read_text()))
            if result["model_version"] != "v3" or not 0 <= result["probability"] <= 1:
                raise ValueError("Invalid prediction")
        finally:
            scorer.engine.close()
    print("Restored candidate:", release["release"], result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--release", help="Check only this candidate")
    args = parser.parse_args()
    releases = sorted((HOME / "outbox").glob("*.json"))
    if args.release:
        releases = [path for path in releases if path.stem == args.release]
    if not releases:
        raise SystemExit("No prepared releases")
    for path in releases:
        restore(path)
