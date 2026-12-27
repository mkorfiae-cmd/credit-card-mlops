"""Проверка сохранённого прогона и сравнение двух запусков без переобучения."""
import argparse
import csv
import hashlib
import json
from pathlib import Path
import xml.etree.ElementTree as ET


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def tests(path):
    suite = ET.parse(path).find("testsuite")
    require(suite is not None, f"Нет результатов pytest в {path}")
    count = int(suite.attrib["tests"])
    require(count > 0 and count == len(suite.findall("testcase")), f"Неполный отчёт {path}")
    for key in ("errors", "failures", "skipped"):
        require(int(suite.attrib[key]) == 0, f"{key} в {path}")
    return count


def check_csv(path, rows, create):
    # При повторной проверке нельзя перезаписывать отсутствующий или изменённый отчёт.
    if not create:
        require(path.is_file(), f"Нет отчёта {path}")
        with path.open(newline="", encoding="utf-8-sig") as file:
            expected = [{key: str(value) for key, value in row.items()} for row in rows]
            require(list(csv.DictReader(file)) == expected, f"Изменён отчёт {path}")
        return
    with path.open("x", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


def check_resources(folder):
    # Для фиксированного числа реплик каждый замер должен покрывать все pod.
    for label, count in (("pods_1", 1), ("pods_2", 2), ("hpa", None)):
        with (folder / f"{label}_resources.csv").open(encoding="utf-8-sig") as file:
            samples = list(csv.DictReader(file))
        require(samples, f"Нет замеров ресурсов {label}")
        pods = {}
        for row in samples:
            require(all(row.get(field) not in (None, "", "<unknown>")
                        for field in ("time", "pod", "cpu", "memory")), f"Неполный замер {label}")
            pods.setdefault(row["time"], set()).add(row["pod"])
        if count is not None:
            require(all(len(names) == count for names in pods.values()), f"Число pod в {label}")
        else:
            require(max(int(row["ready"]) for row in samples) >= 2, "Нет подтверждения роста HPA")


def load_tests(results, full, create=False):
    labels = ["local_api_pd01", "local_api_v3", "local_api_v3-int8"]
    if full:
        check_resources(results / "artifacts/load")
        labels += ["pods_1", "pods_2", "rolling", "hpa"]
    rows = []
    for label in labels:
        path = results / "artifacts/load" / f"{label}_stats.csv"
        with path.open(encoding="utf-8-sig") as file:
            stats = {row["Name"]: row for row in csv.DictReader(file)}
        post = stats["/predict"]
        require(int(post["Request Count"]) > 0 and int(post["Failure Count"]) == 0
                and int(stats["Aggregated"]["Failure Count"]) == 0, f"Ошибка нагрузки {label}")
        rows.append(dict(series=label, requests=int(post["Request Count"]),
                         rps=float(post["Requests/s"]), p95_ms=float(post["95%"]),
                         p99_ms=float(post["99%"])))
    check_csv(results / "load.csv", rows, create)
    return len(rows)


def incidents(results, create=False):
    rows = []
    for alert in ("ScoringUnavailable", "ScoringModelLoadFailed", "ScoringErrors"):
        event = read(results / "artifacts/load" / f"{alert}.json")
        begin, end = event["firing"], event["resolved"]
        if alert == "ScoringErrors":
            require(event["requests"]["503"] > 0, "Нет ошибок HTTP 503")
            probe = event["main_probe"]
        else:
            probe = event["probe"]
        require(begin["alert"] == end["alert"] == alert and begin["state"] == "firing"
                and end["state"] == "resolved" and begin["start"] == end["start"]
                and probe[0] == 200 and probe[2] == "pd01", f"Сбой восстановления {alert}")
        rows.append(dict(alert=alert, start=begin["start"], end=end["end"], http=200, version=probe[2]))
    check_csv(results / "incidents.csv", rows, create)
    return len(rows)


def verify(run, create=False):
    meta = read(run / "run.json")
    require(meta["mode"] in ("A", "B") and meta["scope"] in ("core", "full"), "Неизвестный режим")
    if not create:
        require(meta["status"] == "passed", f"Незавершённый запуск {run}")
    full = meta["scope"] == "full"
    results = run / "results"
    artifacts = results / "artifacts"
    count = tests(results / "pytest.xml")
    for name in ("packages-05.txt", "packages-monitor.txt", "dvc.retrained.lock"):
        require((results / name).stat().st_size, f"Пустой файл {name}")
    onnx = read(artifacts / "validation_onnx/manifest.json")
    require(0 <= onnx["max_abs_error"] <= 1e-5 and onnx["int8_accepted"], "Ошибка ONNX")
    cpu = read(artifacts / "benchmark_cpu.json")["results"]
    require({(row["engine"], row["batch"]) for row in cpu}
            == {(engine, batch) for engine in ("torch", "fp32", "int8") for batch in (1, 32)},
            "Неполный CPU benchmark")

    # Проверяем все четыре разбиения и связь окна с текущим снимком DVC.
    splits = {}
    for part, size in (("train", 18902), ("validation", 4049), ("test", 4046), ("reserve", 3003)):
        path = artifacts / f"prepared/{part}.csv"
        with path.open(encoding="utf-8-sig") as file:
            require(sum(1 for _ in csv.DictReader(file)) == size, f"Размер {part}")
        splits[part] = hashlib.sha256(path.read_bytes()).hexdigest()
    monitoring = artifacts / "monitoring"
    window = (monitoring / "latest").read_text().strip()
    require(len(window) == 32 and all(c in "0123456789abcdef" for c in window), "ID окна")
    folder = monitoring / window
    replay = read(folder / "replay.json")
    groups = replay["groups"]
    require(replay["md5"] == meta["data"] and replay["coverage"] == 1
            and groups["A"]["n"] + groups["B"]["n"] == 3003
            and groups["A"]["errors"] == groups["B"]["errors"] == 0, "Ошибка A/B")
    for name in ("observed.html", "shifted.html", "concept.html", "ab.csv"):
        require((folder / name).stat().st_size > 0, name)
    observed = read(results / "observed-report.json")
    require(observed["observed"]["status"] == "measured"
            and observed["retraining"]["decision"] == "stable", "Проверьте исходное окно")
    event = read(folder / "report.json")["retraining"]
    signal = event["evidently"]
    require(event["decision"] == "queued" and event["md5"] == meta["data"] and signal["shifted"]
            and signal["window"] == window and signal["share"] >= signal["threshold"], "Нет сдвига")
    manual = run / "manual"
    data = read(manual / "processed/data" / (meta["data"] + ".json"))
    repeat = read(manual / "processed/drift" / (meta["data"] + ".json"))
    require(data["status"] == "prepared" and repeat["status"] == "duplicate"
            and data["key"] == repeat["key"], "Нет дедупликации")
    home = artifacts / "retraining" if full else manual
    drift = read(home / "processed/drift" / f"shifted-{window}.json")
    release = read(home / "outbox" / (drift["key"] + ".json"))
    require(drift["status"] == "prepared" and drift["evidently"] == signal
            and release["source"]["evidently"] == signal and release["source"]["simulation"]
            and release["source"]["sha"] == meta["sha"] and release["source"]["md5"] == meta["data"]
            and release["release"] == drift["key"], "Несовпадение кандидата DVC")
    original = data["key"]
    if full:
        air = read(home / "airflow-check.json")
        original = air["release"]
        require(air["drift"]["signal"] == signal and air["drift"]["release"] == drift["key"]
                and air["drift"]["run_id"] == air["tasks"]["drift"]["run_id"] == drift["run_id"]
                and all(air["tasks"][c]["run_id"].startswith("scheduled__")
                        for c in ("schedule", "data", "drift")), "Нет нужного запуска DAG")
        require(count == tests(results / "pytest-redis.xml"), "Отличаются наборы тестов")
        require(read(results / "grafana-check.json")["loki_matches"] > 0, "Нет записей Loki")
        require(read(results / "prediction.json")["model_version"] == "v3", "Версия API")
        scan = read(results / "trivy.json")
        require(scan.get("SchemaVersion") and not scan.get("Error"), "Некорректный отчёт Trivy")
        for item in scan.get("Results", []):
            for field in ("Secrets", "Vulnerabilities", "Misconfigurations"):
                require(not any(f["Severity"] in ("HIGH", "CRITICAL") and f.get("Status") != "PASS"
                                for f in item.get(field, [])), f"Trivy: {field}")
        require(not any(d.get("vulns") for d in read(results / "pip-audit.json")["dependencies"]),
                "Обнаружены проблемы pip-audit")
    require(original != drift["key"], "Одинаковые выпуски на разных данных")
    return dict(mode=meta["mode"], scope=meta["scope"], sha=meta["sha"], data=meta["data"],
                splits=splits, tests=count, coverage=replay["coverage"], window=window,
                pd01=read(artifacts / "model/pd01.json")["test"], v3=read(artifacts / "v3/model.json")["test"],
                onnx_error=onnx["max_abs_error"], int8=onnx["int8_accepted"],
                series=load_tests(results, full, create), incidents=incidents(results, create) if full else 0,
                release=original, drift_release=drift["key"], drift_share=signal["share"],
                drift_run=drift["run_id"])


def checked_summary(run):
    summary = verify(run)
    require(summary == read(run / "results/summary.json"), f"Итоги изменились: {run}")
    print("Отчёты проверены:", run)
    return summary


def compare(first, second):
    a, b = checked_summary(first), checked_summary(second)
    require(a["mode"] == "A" and b["mode"] == "B", "Нужны A и B в этом порядке")
    for key in ("scope", "sha", "data", "splits", "tests", "series", "incidents"):
        require(a[key] == b[key], f"Различается {key}")
    for model in ("pd01", "v3"):
        print(model, "ROC-AUC A / B:", a[model]["roc_auc"], b[model]["roc_auc"])
    print("Состав проверок, код и разбиения совпадают. Сравните метрики и load.csv.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("run", type=Path)
    parser.add_argument("second", type=Path, nargs="?")
    args = parser.parse_args()
    if args.second:
        compare(args.run, args.second)
    else:
        checked_summary(args.run)
