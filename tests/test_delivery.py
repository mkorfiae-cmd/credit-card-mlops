import json
import shutil
import sys
from unittest.mock import Mock

import pytest
import yaml

from src import release
from src.features import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
from deploy import deploy, render, verify

SHA = "a" * 40


def metadata():
    manifest = release.read(ROOT / "artifacts/validation_onnx/manifest.json")
    return {"sha": SHA, "model_version": "v3", "threshold": manifest["threshold"],
            "model_hash": manifest["sha256"]["onnx_fp32/model.onnx"],
            "processor_hash": manifest["sha256"]["v3/preprocessor.joblib"],
            "images": {name: {"digest": f"cr.yandex/example/credit-{name}@sha256:" + "1" * 64}
                       for name in ("backend", "frontend")}}


def test_actions_gates():
    def workflow(name):
        return yaml.load((ROOT / f".github/workflows/{name}.yml").read_text(), Loader=yaml.BaseLoader)
    ci = workflow("ci")
    assert ci["on"]["push"]["branches"] == ["main"]
    # Обычный push должен работать без хранилища и облачных ключей.
    setup = (ROOT / ".github/actions/setup/action.yml").read_text(encoding="utf-8")
    assert "python scripts/check_ci.py" in str(ci["jobs"]["test"]["steps"])
    for text in (str(ci), setup):
        assert "secrets." not in text and "dvc pull" not in text

    delivery = workflow("delivery")
    assert list(delivery["on"]) == ["workflow_dispatch"]
    jobs = delivery["jobs"]
    assert "github.sha == inputs.revision" in jobs["validate"]["if"]
    assert "refs/heads/main" in jobs["validate"]["if"]
    assert "vars.ENABLE_CLOUD_DEPLOY == 'true'" in jobs["validate"]["if"]
    assert "secrets" not in jobs["validate"]
    steps = [step.get("run", "") for step in jobs["build"]["steps"]]
    commands = "\n".join(steps)
    assert commands.index("dvc pull") < commands.index("python -m pytest") < commands.index("images.py build")
    assert "python scripts/check_redis.py" in commands
    chain = ["validate", "build", "test", "publish", "staging", "production"]
    for previous, name in zip(chain, chain[1:]):
        assert jobs[name]["needs"] == previous
    for env in ["staging", "production"]:
        config = str(jobs[env])
        assert "verified-release" in config and "images.py build" not in config
        assert "git/ref/heads/main" in config


@pytest.mark.parametrize("branch,sha", [("develop", SHA), ("feature/test", SHA),
                                        ("main", "b" * 40)])
def test_wrong_revision(branch, sha):
    with pytest.raises(ValueError):
        release.check_revision(branch, sha, SHA)


def test_signed_event(monkeypatch, tmp_path):
    base = {"roc_auc": .8, "recall": .6}
    event = {"source": {"sha": SHA, "cause": "data", "md5": "1" * 32, "simulation": False},
             "manifest": {"results": {"fp32": {"accepted": True, "metrics": base}}},
             "evaluation": {"candidate": base, "current": base, "n": 1000, "api_ok": True,
                            "onnx_ok": True, "bytes": 20000, "p95_ms": 10},
             "release": "0" * 24,
             "dvc": {"outs": [{"md5": "a" * 32 + ".dir", "path": "bundle"}]}}
    secret = "local-test"
    for name, value in {"DELIVERY_REPOSITORY": "example/scoring", "SOURCE_SHA": SHA,
                        "DELIVERY_TOKEN": "dummy", "RELEASE_SIGNING_KEY": secret}.items():
        monkeypatch.setenv(name, value)
    sent = []
    monkeypatch.setattr(release, "dvc", Mock())
    def post(request, timeout):
        sent.append(json.loads(request.data))
        from contextlib import nullcontext
        return nullcontext(Mock(status=204))
    monkeypatch.setattr(release, "urlopen", post)
    release.notify(tmp_path, event)
    release.notify(tmp_path, event)
    assert len(sent) == 1 and sent[0]["ref"] == "main"
    inputs = sent[0]["inputs"]
    payload, signature = inputs["candidate"], inputs["signature"]
    assert release.verify_event(payload, signature, secret, SHA) == event
    with pytest.raises(ValueError):
        release.verify_event(payload + " ", signature, secret, SHA)
    invalid = json.loads(payload)
    invalid["evaluation"]["candidate"]["roc_auc"] = .9
    modified = json.dumps(invalid)
    with pytest.raises(ValueError, match="Metrics"):
        release.verify_event(modified, release.sign(modified, secret), secret, SHA)
    event["source"]["simulation"] = True
    payload = json.dumps(event)
    with pytest.raises(ValueError):
        release.verify_event(payload, release.sign(payload, secret), secret, SHA)


def test_reject_modified_model(tmp_path):
    root = ROOT / "artifacts"
    manifest = release.read(root / "validation_onnx/manifest.json")
    release.verify_files(root, manifest)
    for name in release.FILES:
        (tmp_path / name).parent.mkdir(exist_ok=True)
        shutil.copyfile(root / name, tmp_path / name)
    (tmp_path / "v3/preprocessor.joblib").write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="digest"):
        release.verify_files(tmp_path, manifest)


@pytest.mark.skipif(not shutil.which("kubectl"), reason="kubectl required")
def test_promote_same_digest():
    release_data = metadata()
    for env in ("staging", "production"):
        snapshot = render(env, env + ".example.org", release_data)
        for obj in snapshot["objects"]:
            if obj["kind"] == "Deployment":
                image = obj["spec"]["template"]["spec"]["containers"][0]["image"]
                assert image == release_data["images"][obj["metadata"]["name"]]["digest"]
    release_data["images"]["backend"]["digest"] = "credit:latest"
    with pytest.raises(ValueError):
        render("production", "example.org", release_data)


def test_monitoring_and_rollback():
    expected = metadata()
    good = {"info": expected, "prediction": {"model_version": "v3", "probability": 1, "prediction": 1},
            "count": 100, "errors": 0, "p95": 100}
    verify(good, expected)
    for invalid in [dict(good, errors=4), dict(good, p95=800),
                    dict(good, count=1), dict(good, info=dict(expected, sha="wrong"))]:
        with pytest.raises(RuntimeError):
            verify(invalid, expected)
    cluster = Mock()
    old, new = {"name": "old"}, {"name": "new"}
    cluster.prepare.return_value = old
    cluster.monitor.side_effect = [RuntimeError("staging failure"), [good]]
    history = {}
    with pytest.raises(RuntimeError, match="staging failure"):
        deploy(cluster, new, history)
    assert [call.args[0] for call in cluster.apply.call_args_list] == [new, old]
    assert history["status"] == "rolled_back" and history["restored"] == [good]
    cluster.confirm.assert_not_called()


def test_failed_first_deployment_removes_unverified_objects():
    cluster = Mock()
    cluster.prepare.return_value = None
    cluster.monitor.side_effect = RuntimeError("unhealthy")
    history = {}
    with pytest.raises(RuntimeError, match="unhealthy"):
        deploy(cluster, {"objects": [{"kind": "Deployment"}]}, history)
    assert history["status"] == "first_install_removed"
    assert cluster.kubectl.call_args.args[0] == "delete"
    cluster.confirm.assert_not_called()
