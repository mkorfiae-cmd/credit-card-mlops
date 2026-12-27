import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml
from fastapi.testclient import TestClient

from app.api import app
from scripts import check_k8s


def test_load_targets(monkeypatch):
    # У прямого API нет префикса, а через frontend обе операции идут под /api.
    start = Mock()
    monkeypatch.setattr(subprocess, "Popen", start)
    check_k8s.load("local_api", 30)
    check_k8s.ingress_load("pods_1", 60)
    urls = []
    for call in start.call_args_list:
        command = call.args[0]
        urls.append(command[command.index("-H") + 1])
    assert urls == [check_k8s.HOST, check_k8s.HOST + "/api"]


def test_hpa_requires_idle_single_replica(monkeypatch):
    cpu = {"resource": {"name": "cpu", "current": {"averageUtilization": 90}}}
    metric = {"resource": {"name": "cpu", "target": {"averageUtilization": 65}}}
    hpa = {"spec": {"metrics": [metric]},
           "status": {"currentReplicas": 1, "desiredReplicas": 1, "currentMetrics": []}}
    deployment = {"spec": {"replicas": 1}, "status": {"replicas": 1, "readyReplicas": 1}}
    monkeypatch.setattr(check_k8s, "kubectl", lambda cmd, name, *args:
                        json.dumps(hpa if name == "hpa/backend" else deployment))
    assert not check_k8s.hpa_idle()
    hpa["status"]["currentMetrics"] = [cpu]
    assert not check_k8s.hpa_idle()
    cpu["resource"]["current"]["averageUtilization"] = 5
    assert check_k8s.hpa_idle()
    deployment["spec"]["replicas"] = 2
    assert not check_k8s.hpa_idle()


def backend_pods(*names):
    return json.dumps({"items": [
        {"metadata": {"name": name}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}}
        for name in names
    ]})


def test_metrics_wait_for_current_backend_pods(monkeypatch):
    pods = json.loads(backend_pods("old", "new", "pending"))
    pods["items"][0]["metadata"]["deletionTimestamp"] = "2026-12-26T14:14:22Z"
    pods["items"][2]["status"]["conditions"][0]["status"] = "False"
    current = json.dumps(pods)
    monkeypatch.setattr(check_k8s, "kubectl", Mock(side_effect=[
        current, "old 13m 153Mi",
        current, "old 13m 153Mi\nnew 2m 150Mi\npending 1m 120Mi",
        backend_pods("new", "second"), "old 13m 153Mi\nnew 2m 150Mi",
        backend_pods("new", "second"), "new 2m 150Mi\nsecond 3m 155Mi",
    ]))
    assert check_k8s.backend_metrics(1) == []
    assert check_k8s.backend_metrics(1) == [["new", "2m", "150Mi"]]
    assert check_k8s.backend_metrics(2) == []
    assert len(check_k8s.backend_metrics(2)) == 2


def test_sampling_recovers_from_missing_metrics(tmp_path, monkeypatch, capsys):
    process = Mock()
    process.poll.side_effect = [None, None, None, 0, 0]
    error = subprocess.CalledProcessError(1, ["kubectl", "top"], stderr="metrics not available")
    monkeypatch.setattr(check_k8s, "OUT", tmp_path)
    monkeypatch.setattr(check_k8s, "backend_metrics", Mock(side_effect=[error, [], [["new", "2m", "150Mi"]]]))
    monkeypatch.setattr(check_k8s.time, "sleep", lambda seconds: None)
    finish = Mock()
    monkeypatch.setattr(check_k8s, "finish", finish)
    check_k8s.sample_resources(process, "pods_1", 1)
    assert "metrics not available" in capsys.readouterr().out
    assert (tmp_path / "pods_1_resources.csv").read_text().splitlines()[1].endswith(",new,2m,150Mi")
    finish.assert_called_once_with(process, "pods_1")
    process.terminate.assert_not_called()


def test_persistent_metrics_error_stops_load(tmp_path, monkeypatch):
    process = Mock()
    process.poll.return_value = None
    error = subprocess.CalledProcessError(1, ["kubectl", "top"], stderr="metrics unavailable")
    monkeypatch.setattr(check_k8s, "OUT", tmp_path)
    monkeypatch.setattr(check_k8s, "backend_metrics", Mock(side_effect=error))
    monkeypatch.setattr(check_k8s.time, "sleep", lambda seconds: None)
    with pytest.raises(RuntimeError, match="pods_2: metrics unavailable"):
        check_k8s.sample_resources(process, "pods_2", 2)
    process.terminate.assert_called_once()


