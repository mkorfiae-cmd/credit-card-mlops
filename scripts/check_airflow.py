"""Проверка учебного прогона внутри контейнера Airflow."""
import argparse
import json
import os
import re
import subprocess
from pathlib import Path
from urllib.request import urlopen

from airflow.models import DagBag, TaskInstance
from airflow.utils.session import create_session

HOME = Path("/service/artifacts/retraining")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def scheduled_tasks(drift_run=None):
    # Пропуск пустой очереди не считается проверкой обработки события.
    bag = DagBag(include_examples=False)
    if bag.import_errors:
        raise RuntimeError(bag.import_errors)
    tasks = {}
    with create_session() as session:
        for cause in ("schedule", "data", "drift"):
            dag_id = "credit_retrain_" + cause
            if dag_id not in bag.dags:
                raise RuntimeError(f"Missing DAG: {dag_id}")
            tasks_query = (session.query(TaskInstance)
                           .filter_by(dag_id=dag_id, task_id="evaluate_candidate", state="success")
                           .filter(TaskInstance.run_id.startswith("scheduled__")))
            if cause == "drift" and drift_run:
                tasks_query = tasks_query.filter_by(run_id=drift_run)
            task = tasks_query.order_by(TaskInstance.end_date.desc()).first()
            if not task:
                raise RuntimeError(f"No successful scheduled task: {dag_id}")
            tasks[cause] = {"run_id": task.run_id, "start": task.start_date.isoformat(),
                            "end": task.end_date.isoformat()}
    return tasks


def check_signal(window):
    # Связываем конкретный отчёт Evidently с запуском планировщика и комплектом DVC.
    if not re.fullmatch("[0-9a-f]{32}", window):
        raise ValueError("Invalid replay window")
    name = f"shifted-{window}.json"
    if (HOME / "inbox/drift" / name).exists():
        raise RuntimeError("Waiting for the drift DAG")
    result = read(HOME / "processed/drift" / name)
    signal = result["evidently"]
    if not result.get("run_id") or signal["window"] != window or not signal["shifted"]:
        raise RuntimeError("Missing scheduled Evidently event")
    if result.get("previous", result["status"]) != "prepared":
        raise RuntimeError(result)
    release = read(HOME / "outbox" / (result["key"] + ".json"))
    source = release["source"]
    if (source["cause"] != "drift" or not source["simulation"]
            or source["evidently"]["sha256"] != signal["sha256"]
            or signal["threshold"] != source["limits"]["drift_share"]
            or signal["share"] < signal["threshold"]
            or source["sha"] != os.getenv("SOURCE_SHA", "local")):
        raise RuntimeError("Wrong drift candidate")
    restore(result["key"])
    return {"signal": signal, "release": result["key"], "status": result["status"],
            "evaluation": release["evaluation"], "run_id": result["run_id"]}


def restore(key):
    subprocess.run(["/opt/venv/bin/python", "scripts/check_retraining.py", "--release", key],
                   cwd="/service", check=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--window", help="Check the automatically detected UCI shift")
    args = parser.parse_args()
    with urlopen("http://127.0.0.1:8080/health", timeout=10) as response:
        health = json.load(response)
    for service in ("scheduler", "metadatabase"):
        if health[service]["status"] != "healthy":
            raise RuntimeError(f"Unhealthy: {service}")

    # Для одного снимка данных обе очереди должны указывать на одного кандидата.
    drift = check_signal(args.window) if args.window else None
    tasks = scheduled_tasks(drift["run_id"] if drift else None)
    digest = read(HOME / "latest.json")["md5"]
    keys = set()
    for cause in (("data",) if drift else ("data", "drift")):
        event = HOME / "processed" / cause / f"{digest}.json"
        result = read(event)
        if result.get("previous", result["status"]) != "prepared":
            raise RuntimeError(result)
        if (HOME / "inbox" / cause / event.name).exists():
            raise RuntimeError(f"Pending event: {cause}")
        keys.add(result["key"])
        tasks[cause]["result"] = result["status"]
    if len(keys) != 1:
        raise RuntimeError("Two releases for one snapshot")
    key = keys.pop()
    release = read(HOME / "outbox" / f"{key}.json")
    source = release["source"]
    if source["md5"] != digest or source["sha"] != os.getenv("SOURCE_SHA", "local"):
        raise RuntimeError("Different snapshot or code revision")

    # Модель проверяем из отдельного окружения обучения без кэша исходной задачи.
    restore(key)
    report = {"tasks": tasks, "source": source, "release": key, "evaluation": release["evaluation"]}
    if drift:
        if key == drift["release"]:
            raise RuntimeError("Shifted and normal samples must have distinct candidates")
        report["drift"] = drift
        tasks["drift"]["result"] = drift["status"]
        print("Evidently -> Airflow -> DVC:", drift["release"])
    (HOME / "airflow-check.json").write_text(json.dumps(report, indent=2))
    print("Airflow checks passed:", key)


if __name__ == "__main__":
    main()
