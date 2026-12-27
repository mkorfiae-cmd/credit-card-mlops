import numpy as np
import pandas as pd

from src.drift import compare, detect_drift_chisquare, detect_drift_ks, drift_tests


def test_numeric_drift():
    age = pd.Series(np.arange(20, 70))
    assert detect_drift_ks(age, age) == (False, 1.0)
    detected, p_value = detect_drift_ks(age, age + 25)
    assert detected and p_value < 0.05


def test_category_alignment():
    education = pd.Series([1, 2] * 100)
    assert detect_drift_chisquare(education, education[::-1]) == (False, 1.0)
    new_categories = pd.Series([2, 3] * 100)
    detected, p_value = detect_drift_chisquare(education, new_categories)
    assert detected and p_value < 0.05


def test_drift_without_labels():
    train = pd.DataFrame({
        "AGE": list(range(20, 70)), "LIMIT_BAL": list(range(100, 150)),
        "risk": np.linspace(0, 1, 50), "SEX": [1, 2] * 25,
        "EDUCATION": [2, 3] * 25, "MARRIAGE": [1, 2] * 25,
    })
    current = train.assign(AGE=train.AGE + 25)
    report = drift_tests(train, current)
    assert [name for name, result in report.items() if result["drift"]] == ["AGE"]


def test_weak_model_is_not_concept_drift():
    data = pd.DataFrame({
        "AGE": [25, 45] * 60, "risk": [0.1, 0.8] * 60,
        "prediction": [0, 1] * 60, "target": [0, 1] * 60,
    })
    weak = data.assign(prediction=1 - data.prediction, weak_score=1 - data.risk)
    result = compare(data, weak, score="weak_score")
    assert result["delta"]["auc"] == -1
    assert not result["conditional_change"]
    assert compare(data, data.assign(target=1 - data.target))["conditional_change"]
    assert compare(data, data.drop(columns="target"))["status"] == "waiting"
