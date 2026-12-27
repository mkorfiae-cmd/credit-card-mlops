import argparse
import os

import numpy as np
import pandas as pd
from scipy.stats import chi2_contingency, ks_2samp
from sklearn.metrics import f1_score, recall_score, roc_auc_score

from src.features import CATEGORIES, FEATURES, MODELS
from src.retrain import BASE, CONFIG, queue_drift, read, window_hash, write

OUT = MODELS.parent / "monitoring"
COLUMNS = [*FEATURES, "risk"]
MIN_GROUP = 500
MIN_SEGMENT = 30
MAX_RATE_CHANGE = 0.15  # Сигнал при изменении доли дефолтов более чем на 15 п. п.


def detect_drift_ks(train_column, prod_column, threshold=0.05):
    _, p_value = ks_2samp(train_column.dropna(), prod_column.dropna())
    return bool(p_value < threshold), float(p_value)


def detect_drift_chisquare(train_column, prod_column, threshold=0.05):
    # Для обеих выборок порядок категорий должен совпадать.
    train_counts = train_column.value_counts().sort_index()
    prod_counts = prod_column.value_counts().sort_index()
    all_categories = train_counts.index.union(prod_counts.index)
    train_counts = train_counts.reindex(all_categories, fill_value=0)
    prod_counts = prod_counts.reindex(all_categories, fill_value=0)
    contingency_table = np.array([train_counts, prod_counts])
    _, p_value, _, _ = chi2_contingency(contingency_table)
    return bool(p_value < threshold), float(p_value)


def drift_tests(train, current):
    # Дополняем отчёт Evidently проверкой выбранных признаков и прогноза pd01.
    report = {}
    for column in ["AGE", "LIMIT_BAL", "risk"]:
        detected, p_value = detect_drift_ks(train[column], current[column])
        report[column] = {"test": "KS", "p_value": p_value, "drift": detected}
    for column in CATEGORIES:
        detected, p_value = detect_drift_chisquare(train[column], current[column])
        report[column] = {"test": "chi2", "p_value": p_value, "drift": detected}
    return report


def quality(frame, score="risk"):
    return {"auc": float(roc_auc_score(frame.target, frame[score])),
            "recall": float(recall_score(frame.target, frame.prediction, zero_division=0)),
            "f1": float(f1_score(frame.target, frame.prediction, zero_division=0))}


def segments(frame):
    # Фиксируем границы возраста и риска до сравнения окон.
    groups = [pd.cut(frame.AGE, [-np.inf, 30, 50, np.inf], labels=False),
              pd.cut(frame.risk, [-np.inf, .15, .3, .5, np.inf], labels=False)]
    data = frame.assign(error=frame.target != frame.prediction)
    return data.groupby(groups).agg(n=("target", "size"), rate=("target", "mean"),
                                    error=("error", "mean"))


def compare(reference, current, score="risk"):
    if current.empty or "target" not in current:
        return {"coverage": 0.0, "status": "waiting"}
    coverage = float(current.target.notna().mean())
    result = {"coverage": coverage, "status": "waiting"}
    labelled = current.dropna(subset=["target"])
    if len(labelled) < MIN_SEGMENT or labelled.target.nunique() != 2:
        return result
    before = quality(reference)
    after = quality(labelled, score)
    reference_segments = segments(reference).add_suffix("_ref")
    joined = reference_segments.join(segments(labelled), how="inner")
    valid = joined[(joined.n >= MIN_SEGMENT) & (joined.n_ref >= MIN_SEGMENT)].copy()
    valid["rate_delta"] = valid.rate - valid.rate_ref
    valid["error_delta"] = valid.error - valid.error_ref
    result["status"] = "measured"
    result["metrics"] = after
    result["delta"] = {name: after[name] - before[name] for name in after}
    result["segments"] = valid.reset_index().to_dict("records")
    result["conditional_change"] = None
    if not valid.empty:
        result["conditional_change"] = bool((valid.rate_delta.abs() > MAX_RATE_CHANGE).any())
    return result


