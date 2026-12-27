import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pandas as pd
import yaml
from filelock import FileLock
from sklearn.model_selection import GroupShuffleSplit

from src.features import FEATURES, LABEL, RAW, ROOT, load_params
from src.prepare_data import prepare

HOME = Path(os.getenv("RETRAIN_HOME", ROOT / "artifacts/retraining")).resolve()
STORE = os.getenv("DVC_REMOTE_URL", str(ROOT.parent / "credit-card-dvc-store"))
CONFIG = yaml.safe_load((ROOT / "retrain.yaml").read_text())
BASE = yaml.safe_load(Path(str(RAW) + ".dvc").read_text())["outs"][0]["md5"]
STAGES = ("train_nn", "export_onnx", "quantize_onnx", "validate_onnx", "check_candidate")


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix("." + uuid4().hex + ".tmp")
    temp.write_text(json.dumps(data, indent=2, allow_nan=False))
    temp.replace(path)


def read(path):
    return json.loads(path.read_text())


def version(value):
    if not re.fullmatch("[a-f0-9]{32}", value):
        raise ValueError("Expected a DVC file digest")
    return value


def latest_version():
    latest = HOME / "latest.json"
    return version(read(latest)["md5"]) if latest.exists() else BASE


def shifted_reserve(frame):
    # Один и тот же учебный сдвиг для мониторинга и обучения по данным из DVC.
    return frame.assign(AGE=frame.AGE + 25, LIMIT_BAL=frame.LIMIT_BAL * 3)


def window_hash(frame):
    # Одинаковое представление чисел в обоих окружениях pandas.
    values = frame[[*FEATURES, "target"]].to_numpy(dtype="<f8")
    return hashlib.sha256(values.tobytes()).hexdigest()


def queue_drift(digest, signal):
    prefix = "shifted" if signal["shifted"] else "observed"
    name = f"{prefix}-{version(signal['window'])}.json"
    pending = HOME / "inbox/drift" / name
    done = HOME / "processed/drift" / name
    if pending.exists() or done.exists():
        return "duplicate"
    write(pending, {"cause": "drift", "md5": version(digest), "evidently": signal})
    return "queued"


def enqueue(cause, digest):
    event = {"cause": cause, "md5": version(digest)}
    if cause == "data":
        write(HOME / "latest.json", event)
    write(HOME / "inbox" / cause / f"{digest}.json", event)
    print("Queued:", event)


def dvc(job, *args):
    subprocess.run([sys.executable, "-m", "dvc", *args], cwd=job, check=True)


def fetch(job, digest):
    # Получаем только нужную версию данных, старое разбиение и действующую модель.
    lock = yaml.safe_load((ROOT / "dvc.lock").read_text())["stages"]
    pointers = [{"hash": "md5", "md5": digest, "path": "window.csv"},
                dict(lock["prepare"]["outs"][0], path="historical"),
                dict(lock["train"]["outs"][0], path="artifacts/model")]
    if not (job / ".dvc/config").exists():
        dvc(job, "init", "--no-scm")
    (job / "input.dvc").write_text(yaml.safe_dump({"outs": pointers}))
    dvc(job, "remote", "add", "--local", "-f", "-d", "source", STORE)
    if STORE.startswith("s3://"):
        dvc(job, "remote", "modify", "--local", "source", "endpointurl", os.environ["DVC_ENDPOINT_URL"])
    dvc(job, "pull", "input.dvc")
    with (job / "window.csv").open("rb") as stream:
        if hashlib.file_digest(stream, "md5").hexdigest() != digest:
            raise RuntimeError("DVC version mismatch")


def validate_window(raw):
    if not raw.columns.is_unique or set(raw.columns) - {LABEL} != {"ID", *FEATURES}:
        raise ValueError("Invalid input schema")
    if raw.empty:
        raise ValueError("Empty window")
    if LABEL not in raw or raw[LABEL].isna().any():
        return None
    return prepare(raw)


