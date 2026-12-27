from pathlib import Path

import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data/raw/UCI_Credit_Card.csv"
PREPARED = ROOT / "artifacts/prepared"
MODELS = ROOT / "artifacts/model"
LABEL = "default.payment.next.month"
CATEGORIES = ["SEX", "EDUCATION", "MARRIAGE"]
FEATURES = [
    "LIMIT_BAL", *CATEGORIES, "AGE", "PAY_0",
    *(f"PAY_{i}" for i in range(2, 7)),
    *(f"BILL_AMT{i}" for i in range(1, 7)),
    *(f"PAY_AMT{i}" for i in range(1, 7)),
]


def load_params():
    return yaml.safe_load((ROOT / "params.yaml").read_text(encoding="utf-8"))


def clean_features(frame: pd.DataFrame) -> pd.DataFrame:
    # Один порядок и одни правила для обучения и API.
    result = frame[FEATURES].copy()
    result["EDUCATION"] = result["EDUCATION"].replace([0, 5, 6], 4)
    result["MARRIAGE"] = result["MARRIAGE"].replace(0, 3)
    return result
