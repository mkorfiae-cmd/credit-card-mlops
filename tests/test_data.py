import pandas as pd
import pytest

from src.features import FEATURES, LABEL, RAW, clean_features, load_params
from src.prepare_data import prepare, split_data


@pytest.fixture(scope="module")
def raw():
    return pd.read_csv(RAW)


def test_cleanup(raw):
    sample = raw.iloc[:3].copy()
    sample["EDUCATION"] = [0, 5, 6]
    sample["MARRIAGE"] = 0
    inputs = clean_features(sample)
    assert list(inputs.columns) == FEATURES
    assert len(FEATURES) == 23
    assert not {"ID", LABEL, "target"}.intersection(inputs)
    assert inputs.EDUCATION.eq(4).all() and inputs.MARRIAGE.eq(3).all()
    pd.testing.assert_frame_equal(inputs, clean_features(inputs))


def test_bad_input(raw):
    sample = raw.head(20)
    for broken in (
        sample.drop(columns="AGE"), sample.assign(AGE="oops"),
        sample.assign(AGE=float("nan")), sample.assign(ID=1),
        sample.assign(**{LABEL: 2}),
    ):
        with pytest.raises(ValueError):
            prepare(broken)


def test_split(raw):
    params = load_params()
    data = prepare(raw)
    assert len(data) == 30000 and data.target.sum() == 6636
    parts = split_data(data, params["seed"], **params["split"])
    repeat = split_data(data, params["seed"], **params["split"])
    joined = pd.concat(parts, names=["part"]).reset_index()
    assert joined.ID.is_unique and set(joined.ID) == set(raw.ID)
    assert joined.groupby(FEATURES)["part"].nunique().max() == 1
    for name, size in dict(train=18900, validation=4050, test=4050, reserve=3000).items():
        assert abs(len(parts[name]) - size) < 100
        assert abs(parts[name].target.mean() - data.target.mean()) < 0.01
        assert parts[name].ID.equals(repeat[name].ID)