def test_empty_metrics_report_fails(tmp_path, monkeypatch):
    process = Mock()
    process.poll.side_effect = [None, 0, 0]
    monkeypatch.setattr(check_k8s, "OUT", tmp_path)
    monkeypatch.setattr(check_k8s, "backend_metrics", Mock(return_value=[]))
    monkeypatch.setattr(check_k8s.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(check_k8s, "finish", Mock())
    with pytest.raises(RuntimeError, match="no backend metrics"):
        check_k8s.sample_resources(process, "pods_1", 1)


def test_hpa_ignores_stale_pod_metrics(tmp_path, monkeypatch):
    # top ещё показывает две реплики, хотя в Deployment готова только одна.
    process = Mock()
    process.poll.side_effect = [None, 0, 0]
    monkeypatch.setattr(check_k8s, "OUT", tmp_path)
    monkeypatch.setattr(check_k8s, "kubectl", Mock(side_effect=[
        backend_pods("new"), "old 150m 150Mi\nnew 2m 150Mi", "1"
    ]))
    monkeypatch.setattr(check_k8s.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(check_k8s, "finish", Mock())
    assert check_k8s.sample_resources(process, "hpa") == 1


def test_hpa_checks_peak_and_recovery(tmp_path, monkeypatch):
    wait = Mock()
    launch = Mock()
    sample = Mock(return_value=4)
    monkeypatch.setattr(check_k8s, "OUT", tmp_path)
    monkeypatch.setattr(check_k8s, "wait_until", wait)
    monkeypatch.setattr(check_k8s, "ingress_load", launch)
    monkeypatch.setattr(check_k8s, "sample_resources", sample)
    history = tmp_path / "hpa_stats_history.csv"
    history.write_text("User Count\n20\n60\n")
    check_k8s.check_hpa()
    launch.assert_called_once_with("hpa", 180, 60, spawn_rate=0.5)
    assert wait.call_count == 2
    assert all(call.args == (check_k8s.hpa_idle,) for call in wait.call_args_list)
    sample.return_value = 1
    with pytest.raises(RuntimeError, match="No HPA scale-out"):
        check_k8s.check_hpa()
    history.write_text("User Count\n20\n")
    with pytest.raises(RuntimeError, match="60 users"):
        check_k8s.check_hpa()


def test_failed_load_shows_route(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(check_k8s, "OUT", tmp_path)
    (tmp_path / "pods_1_failures.csv").write_text(
        "Method,Name,Error,Occurrences\nGET,/model/info,HTTP 404,576\n"
    )
    process = Mock()
    process.wait.return_value = 1
    with pytest.raises(RuntimeError, match="pods_1"):
        check_k8s.finish(process, "pods_1")
    assert "GET /model/info HTTP 404 count: 576" in capsys.readouterr().out


def test_liveness_independent_of_model(monkeypatch):
    monkeypatch.setenv("MODEL_VERSION", "missing")
    with TestClient(app) as client:
        assert client.get("/health/live").status_code == 200
        assert client.get("/health/ready").status_code == 503


@pytest.mark.skipif(not shutil.which("kubectl"), reason="kubectl required")
@pytest.mark.parametrize("env", ["local", "staging", "production"])
def test_render(env):
    base = Path(__file__).parents[1] / "k8s/overlays" / env
    rendered = subprocess.check_output(["kubectl", "kustomize", str(base)])
    objects = {(obj["kind"], obj["metadata"]["name"]): obj
               for obj in yaml.safe_load_all(rendered)}
    assert ("Namespace", "scoring-" + env) in objects
    assert all(obj["metadata"]["namespace"] == "scoring-" + env
               for (kind, _), obj in objects.items() if kind != "Namespace")
    assert not any(kind == "Secret" for kind, _ in objects)
    for service in ("backend", "frontend"):
        spec = objects["Deployment", service]["spec"]
        assert spec["strategy"]["rollingUpdate"]["maxUnavailable"] == 0
        pod = spec["template"]["spec"]
        container = pod["containers"][0]
        assert pod["securityContext"]["runAsNonRoot"] and pod["securityContext"]["runAsUser"] > 0
        assert pod["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
        security = container["securityContext"]
        assert security["readOnlyRootFilesystem"] and not security["allowPrivilegeEscalation"]
        assert security["capabilities"]["drop"] == ["ALL"]
        if service == "frontend":
            # В образе Nginx шаблон, PID и кеш требуют отдельных каталогов для записи.
            writable = {v["name"] for v in pod["volumes"] if "emptyDir" in v}
            paths = {m["mountPath"] for m in container["volumeMounts"] if m["name"] in writable}
            assert paths == {"/etc/nginx/conf.d", "/run", "/var/cache/nginx"}
            assert security["capabilities"]["add"] == ["NET_BIND_SERVICE"]
        assert "livenessProbe" in container and "readinessProbe" in container
        if service == "backend":
            command = container["lifecycle"]["preStop"]["exec"]["command"]
            assert command[0] == "/bin/sleep"
            assert 0 < int(command[1]) < spec["template"]["spec"]["terminationGracePeriodSeconds"]
        assert "cpu" in container["resources"]["requests"]
        key = "MODEL_VERSION" if service == "backend" else "BACKEND_URL"
        setting = next(item for item in container["env"] if item["name"] == key)
        config = setting["valueFrom"]["configMapKeyRef"]
        assert config["key"] in objects["ConfigMap", config["name"]]["data"]
        assert objects["Service", service]["spec"]["selector"] == spec["selector"]["matchLabels"]
    hpa = objects["HorizontalPodAutoscaler", "backend"]["spec"]
    assert hpa["minReplicas"] == (2 if env == "production" else 1)
    assert hpa["scaleTargetRef"]["name"] == "backend"
    paths = objects["Ingress", "scoring"]["spec"]["rules"][0]["http"]["paths"]
    assert {route["path"] for route in paths} == {"/predict", "/"}
    if env != "local":
        assert ("StatefulSet", "redis") in objects
        policy = objects["NetworkPolicy", "redis-access"]["spec"]
        assert policy["ingress"][0]["from"] == [{"podSelector": {"matchLabels": {"app": "backend"}}}]
        assert not policy["egress"]