def prepare_window(job, digest, signal=None):
    fresh = validate_window(pd.read_csv(job / "window.csv"))
    if fresh is None:
        return "missing_labels"
    parts = {}
    for name in ("train", "validation", "test", "reserve"):
        parts[name] = pd.read_csv(job / f"historical/{name}.csv")

    # В учебном прогоне имитируем поступление ранее отложенного резерва.
    if digest == BASE:
        fresh = fresh[fresh.ID.isin(parts["reserve"].ID)]
        prior = pd.concat([parts[k] for k in ("train", "validation", "test")])
    else:
        prior = pd.concat(parts.values())

    if signal:
        if signal["shifted"]:
            if digest != BASE:
                raise ValueError("Only the UCI reserve can be shifted")
            fresh = shifted_reserve(fresh)
        if window_hash(fresh) != signal["sha256"]:
            raise ValueError("Evidently window differs from DVC data")

    # Исключаем и знакомые ID, и те же заявки, записанные под другими ID.
    fresh = fresh[~fresh["ID"].isin(prior["ID"])]
    known = prior[FEATURES].drop_duplicates()
    merged = fresh.merge(known, on=FEATURES, how="left", indicator=True)
    fresh = merged.loc[merged["_merge"] == "left_only", fresh.columns].reset_index(drop=True)
    if len(fresh) < CONFIG["min_control"] * 2:
        return "insufficient_new_rows"
    groups = fresh.groupby(FEATURES).ngroup()
    if groups.nunique() < 2:
        return "insufficient_distinct_rows"
    # Одинаковые заявки целиком попадают либо в дообучение, либо в контроль.
    split = GroupShuffleSplit(n_splits=1, test_size=0.5, random_state=load_params()["seed"])
    update, control = next(split.split(fresh, groups=groups))
    test = fresh.iloc[control]
    if len(test) < CONFIG["min_control"] or test.target.nunique() != 2:
        return "insufficient_control"
    train = pd.concat([parts["train"], fresh.iloc[update]], ignore_index=True)
    folder = job / "artifacts/prepared"
    folder.mkdir(exist_ok=True, parents=True)
    for name, part in {"train": train, "validation": parts["validation"], "test": test}.items():
        part.to_csv(folder / f"{name}.csv", index=False, lineterminator="\n")
    return None


def reasons(report, limits):
    metrics, base = report["candidate"], report["current"]
    min_auc = max(limits["min_auc"], base["roc_auc"] - limits["max_auc_loss"])
    min_recall = max(limits["min_recall"], base["recall"] - limits["max_recall_loss"])
    checks = {
        "control": report["n"] >= limits["min_control"],
        "auc": metrics["roc_auc"] >= min_auc,
        "recall": metrics["recall"] >= min_recall,
        "latency": report["p95_ms"] <= limits["max_p95_ms"],
        "size": report["bytes"] <= limits["max_bytes"],
        "onnx": report["onnx_ok"], "api": report["api_ok"],
    }
    return [name for name, passed in checks.items() if not passed]


def publish(job, key, report):
    bundle = job / "bundle"
    for folder in ("v3", "onnx_fp32", "onnx_int8", "validation_onnx"):
        shutil.copytree(job / "artifacts" / folder, bundle / folder, dirs_exist_ok=True)
    dvc(job, "remote", "add", "--local", "-f", "candidates", str(HOME / "store"))
    dvc(job, "add", "bundle")
    dvc(job, "push", "-r", "candidates", "bundle.dvc")
    pointer = yaml.safe_load((job / "bundle.dvc").read_text())
    manifest = read(bundle / "validation_onnx/manifest.json")
    write(HOME / "outbox" / f"{key}.json", {"release": key, "dvc": pointer,
          "manifest": manifest, "evaluation": report, "source": read(job / "source.json")})


