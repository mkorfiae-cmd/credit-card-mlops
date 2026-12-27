import os
from contextlib import asynccontextmanager
from time import perf_counter
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, ConfigDict

from app.cache import CACHE, PredictionCache
from app.telemetry import ACTIVE, PROBABILITY, READY, event, record, refresh_window
from app.model_handler import OnnxScorer, Scorer
from src.features import FEATURES, MODELS
from src.experiments import EventStore, assign


class Application(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    LIMIT_BAL: int
    SEX: int
    EDUCATION: int
    MARRIAGE: int
    AGE: int

    PAY_0: int
    PAY_2: int
    PAY_3: int
    PAY_4: int
    PAY_5: int
    PAY_6: int

    BILL_AMT1: int
    BILL_AMT2: int
    BILL_AMT3: int
    BILL_AMT4: int
    BILL_AMT5: int
    BILL_AMT6: int

    PAY_AMT1: int
    PAY_AMT2: int
    PAY_AMT3: int
    PAY_AMT4: int
    PAY_AMT5: int
    PAY_AMT6: int


class Prediction(BaseModel):
    prediction: int
    probability: float
    model_version: str


def setup_experiment(state, version):
    state.experiment = os.getenv("EXPERIMENT_ID")
    state.salt = os.getenv("EXPERIMENT_SALT")
    state.candidate = None
    if not state.experiment:
        return
    if version != "pd01":
        raise ValueError("Для сравнения основной моделью должна быть pd01")
    if not state.salt:
        raise ValueError("Для A/B нужна переменная EXPERIMENT_SALT")

    state.store = EventStore(os.environ["EVENT_DB"])
    try:
        state.candidate = OnnxScorer(MODELS.parent, "v3")
    except Exception as exc:
        event("model_load_failed", version="v3", error=type(exc).__name__)
        raise


@asynccontextmanager
async def lifespan(application: FastAPI):
    version = os.getenv("MODEL_VERSION", "pd01")
    state = application.state
    state.cache = PredictionCache(Application.model_json_schema())
    setup_experiment(state, version)
    scorer = None
    try:
        if version == "pd01":
            scorer = Scorer(MODELS)
        else:
            scorer = OnnxScorer(MODELS.parent, version)
    except Exception as exc:
        event("model_load_failed", version=version, error=type(exc).__name__)
    READY.set(int(scorer is not None))
    ACTIVE.labels(version).set(int(scorer is not None))
    state.scorer = scorer
    try:
        yield
    finally:
        state.cache.close()
        READY.set(0)
        ACTIVE.labels(version).set(0)
        if isinstance(scorer, OnnxScorer):
            scorer.engine.close()
        if state.candidate is not None:
            state.candidate.engine.close()


app = FastAPI(title="Credit card scoring", lifespan=lifespan)


@app.middleware("http")
async def request_metadata(request: Request, call_next):
    started = perf_counter()
    request_id = str(uuid4())
    request.state.request_id = request_id
    try:
        response = await call_next(request)
    except Exception:
        record(request, request_id, 500, perf_counter() - started)
        raise
    duration = perf_counter() - started
    record(request, request_id, response.status_code, duration)
    response.headers["X-Request-ID"] = request_id
    if hasattr(request.state, "cache_result"):
        response.headers["X-Cache"] = request.state.cache_result
    response.headers["X-Revision"] = os.getenv("SOURCE_SHA", "local")
    scorer = getattr(request.state, "selected_model", request.app.state.scorer)
    if hasattr(scorer, "model_hash"):
        response.headers["X-Model-Hash"] = scorer.model_hash
    response.headers["X-Duration-Ms"] = f"{duration * 1000:.3f}"
    return response


@app.get("/metrics", include_in_schema=False)
def metrics():
    refresh_window()
    return Response(generate_latest(), headers={"Content-Type": CONTENT_TYPE_LATEST})


def get_scorer(request: Request):
    scorer = request.app.state.scorer
    if scorer is None:
        raise HTTPException(status_code=503, detail="Модель недоступна")
    return scorer


@app.get("/health/live")
def liveness():
    return {"status": "alive"}


@app.get("/health/ready")
def readiness(request: Request):
    return {"status": "ready", "model_version": get_scorer(request).version}


@app.get("/model/info")
def model_info(request: Request):
    model = get_scorer(request)
    return {"model_version": model.version, "threshold": model.threshold,
            "experiment_enabled": bool(request.app.state.experiment),
            "sha": os.getenv("SOURCE_SHA", "local"),
            "model_hash": getattr(model, "model_hash", None),
            "processor_hash": getattr(model, "processor_hash", None),
            "features": FEATURES, "engine": model.backend, "device": getattr(model, "device", "cpu")}


@app.post("/predict", response_model=Prediction)
def predict(data: Application, request: Request):
    primary = get_scorer(request)
    state = request.app.state
    values = data.model_dump()
    request_id = request.state.request_id
    model, arm = primary, "main"

    def score():
        result, status = state.cache.predict(model, values, state.experiment, arm)
        request.state.cache_result = status
        CACHE.labels(status).inc()
        return result

    if state.experiment:
        subject = request.headers.get("X-Subject-ID", "")
        if not subject.strip():
            raise HTTPException(422, "Missing X-Subject-ID")
        arm = assign(subject, state.experiment, state.salt)
        model = primary if arm == "A" else state.candidate
        # Заголовок ответа должен указывать на модель, которая выдала прогноз.
        request.state.selected_model = model
        request.state.version = model.version
        # В A/B сохраняем событие и при попадании в кеш.
        result = state.store.score(model, values, request_id, state.experiment, arm, predict=score)
    else:
        result = score()

    # Считаем только прогнозы, возвращённые пользователю.
    PROBABILITY.labels(result["model_version"]).observe(result["probability"])
    return result
