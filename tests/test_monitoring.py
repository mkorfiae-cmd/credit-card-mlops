import json
from pathlib import Path
import subprocess
import shutil
from unittest.mock import Mock

import pytest
import yaml
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from app.api import app

ROOT = Path(__file__).parents[1]


@pytest.mark.parametrize("context, namespace, local", [
    ("credit-lab", "scoring-local", True),
    ("credit-lab", "scoring-staging", False),
    ("cloud", "scoring-local", False),
    ("cloud", "scoring-production", False),
])
def test_grafana_local_login(monkeypatch, tmp_path, context, namespace, local):
    # Проверяем команду Helm без обращения к кластеру.
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import check_monitoring

    run = Mock()
    monkeypatch.setattr(check_monitoring, "run", run)
    monkeypatch.setattr(check_monitoring, "ROOT", tmp_path)
    check_monitoring.install(context, namespace)
    helm = run.call_args_list[0].args
    assert ("grafana.adminUser=admin,grafana.adminPassword=admin" in helm) == local


def test_restore_hpa_when_notification_times_out(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import check_monitoring as monitor

    hpa = {"metadata": {"name": "backend", "labels": {"environment": "local"}, "uid": "old"},
           "spec": {"minReplicas": 1, "maxReplicas": 4}, "status": {"currentReplicas": 2}}
    kubectl = Mock(side_effect=["2", json.dumps(hpa), "", "", ""])
    apply = Mock()
    monkeypatch.setattr(monitor, "kubectl", kubectl)
    monkeypatch.setattr(monitor, "run", apply)
    monkeypatch.setattr(monitor, "rollout", Mock())
    monkeypatch.setattr(monitor, "probe", Mock())
    monkeypatch.setattr(monitor, "notification", Mock(side_effect=RuntimeError("Timeout")))

    # Даже без уведомления должны вернуться обе реплики и прежние настройки HPA.
    with pytest.raises(RuntimeError, match="Timeout"):
        monitor.incident("ScoringUnavailable")
    kubectl.assert_called_with("scale", "deployment/backend", "--replicas=2")
    restored = json.loads(apply.call_args.kwargs["input"])
    assert restored["metadata"] == {"name": "backend", "labels": {"environment": "local"}}
    assert restored["spec"] == hpa["spec"]
    assert "status" not in restored


def test_error_probe_isolation(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import check_errors

    pod, monitor = yaml.safe_load_all(check_errors.resources("credit-errors-test", "example:local"))
    assert pod["kind"] == "Pod" and monitor["kind"] == "PodMonitor"
    assert monitor["spec"]["namespaceSelector"]["matchNames"] == ["credit-errors-test"]
    assert monitor["spec"]["selector"]["matchLabels"] == pod["metadata"]["labels"]
    assert pod["spec"]["automountServiceAccountToken"] is False
    assert pod["spec"]["containers"][0]["imagePullPolicy"] == "Never"


def test_notification_matches_only_one_incident(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import check_monitoring as monitor

    event = {"alert": "ScoringErrors", "namespace": "credit-errors-test",
             "state": "resolved", "start": "2026-12-25T15:00:00Z"}
    rows = [dict(event, namespace="scoring-local"), dict(event, start="earlier"), event]
    monkeypatch.setattr(monitor, "run", Mock(return_value=Mock(stdout="\n".join(map(json.dumps, rows)))))
    traffic = Mock()
    result = monitor.notification("ScoringErrors", "resolved", event["start"], start=event["start"],
                                  namespace=event["namespace"], on_poll=traffic)
    assert result == event
    traffic.assert_called_once()


def test_metrics_and_logs(capsys):
    with TestClient(app) as client:
        response = client.post("/predict", json=json.loads((ROOT / "tests/sample.json").read_text()))
        assert response.status_code == 200
        assert client.post("/predict", json={}).status_code == 422
        metrics = client.get("/metrics").text
    rid = response.headers["X-Request-ID"]
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    record = next(entry for entry in records if entry["request_id"] == rid)
    assert record["status"] == 200 and record["duration_ms"] > 0
    assert "LIMIT_BAL" not in str(records) and rid not in metrics
    counts = [s for metric in text_string_to_metric_families(metrics)
              for s in metric.samples if s.name == "scoring_requests_total"]
    assert {"200", "422"} <= {s.labels["status"] for s in counts if s.value > 0}
    assert "scoring_duration_seconds_bucket" in metrics and "scoring_ready 1.0" in metrics
    assert 'scoring_prediction_probability_count{version="pd01"}' in metrics


def test_model_load_incident(capsys, monkeypatch):
    monkeypatch.setenv("MODEL_VERSION", "missing")
    with TestClient(app) as client:
        assert "scoring_ready 0.0" in client.get("/metrics").text
    assert "model_load_failed" in capsys.readouterr().out


@pytest.mark.skipif(not shutil.which("kubectl"), reason="kubectl required")
def test_monitoring_configuration():
    manifests = subprocess.check_output(["kubectl", "kustomize", str(ROOT / "monitoring")])
    rendered = list(yaml.safe_load_all(manifests))
    assert {obj["metadata"]["namespace"] for obj in rendered} == {"scoring-observe"}
    pods = {obj["metadata"]["name"]: obj["spec"]["template"]["spec"]
            for obj in rendered if obj["kind"] == "Deployment"}
    assert set(pods) == {"alloy", "loki", "test-channel"}
    for name, pod in pods.items():
        assert pod["securityContext"]["runAsNonRoot"] and pod["securityContext"]["runAsUser"] > 0
        assert pod["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
        container = pod["containers"][0]
        security = container["securityContext"]
        assert security["readOnlyRootFilesystem"] and not security["allowPrivilegeEscalation"]
        assert security["capabilities"] == {"drop": ["ALL"]}
        # Конфигурация остаётся доступной только для чтения.
        writable = {v["name"] for v in pod["volumes"] if "emptyDir" in v}
        paths = {m["mountPath"] for m in container["volumeMounts"] if m["name"] in writable}
        assert paths == (set() if name == "test-channel" else {f"/tmp/{name}"})
    for name in ("stack", "log-rules", "loki"):
        assert yaml.safe_load((ROOT / f"monitoring/{name}.yaml").read_text(encoding="utf-8"))
    panels = json.loads((ROOT / "monitoring/scoring.json").read_text(encoding="utf-8"))["panels"]
    assert {"logs", "timeseries"} <= {p["type"] for p in panels}


def test_alerts_link_to_runbook():
    # Каждое правило Prometheus и Loki должно вести к своей инструкции.
    metrics = (ROOT / "monitoring/targets.yaml").read_text(encoding="utf-8")
    logs = (ROOT / "monitoring/log-rules.yaml").read_text(encoding="utf-8")
    groups = next(item["spec"]["groups"] for item in yaml.safe_load_all(metrics)
                  if item["kind"] == "PrometheusRule")
    for group in groups + yaml.safe_load(logs)["groups"]:
        for rule in group["rules"]:
            file, anchor = rule["annotations"]["runbook"].split("#")
            assert anchor == rule["alert"].lower()
            headings = (ROOT / file).read_text(encoding="utf-8").splitlines()
            assert "## " + rule["alert"] in headings
