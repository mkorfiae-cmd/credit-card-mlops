import json
import os
from pathlib import Path
import secrets
import socket
import time
from unittest.mock import Mock

import fakeredis
import pytest
import redis
from fastapi.testclient import TestClient

from app.api import app

SAMPLE = json.loads(Path(__file__).with_name("sample.json").read_text())


@pytest.fixture
def cached(monkeypatch):
    monkeypatch.delenv("REDIS_PASSWORD", raising=False)
    monkeypatch.setenv("MODEL_VERSION", "pd01")
    monkeypatch.setenv("CACHE_KEY_SECRET", secrets.token_hex(32))
    monkeypatch.setenv("CACHE_TTL_SECONDS", "2")
    monkeypatch.setenv("REDIS_HOST", "127.0.0.1")
    if os.getenv("TEST_REDIS_PORT"):
        monkeypatch.setenv("REDIS_PORT", os.environ["TEST_REDIS_PORT"])
    else:
        monkeypatch.setattr(redis, "Redis", fakeredis.FakeRedis)


def test_cache_lifecycle(cached, monkeypatch):
    with TestClient(app) as client:
        model = app.state.scorer
        mock = Mock(wraps=model.predict)
        monkeypatch.setattr(model, "predict", mock)
        cache = app.state.cache
        first = client.post("/predict", json=dict(SAMPLE, EDUCATION=6))
        second = client.post("/predict", json=dict(SAMPLE, EDUCATION=4))
        assert first.headers["X-Cache"] == "miss"
        assert second.headers["X-Cache"] == "hit"
        assert first.json() == second.json() and mock.call_count == 1
        key = cache.key(model, dict(SAMPLE, EDUCATION=4), None, "main")
        assert len(key) == 72 and "EDUCATION" not in key
        assert 0 < cache.client.ttl(key) <= 2
        assert cache.key(model, SAMPLE, "trial", "A") != cache.key(model, SAMPLE, "trial", "B")
        old_key = cache.key(model, SAMPLE, "trial", "A")
        monkeypatch.setattr(cache, "schema", {"revision": "new"})
        assert cache.key(model, SAMPLE, "trial", "A") != old_key
        assert client.post("/predict", json=SAMPLE).headers["X-Cache"] == "miss"
        monkeypatch.setattr(model, "model_hash", "changed")
        assert client.post("/predict", json=SAMPLE).headers["X-Cache"] == "miss"
        assert client.post("/predict", json=SAMPLE).headers["X-Cache"] == "hit"
        time.sleep(2.1)
        assert client.post("/predict", json=SAMPLE).headers["X-Cache"] == "miss"


def test_unavailable_cache(cached, monkeypatch):
    with TestClient(app) as client:
        expected = app.state.scorer.predict(SAMPLE)
        cache = app.state.cache
        monkeypatch.setattr(cache.client, "get", Mock(side_effect=redis.ConnectionError()))
        response = client.post("/predict", json=SAMPLE)
        assert response.headers["X-Cache"] == "unavailable"
        assert response.json() == expected
        monkeypatch.setattr(cache.client, "get", Mock(return_value=b"nan"))
        monkeypatch.setattr(cache.client, "set", Mock(side_effect=redis.TimeoutError()))
        response = client.post("/predict", json=SAMPLE)
        assert response.json() == expected and response.headers["X-Cache"] == "unavailable"


def test_closed_redis_port(monkeypatch):
    # Порт занят, но не слушает. Проверяем настоящий клиент redis-py без сервера.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        monkeypatch.setenv("REDIS_HOST", "127.0.0.1")
        monkeypatch.setenv("REDIS_PORT", str(sock.getsockname()[1]))
        monkeypatch.setenv("CACHE_KEY_SECRET", secrets.token_hex(32))
        with TestClient(app) as client:
            response = client.post("/predict", json=SAMPLE)
            assert response.headers["X-Cache"] == "unavailable"
            assert response.json() == app.state.scorer.predict(SAMPLE)


def test_cache_keeps_ab_events(cached, monkeypatch, tmp_path):
    monkeypatch.setenv("EXPERIMENT_ID", "ab-test")
    monkeypatch.setenv("EXPERIMENT_SALT", "trial")
    monkeypatch.setenv("EVENT_DB", str(tmp_path / "events.db"))
    with TestClient(app) as client:
        responses = [client.post("/predict", json=SAMPLE, headers={"X-Subject-ID": "test-subject"})
                     for _ in range(2)]
        assert [response.headers["X-Cache"] for response in responses] == ["miss", "hit"]
        rows = app.state.store.rows("ab-test")
        assert len(rows) == 2 and rows[0]["id"] != rows[1]["id"]
        assert rows[0]["arm"] == rows[1]["arm"]
