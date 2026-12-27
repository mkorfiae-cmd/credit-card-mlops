import hashlib
import hmac
import json
import sqlite3
from contextlib import contextmanager, closing
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter

from src.features import FEATURES


def assign(subject, experiment, salt):
    if not subject.strip() or not salt or not experiment:
        raise ValueError("Missing assignment key")
    key = json.dumps([experiment, subject]).encode()
    return "A" if hmac.digest(salt.encode(), key, hashlib.sha256)[0] < 128 else "B"


class EventStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY, created TEXT, experiment TEXT, arm TEXT, version TEXT,
                probability REAL, prediction INTEGER, duration_ms REAL, status INTEGER,
                features TEXT, target INTEGER CHECK(target IN (0,1)))""")
        self.path.chmod(0o600)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            yield db

    def score(self, model, values, event_id, experiment, arm, predict=None):
        start = perf_counter()
        created = datetime.now(timezone.utc).isoformat()
        result = {}
        try:
            result = predict() if predict else model.predict(values)
            return result
        finally:
            elapsed = (perf_counter() - start) * 1000
            with self.connect() as db:
                db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,NULL)", (
                    event_id, created, experiment, arm, model.version, result.get("probability"),
                    result.get("prediction"), elapsed, 200 if result else 500,
                    json.dumps({key: values[key] for key in FEATURES})))

    def attach(self, labels):
        # Операция атомарна. Повтор той же метки не меняет статистику.
        with self.connect() as db:
            for event_id, label in labels:
                if label not in (0, 1):
                    raise ValueError("Invalid target")
                updated = db.execute("""UPDATE events SET target=? WHERE id=? AND status=200
                    AND arm IN ('A','B') AND (target IS NULL OR target=?)""", (label, event_id, label))
                if not updated.rowcount:
                    raise ValueError("Unknown event or conflicting target")

    def rows(self, experiment):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(
                "SELECT * FROM events WHERE experiment=? ORDER BY rowid", (experiment,))]
