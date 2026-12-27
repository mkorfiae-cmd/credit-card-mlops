"""Очистка и проверки сценариев без запуска пользовательского стенда."""
import json
from contextlib import nullcontext
from pathlib import Path
import sys
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import local_cycle as cycle
import verify_results as verify
import check_stack as stack


def test_archive_keeps_inputs(tmp_path, monkeypatch):
    root = tmp_path / "demo"
    before = tmp_path / "before"
    before.mkdir()
    keep = [".git/config", ".env", ".dvc/cache/value", "data/raw/input.csv", "reports/benchmark.md"]
    old = ["artifacts/model/x", "out/report.json", ".venv-05/pyvenv.cfg", "src/__pycache__/x.pyc"]
    for name in keep + old:
        item = root / name
        item.parent.mkdir(parents=True, exist_ok=True)
        item.write_text("demo")
    monkeypatch.setattr(cycle, "git", lambda *args: "")
    items = cycle.plan(root)
    assert all((root / name).is_file() for name in keep + old)
    cycle.archive(root, items, before)
    assert all((root / name).is_file() for name in keep)
    assert all((before / name).read_text() == "demo" and not (root / name).exists() for name in old)


def test_archive_rolls_back_on_collision(tmp_path):
    root = tmp_path / "demo"
    before = tmp_path / "before"
    for folder in (root / "out", root / "logs", before / "logs"):
        folder.mkdir(parents=True)
    with pytest.raises(FileExistsError):
        cycle.archive(root, [root / "out", root / "logs"], before)
    assert (root / "out").is_dir() and (root / "logs").is_dir()
    assert not (before / "out").exists()


def test_refuse_tracked_and_unknown_files(tmp_path, monkeypatch):
    monkeypatch.setattr(cycle, "git", lambda *args: "artifacts/keep")
    with pytest.raises(ValueError):
        cycle.plan(tmp_path)
    with pytest.raises(ValueError):
        cycle.archive(tmp_path, [tmp_path / ".git"], tmp_path / "before")


def test_publication_checks_tracked_names_only(tmp_path):
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".env").write_text("local")
    (tmp_path / "input.csv.dvc").touch()
    subprocess.run(["git", "add", "input.csv.dvc"], cwd=tmp_path, check=True)
    cycle.check_publication_files(tmp_path)
    subprocess.run(["git", "add", "-f", ".env"], cwd=tmp_path, check=True)
    with pytest.raises(ValueError, match=r"\.env"):
        cycle.check_publication_files(tmp_path)


def test_resources_require_complete_samples_and_hpa_growth(tmp_path):
    header = "time,pod,cpu,memory"
    first = "\n1,backend-a,100m,150Mi"
    second = "\n1,backend-b,50m,145Mi"
    (tmp_path / "pods_1_resources.csv").write_text(header + first)
    two = tmp_path / "pods_2_resources.csv"
    two.write_text(header + first + second)
    hpa = tmp_path / "hpa_resources.csv"
    hpa.write_text(header + ",ready" + first + ",1")
    with pytest.raises(ValueError, match="HPA"):
        verify.check_resources(tmp_path)
    hpa.write_text(header + ",ready" + first + ",2")
    verify.check_resources(tmp_path)
    two.write_text(header + first)
    with pytest.raises(ValueError, match="pods_2"):
        verify.check_resources(tmp_path)
    two.write_text(header)
    with pytest.raises(ValueError, match="Нет замеров"):
        verify.check_resources(tmp_path)


def test_report_rejects_skipped_tests(tmp_path):
    path = tmp_path / "pytest.xml"
    xml = '<testsuites><testsuite tests="1" failures="0" errors="0" skipped="{}"><testcase/></testsuite></testsuites>'
    path.write_text(xml.format(0))
    assert verify.tests(path) == 1
    path.write_text(xml.format(1))
    with pytest.raises(ValueError):
        verify.tests(path)


def test_load_rejects_errors(tmp_path):
    load = tmp_path / "artifacts/load"
    load.mkdir(parents=True)
    stats = "Name,Request Count,Failure Count,Requests/s,95%,99%\n/predict,8,0,1.5,90,120\nAggregated,12,{},2,120,150\n"
    for version in ("pd01", "v3", "v3-int8"):
        path = load / f"local_api_{version}_stats.csv"
        path.write_text(stats.format(0))
    assert verify.load_tests(tmp_path, False, create=True) == 3
    assert verify.load_tests(tmp_path, False) == 3
    path.write_text(stats.format(1))
    with pytest.raises(ValueError):
        verify.load_tests(tmp_path, False)


def test_missing_or_changed_report_is_not_recreated(tmp_path):
    path = tmp_path / "load.csv"
    rows = [{"requests": 12}]
    with pytest.raises(ValueError, match="Нет отчёта"):
        verify.check_csv(path, rows, False)
    assert not path.exists()
    path.write_text("requests\n0\n")
    with pytest.raises(ValueError, match="Изменён отчёт"):
        verify.check_csv(path, rows, False)
    assert path.read_text() == "requests\n0\n"


