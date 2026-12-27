from sklearn.compose import ColumnTransformer
from sklearn.ensemble import RandomForestClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline, make_pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from src.features import CATEGORIES, FEATURES


def build_pipeline(classifier):
    numeric_features = [column for column in FEATURES if column not in CATEGORIES]
    numeric_pipeline = make_pipeline(SimpleImputer(strategy="median"), StandardScaler())
    categorical_pipeline = make_pipeline(
        SimpleImputer(strategy="most_frequent"),
        OneHotEncoder(handle_unknown="ignore"),
    )
    preprocessor = ColumnTransformer(transformers=[
        ("numeric", numeric_pipeline, numeric_features),
        ("categorical", categorical_pipeline, CATEGORIES),
    ])
    return Pipeline([
        ("preprocessor", preprocessor),
        ("model", classifier),
    ])


def candidates(seed, options):
    logistic = LogisticRegression(
        max_iter=options["max_iter"], class_weight="balanced", random_state=seed
    )
    forest = RandomForestClassifier(
        n_estimators=options["n_estimators"],
        max_depth=options["max_depth"],
        min_samples_split=options["min_samples_split"],
        min_samples_leaf=options["min_samples_leaf"],
        class_weight="balanced",
        random_state=seed,
        n_jobs=1,
    )

    return {
        "logistic": build_pipeline(logistic),
        "forest": build_pipeline(forest),
    }
