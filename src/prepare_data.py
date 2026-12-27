import numpy as np
import pandas as pd
from sklearn.model_selection import train_test_split

from src.features import FEATURES, LABEL, PREPARED, RAW, clean_features, load_params


def prepare(raw: pd.DataFrame) -> pd.DataFrame:
    expected = {"ID", *FEATURES, LABEL}
    if set(raw.columns) != expected or not raw.columns.is_unique:
        raise ValueError(f"Неверные столбцы UCI: {expected ^ set(raw.columns)}")
    if raw.empty or raw.isna().any().any():
        raise ValueError("Пустая таблица или пропущенные значения")
    if len(raw.select_dtypes(include="number").columns) != len(expected):
        raise ValueError("Все поля должны быть числовыми")
    if not np.isfinite(raw.to_numpy()).all():
        raise ValueError("Нечисловые или бесконечные значения")
    if not raw["ID"].is_unique:
        raise ValueError("Повторяющийся ID")
    if set(raw[LABEL]) != {0, 1}:
        raise ValueError("Цель должна содержать оба класса 0 и 1")

    data = clean_features(raw)
    data.insert(0, "ID", raw["ID"])
    data["target"] = raw[LABEL].astype(int)
    return data.sort_values("ID").reset_index(drop=True)


def split_data(data, seed, reserve, train):
    # Дубликаты остаются вместе, даже если у них разные ID и метки.
    groups = data.groupby(FEATURES, sort=False).ngroup()
    group_labels = data.groupby(groups)["target"].mean().ge(0.5)

    def partition(group_ids, test_size):
        return train_test_split(
            group_ids,
            test_size=test_size,
            random_state=seed,
            stratify=group_labels.loc[group_ids],
        )

    # Сначала откладываем резерв для мониторинга. Остаток после train делим поровну.
    main, holdout = partition(group_labels.index, reserve)
    training, rest = partition(main, 1 - train)
    validation, test = partition(rest, 0.5)
    parts = dict(train=training, validation=validation, test=test, reserve=holdout)
    return {name: data.loc[groups.isin(ids)] for name, ids in parts.items()}


def main():
    params = load_params()
    data = prepare(pd.read_csv(RAW))
    parts = split_data(data, params["seed"], **params["split"])
    PREPARED.mkdir(parents=True, exist_ok=True)
    for name, part in parts.items():
        part.to_csv(PREPARED / f"{name}.csv", index=False, lineterminator="\n")
        print(f"{name}: {len(part)} строк, дефолты {part.target.mean():.2%}")
    print(f"Всего: {len(data)}, дефолтов: {data.target.sum()}")


if __name__ == "__main__":
    main()