def test_failed_run_cannot_pass_verification(tmp_path):
    cycle.save(tmp_path / "run.json", dict(mode="A", scope="core", status="failed"))
    with pytest.raises(ValueError, match="Незавершённый"):
        verify.checked_summary(tmp_path)


def test_dvc_changes_stop_cycle_even_on_exit_zero(tmp_path):
    def status(*args, output):
        assert args[-2:] == ("status", "--json")
        output.write(b'{"train": "changed"}')

    job = SimpleNamespace(py="python", results=tmp_path, cmd=status)
    with pytest.raises(ValueError, match="DVC"):
        cycle.Cycle.check_dvc(job, "trained")
    assert verify.read(tmp_path / "dvc-trained.json") == {"train": "changed"}


def test_full_requires_permission_before_start(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "prefix", sys.base_prefix)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    (tmp_path / "files/md5").mkdir(parents=True)
    args = SimpleNamespace(command="run", scope="full", allow_incidents=False)
    with pytest.raises(ValueError, match="AllowIncidents"):
        cycle.preflight(args, tmp_path)


def test_compose_stops_on_failed_readiness(tmp_path, monkeypatch):
    calls = []
    job = SimpleNamespace(project="test", root=cycle.SOURCE, results=tmp_path, stage=lambda name: None,
                          cmd=lambda *args, **kwargs: calls.append(args))
    monkeypatch.setattr(stack, "get", lambda url: {"status": "alive"})
    with pytest.raises(ValueError, match="Backend"):
        stack.containers(job)
    assert calls[0][:5] == ("docker", "compose", "-p", "cc-web-test", "up")
    assert calls[-1] == ("docker", "compose", "-p", "cc-web-test", "down")


def test_dashboard_uses_current_request(tmp_path, monkeypatch):
    # Воспроизводим ответы API для настоящих запросов из monitoring/scoring.json.
    config = verify.read(cycle.SOURCE / "monitoring/scoring.json")
    job = SimpleNamespace(root=cycle.SOURCE, results=tmp_path)
    monkeypatch.setattr(stack, "tunnel", lambda *args: nullcontext("http://test"))
    monkeypatch.setattr(stack.time, "sleep", lambda delay: None)
    monkeypatch.setattr(stack, "wait", lambda check, *args: verify.require(check(), "Нет данных"))
    log_entry = "request-42"

    def request(url, data=None, grafana=False):
        if data == b"{}":
            raise HTTPError(url, 422, "validation", {}, None)
        if not grafana:
            return b'{"model_version":"pd01"}', {"X-Request-ID": "request-42"}
        if "dashboards/uid" in url:
            return json.dumps({"dashboard": config}), {}
        assert "%24namespace" not in url
        if "scoring-loki" in url:
            assert "request-42" in url
            row = {"values": [["123", log_entry]]}
        else:
            row = {"value": [123, "1"]}
        return json.dumps({"data": {"result": [row]}}), {}

    monkeypatch.setattr(stack, "request", request)
    stack.dashboard(job)
    report = verify.read(tmp_path / "grafana-check.json")
    assert len(report["series_counts"]) == 11 and report["loki_matches"] == 1
    log_entry = "old request"
    with pytest.raises(ValueError, match="Нет данных"):
        stack.dashboard(job)


def test_airflow_only_queues_data_manually(tmp_path, monkeypatch):
    window = "a" * 32
    tag = "b" * 32
    home = tmp_path / "artifacts/retraining"
    output = tmp_path / "artifacts/monitoring" / window
    output.mkdir(parents=True)
    calls = []

    def command(*args):
        calls.append(args)
        if "--simulate-drift" in args:
            cycle.save(output / "report.json", {"retraining": {"decision": "queued"}})
            for name in (f"data/{tag}", f"drift/shifted-{window}"):
                path = home / "processed" / (name + ".json")
                path.parent.mkdir(parents=True)
                path.touch()
        if "scripts/check_airflow.py" in args:
            assert args[-2:] == ("--window", window)
            cycle.save(home / "airflow-check.json", {"release": "first", "drift": {"release": "second"}})

    monkeypatch.setattr(stack, "get", lambda url: {key: {"status": "healthy"}
                                                  for key in ("metadatabase", "scheduler")})
    job = SimpleNamespace(project="test", root=tmp_path, results=tmp_path, info={"data": tag},
                          stage=lambda name: None, cmd=command, py="python", monitor="monitor")
    stack.airflow(job, window)
    assert [cmd[-2] for cmd in calls if "--enqueue" in cmd] == ["data"]
    assert [cmd[-1] for cmd in calls if "--release" in cmd] == ["first", "second"]
    assert calls[-1][-1] == "down"
