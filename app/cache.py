import hmac
import json
import math
import os

import pandas as pd
from prometheus_client import Counter

from src.features import FEATURES, clean_features

CACHE = Counter("scoring_cache", "Prediction cache operations", ["result"])


class PredictionCache:
    def __init__(self, schema):
        self.client = None
        host = os.getenv("REDIS_HOST")
        if not host:
            return

        from redis import Redis
        from redis.backoff import NoBackoff
        from redis.retry import Retry

        self.secret = os.environ["CACHE_KEY_SECRET"].encode()
        self.ttl = int(os.getenv("CACHE_TTL_SECONDS", "60"))
        if not self.secret or not 1 <= self.ttl <= 3600:
            raise ValueError("Set CACHE_KEY_SECRET and a TTL between 1 and 3600 seconds")
        self.schema = schema
        self.client = Redis(
            host=host, port=int(os.getenv("REDIS_PORT", "6379")),
            password=os.getenv("REDIS_PASSWORD"), socket_timeout=0.1,
            socket_connect_timeout=0.1, retry=Retry(NoBackoff(), 0),
        )

    def key(self, model, values, experiment, arm):
        # Одинаковые после очистки заявки получают один ключ. ID клиента не используется.
        normalized = clean_features(pd.DataFrame([values])).iloc[0].tolist()
        fields = [self.schema, FEATURES, model.version, model.model_hash, model.processor_hash,
                  model.threshold, experiment, arm, normalized]
        payload = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()
        return "scoring:" + hmac.digest(self.secret, payload, "sha256").hex()

    def predict(self, model, values, experiment, arm):
        if self.client is None:
            return model.predict(values), "disabled"

        from redis.exceptions import RedisError

        key = self.key(model, values, experiment, arm)
        try:
            cached = self.client.get(key)
        except RedisError:
            return model.predict(values), "unavailable"

        # В кеше хранится только вероятность. Сбой или некорректная запись не блокируют API.
        if cached is not None:
            try:
                probability = float(cached)
                if math.isfinite(probability) and 0 <= probability <= 1:
                    return {"probability": probability, "model_version": model.version,
                            "prediction": int(probability >= model.threshold)}, "hit"
            except (TypeError, ValueError):
                pass
        result = model.predict(values)
        try:
            self.client.set(key, result["probability"], ex=self.ttl)
        except RedisError:
            return result, "unavailable"
        return result, "miss"

    def close(self):
        if self.client is not None:
            self.client.close()