def ab_quality(events, repeats=300):
    groups = []
    for arm in ("A", "B"):
        part = events[events.arm == arm].dropna(subset=["target"])
        if len(part) < MIN_GROUP or part.target.nunique() != 2:
            return {"status": "insufficient_data"}
        groups.append(part)

    # Бутстрэп. В каждой группе повторно выбираем строки с возвращением.
    rng = np.random.default_rng(42)
    a, b = [quality(part, "probability") for part in groups]
    deltas = []
    for _ in range(repeats):
        samples = [part.sample(frac=1, replace=True, random_state=rng) for part in groups]
        if all(part.target.nunique() == 2 for part in samples):
            left, right = [quality(part, "probability") for part in samples]
            deltas.append([right[k] - left[k] for k in a])
    if not deltas:
        return {"status": "insufficient_data"}
    intervals = np.quantile(deltas, [.025, .975], axis=0).T.tolist()
    return {"A": a, "B": b, "B_minus_A": {k: b[k] - a[k] for k in a},
            "bootstrap_95": dict(zip(a, intervals))}


def feature_drift(reference, current, output):
    os.environ.setdefault("EVIDENTLY_DO_NOT_TRACK", "1")
    from evidently import Report
    from evidently.presets import DataDriftPreset

    report = Report([DataDriftPreset()]).run(reference_data=reference[COLUMNS],
                                             current_data=current[COLUMNS])
    report.save_html(str(output))
    summary = report.dict()["metrics"][0]["value"]
    summary["tests"] = drift_tests(reference, current)
    return summary


def trigger(window, digest, frame, result, shifted=False):
    # Без полных меток нельзя проверить кандидата на независимом контроле.
    if result["status"] != "measured" or result["coverage"] != 1:
        return {"decision": "waiting"}
    share = result["drift"]["share"]
    threshold = CONFIG["drift_share"]
    if share >= threshold:
        reason = "feature_drift"
    elif result.get("conditional_change"):
        reason = "conditional_change"
    else:
        return {"decision": "stable"}
    signal = {"window": window, "sha256": window_hash(frame), "shifted": shifted,
              "share": share, "threshold": threshold, "reason": reason}
    decision = queue_drift(digest, signal)
    return {"decision": decision, "md5": digest, "evidently": signal}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--simulate-drift", action="store_true",
                        help="Measure the shifted UCI reserve and test retraining")
    args = parser.parse_args()
    directory = OUT / (OUT / "latest").read_text().strip()
    replay = read(directory / "replay.json")
    if replay.get("md5") != BASE:
        raise ValueError("Run python -m src.replay again to bind the window to the UCI version")
    reference, normal, shifted = [pd.read_csv(directory / f"{n}.csv")
                                  for n in ("train", "normal", "shifted")]
    # Качество сравниваем с отложенным тестом, распределения признаков с train.
    control = pd.read_csv(directory / "control.csv")
    observed = compare(control, normal)
    observed["drift"] = feature_drift(reference, normal, directory / "observed.html")
    shifted_result = compare(control, shifted)
    shifted_result["drift"] = feature_drift(reference, shifted, directory / "shifted.html")

    # Меняем только метку либо только выход кандидата. Сегменты всегда определяет pd01.
    concept = normal.assign(target=1 - normal.target)
    weak = normal.assign(prediction=1 - normal.prediction, weak_score=1 - normal.risk)
    synthetic = {
        "inputs": shifted_result,
        "concept": compare(normal, concept),
        "weak": compare(normal, weak, score="weak_score"),
    }
    synthetic["concept"]["drift"] = feature_drift(normal, concept, directory / "concept.html")
    assert synthetic["concept"]["conditional_change"] and not synthetic["concept"]["drift"]["count"]
    assert not synthetic["weak"]["conditional_change"] and synthetic["weak"]["delta"]["auc"] < 0
    results = {"observed": observed, "synthetic": synthetic,
               "ab": ab_quality(pd.read_csv(directory / "ab.csv"))}
    # Учебный сдвиг не подменяет наблюдаемые метрики на дашборде.
    status = {"coverage": observed["coverage"], "status": observed["status"],
              "share": observed["drift"]["share"]}
    write(OUT / "status.json", status)
    if args.simulate_drift:
        event = trigger(directory.name, replay["md5"], shifted, shifted_result, shifted=True)
    else:
        event = trigger(directory.name, replay["md5"], normal, observed)
    results["retraining"] = event
    write(directory / "report.json", results)
    for name, result in [("Резерв", observed), ("Искусственный сдвиг", shifted_result)]:
        print(name, "— сдвигов по Evidently:", result["drift"]["count"])
        print(pd.DataFrame(result["drift"]["tests"]).T)
    print("A/B:", results["ab"])
    print("Переобучение:", event)


if __name__ == "__main__":
    main()
