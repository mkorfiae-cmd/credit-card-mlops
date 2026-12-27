import copy
import json

import joblib
import numpy as np
import torch
from sklearn.base import clone
from sklearn.metrics import precision_recall_curve, roc_auc_score

from src.features import FEATURES, MODELS, PREPARED, load_params
from src.scoring_mlp import V3, build_network, checksum, probabilities, transform
from src.train_model import evaluate, load_part


def best_threshold(y, scores):
    # Порог выбираем на validation по максимальному F1.
    precision, recall, thresholds = precision_recall_curve(y, scores)
    f1 = 2 * precision * recall / np.maximum(precision + recall, 1e-12)
    return float(thresholds[f1[:-1].argmax()])


def fit(x, y, validation, labels, config):
    model = build_network(x.shape[1], config["hidden"])
    optimizer = torch.optim.Adam(model.parameters(), lr=config["learning_rate"])
    criterion = torch.nn.BCEWithLogitsLoss()
    inputs = torch.from_numpy(x)
    target = torch.tensor(y.to_numpy(), dtype=torch.float32)
    best_auc = -1.0
    best_epoch = 0
    weights = None

    for epoch in range(1, config["epochs"] + 1):
        model.train()
        indices = torch.randperm(len(x))
        for batch in indices.split(config["batch_size"]):
            optimizer.zero_grad()
            logits = model(inputs[batch]).flatten()
            loss = criterion(logits, target[batch])
            if not torch.isfinite(loss):
                raise ValueError("Non-finite loss")
            loss.backward()
            optimizer.step()

        # Останавливаем обучение, если ROC-AUC перестал улучшаться.
        model.eval()
        scores = probabilities(model, validation)
        auc = roc_auc_score(labels, scores)
        if auc > best_auc:
            best_auc, best_epoch = auc, epoch
            weights = copy.deepcopy(model.state_dict())
        elif epoch - best_epoch >= config["patience"]:
            break

    model.load_state_dict(weights)
    return model.eval(), best_epoch


def main():
    params = load_params()
    torch.set_num_threads(1)
    torch.manual_seed(params["seed"])
    torch.use_deterministic_algorithms(True)
    train, y = load_part("train")
    validation, labels = load_part("validation")
    base = json.loads((MODELS / "pd01.json").read_text())
    baseline = joblib.load(MODELS / (base["winner"] + ".joblib"))

    # clone переносит правила обработки без обученных статистик.
    processor = clone(baseline.named_steps["preprocessor"]).fit(train)
    x = transform(processor, train)
    val = transform(processor, validation)
    network, epoch = fit(x, y, val, labels, params["nn"])
    scores = probabilities(network, val)
    threshold = best_threshold(labels, scores)
    comparison = {
        "pd01": evaluate(labels, baseline.predict_proba(validation)[:, 1], base["threshold"]),
        "v3": evaluate(labels, scores, threshold),
    }

    # Тестовая часть используется после выбора весов и порога.
    test, target = load_part("test")
    prediction = probabilities(network, transform(processor, test))
    V3.mkdir(parents=True, exist_ok=True)
    joblib.dump(processor, V3 / "preprocessor.joblib")
    torch.save(network.state_dict(), V3 / "weights.pt")
    info = {
        "version": "v3", "seed": params["seed"], "params": params["nn"],
        "width": x.shape[1], "features": FEATURES, "epoch": epoch,
        "threshold": threshold, "validation": comparison,
        "test": evaluate(target, prediction, threshold),
        "data": {name: checksum(PREPARED / f"{name}.csv")
                 for name in ("train", "validation", "test")},
        "files": {name: checksum(V3 / name) for name in ("weights.pt", "preprocessor.joblib")},
    }
    (V3 / "model.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    print("Epoch, threshold:", epoch, threshold)
    print("Validation:", comparison)
    print("Test v3:", info["test"])


if __name__ == "__main__":
    main()