def execute(job, digest):
    if not (job / "prepared").exists():
        fetch(job, digest)
        try:
            reason = prepare_window(job, digest, read(job / "source.json").get("evidently"))
        except ValueError as exc:
            return {"status": "rejected", "reason": str(exc)}
        if reason:
            return {"status": "waiting", "reason": reason}
        for folder in ("src", "app"):
            shutil.copytree(ROOT / folder, job / folder, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("params.yaml", "retrain.yaml"):
            shutil.copyfile(ROOT / name, job / name)
        (job / "prepared").touch()

    # При повторе после ошибки продолжаем с первой незавершённой операции.
    for stage in STAGES:
        done = job / f"{stage}.done"
        if not done.exists():
            subprocess.run([sys.executable, "-m", f"src.{stage}"], check=True, cwd=job)
            done.touch()
    report = read(job / "evaluation.json")
    rejected = reasons(report, CONFIG)
    if rejected:
        return {"status": "rejected", "reason": rejected, "report": report}
    publish(job, job.name, report)
    return {"status": "prepared", "report": report}


def run(cause, digest, signal=None):
    # Разные причины для одного снимка не должны создать два выпуска.
    identity = hashlib.sha256(version(digest).encode())
    if signal and signal["shifted"]:
        # Плановый запуск по исходному резерву и учебный сдвиг — разные выборки.
        if cause != "drift" or digest != BASE:
            raise ValueError("Unexpected drift simulation")
        identity.update(signal["sha256"].encode())
    identity.update(os.getenv("SOURCE_SHA", "local").encode())
    for path in [ROOT / "params.yaml", ROOT / "retrain.yaml", ROOT / "dvc.lock",
                 ROOT / "requirements.txt",
                 *sorted(ROOT.glob("src/*.py")), *sorted(ROOT.glob("app/*.py"))]:
        identity.update(path.read_bytes())
    key = identity.hexdigest()[:24]
    job = HOME / "jobs" / key
    job.mkdir(parents=True, exist_ok=True)
    with FileLock(str(job / "run.lock"), timeout=900):
        result = job / "result.json"
        if result.exists():
            if read(result)["status"] == "prepared" and os.getenv("DELIVERY_REPOSITORY"):
                from src.release import notify
                notify(job, read(HOME / "outbox" / f"{key}.json"))
            return {"status": "duplicate", "key": key, "previous": read(result)["status"]}
        source = {"md5": digest, "cause": cause, "simulation": digest == BASE,
                  "sha": os.getenv("SOURCE_SHA", "local"),
                  "trainer": os.getenv("TRAINER_IMAGE", "local"), "limits": CONFIG}
        if signal:
            source["evidently"] = signal
        write(job / "source.json", source)
        outcome = execute(job, digest)
        write(result, dict(outcome, key=key))
        if outcome["status"] == "prepared" and os.getenv("DELIVERY_REPOSITORY"):
            from src.release import notify
            notify(job, read(HOME / "outbox" / f"{key}.json"))
        return read(result)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("cause", choices=["schedule", "data", "drift"])
    parser.add_argument("--enqueue", action="store_true")
    parser.add_argument("--snapshot", type=Path, help="DVC pointer for an uploaded labelled CSV")
    parser.add_argument("--consume", action="store_true")
    args = parser.parse_args()
    digest = latest_version()
    if args.snapshot:
        digest = yaml.safe_load(args.snapshot.read_text())["outs"][0]["md5"]
    if args.enqueue:
        if args.cause == "schedule":
            parser.error("Use data or drift to queue an event")
        enqueue(args.cause, digest)
    elif args.consume:
        for path in sorted((HOME / "inbox" / args.cause).glob("*.json")):
            event = read(path)
            signal = event.get("evidently")
            outcome = run(args.cause, event["md5"], signal)
            if signal:
                outcome["evidently"] = signal
                outcome["run_id"] = os.getenv("AIRFLOW_CTX_DAG_RUN_ID")
            write(HOME / "processed" / args.cause / path.name, outcome)
            path.unlink(missing_ok=True)
            print(args.cause, outcome)
    else:
        print(args.cause, run(args.cause, digest))


if __name__ == "__main__":
    main()
