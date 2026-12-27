import csv
import json
import random
from pathlib import Path
from uuid import uuid4

from locust import HttpUser, TaskSet, between, events, task

ROOT = Path(__file__).resolve().parents[2]
SEED_COUNT = 20


@events.init.add_listener
def init(environment, **kwargs):
    sample = json.loads((ROOT / "tests/sample.json").read_text())
    environment.applications = [sample]
    train = ROOT / "artifacts/prepared/train.csv"
    if train.exists():
        with train.open(encoding="utf-8") as file:
            for row in csv.DictReader(file):
                values = {name: int(float(row[name])) for name in sample}
                environment.applications.append(values)
                if len(environment.applications) == SEED_COUNT:
                    break


class CreditTasks(TaskSet):
    def on_start(self):
        self.application = random.choice(self.user.environment.applications)
        self.headers = {"X-Subject-ID": uuid4().hex}

    @task(1)
    def model_info(self):
        # В отчёте оставляем одинаковые имена для прямого API и прокси /api.
        self.client.get("/model/info", name="/model/info", timeout=10)

    @task(3)
    def predict(self):
        with self.client.post("/predict", name="/predict", json=self.application, headers=self.headers,
                              catch_response=True, timeout=10) as response:
            # При сетевой ошибке Locust сам запишет причину вместо фиктивного HTTP-кода 0.
            if response.status_code == 0:
                return
            if response.status_code != 200:
                response.failure(f"Prediction HTTP status: {response.status_code}")
                return
            try:
                result = response.json()
                if (result["prediction"] not in (0, 1)
                        or not 0 <= result["probability"] <= 1
                        or result["model_version"] not in ("pd01", "v3", "v3-int8")):
                    response.failure("Invalid scoring response")
            except (TypeError, KeyError, ValueError):
                response.failure("Missing scoring fields")


class CreditUser(HttpUser):
    tasks = [CreditTasks]
    wait_time = between(0.05, 0.15)
