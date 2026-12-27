import json

import joblib
import pandas as pd
from sklearn.metrics import f1_score, precision_score, recall_score, roc_auc_score

from src.features import FEATURES, MODELS, PREPARED, load_params
from src.pipeline import candidates


def load_part(name):
    data = pd.read_csv(PREPARED / f"{name}.csv")
    return data[FEATURES], data["target"]


def evaluate(target, probabilities, threshold):
    classes = (probabilities >= threshold).astype(int)
    return {
        "roc_auc": float(roc_auc_score(target, probabilities)),
        "precision": float(precision_score(target, classes, zero_division=0)),
        "recall": float(recall_score(target, classes, zero_division=0)),
        "f1": float(f1_score(target, classes, zero_division=0)),
    }


def main():
    params = load_params()
    threshold = params["model"]["threshold"]
    models = candidates(params["seed"], params["model"])
    X_train, y_train = load_part("train")
    X_val, y_val = load_part("validation")
    MODELS.mkdir(parents=True, exist_ok=True)

    # Сравниваем модели на одной валидационной выборке.
    results = {}
    for name, model in models.items():
        model.fit(X_train, y_train)
        y_proba = model.predict_proba(X_val)[:, 1]
        results[name] = evaluate(y_val, y_proba, threshold)
        joblib.dump(model, MODELS / f"{name}.joblib")

    results_df = pd.DataFrame(results).T
    print("Сравнение моделей на validation:")
    print(results_df.round(4))
    scores = results_df["roc_auc"].to_dict()

    # Открываем test только после выбора модели.
    winner = max(scores, key=scores.get)
    X_test, y_test = load_part("test")
    y_proba = models[winner].predict_proba(X_test)[:, 1]
    metrics = evaluate(y_test, y_proba, threshold)
    manifest = {
        "model_version": "pd01", "winner": winner, "features": FEATURES,
        "threshold": threshold, "validation_auc": scores, "test": metrics,
    }
    (MODELS / "pd01.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print("Модель pd01:", winner)
    print("Метрики test:", metrics)


if __name__ == "__main__":
    main()
