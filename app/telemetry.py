import json
import os
from pathlib import Path
from datetime import datetime, timezone

from prometheus_client import Counter, Gauge, Histogram

REQUESTS = Counter("scoring_requests", "Requests by route", ["route", "status", "version"])
LATENCY = Histogram(
    "scoring_duration_seconds", "Request latency", ["route", "version"],
    buckets=[0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10],
)
PROBABILITY = Histogram(
    "scoring_prediction_probability", "Predicted default probability", ["version"],
    buckets=[0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95, 0.99, 1.0],
)
READY = Gauge("scoring_ready", "Model is ready")
ACTIVE = Gauge("scoring_model", "Loaded model version", ["version"])
LABELS = Gauge("scoring_label_coverage", "Fraction of predictions with labels")
DRIFT = Gauge("scoring_drift_share", "Fraction of drifted columns")


def refresh_window():
    path = Path(os.getenv("WINDOW_STATUS", "artifacts/monitoring/status.json"))
    try:
        status = json.loads(path.read_text())
        LABELS.set(float(status["coverage"]))
        DRIFT.set(float(status.get("share", "nan")))
    except (OSError, ValueError, TypeError, KeyError):
        LABELS.set(float("nan"))
        DRIFT.set(float("nan"))


def event(kind, **fields):
    now = datetime.now(timezone.utc).isoformat()
    print(json.dumps({"time": now, "event": kind, **fields}), flush=True)


def record(request, request_id, status, seconds):
    route = getattr(request.scope.get("route"), "path", "unknown")
    if route == "/metrics":
        return
    version = getattr(request.state, "version", getattr(request.app.state.scorer, "version", "none"))
    REQUESTS.labels(route, str(status), version).inc()
    LATENCY.labels(route, version).observe(seconds)
    event("request", route=route, request_id=request_id, status=status,
          version=version, duration_ms=round(seconds * 1000, 3))
