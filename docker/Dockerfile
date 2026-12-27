FROM python:3.12-slim AS python-base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    PATH="/opt/venv/bin:$PATH" OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
WORKDIR /service

FROM python-base AS api-deps
COPY docker/backend.txt .
RUN python -m venv /opt/venv && pip install -r backend.txt && pip check

FROM python-base AS runtime-base
# DVC запрашивает имя и домашний каталог по UID через getpwuid().
RUN groupadd --gid 10001 scoring \
    && useradd --uid 10001 --gid scoring --create-home --home-dir /home/scoring \
        --no-log-init --shell /usr/sbin/nologin scoring
ENV HOME=/home/scoring

FROM runtime-base AS backend
ARG SOURCE_SHA=local
ENV SOURCE_SHA=$SOURCE_SHA
COPY --from=api-deps /opt/venv /opt/venv
COPY app/*.py app/
COPY src/features.py src/runtime.py src/experiments.py src/device_test.py src/
COPY artifacts/model/pd01.json artifacts/model/*.joblib artifacts/model/
COPY artifacts/v3/model.json artifacts/v3/preprocessor.joblib artifacts/v3/
COPY artifacts/onnx_fp32/model.onnx artifacts/onnx_fp32/
COPY artifacts/onnx_int8/model.onnx artifacts/onnx_int8/
COPY artifacts/validation_onnx/manifest.json artifacts/validation_onnx/
USER 10001:10001
EXPOSE 8000
CMD ["uvicorn", "app.api:app", "--host", "0.0.0.0", "--port", "8000"]

FROM backend AS backend-gpu
USER root
RUN pip uninstall -y onnxruntime \
    && pip install 'onnxruntime-gpu[cuda,cudnn]==1.32.0' && pip check
ENV MODEL_DEVICE=cuda MODEL_VERSION=v3
USER 10001:10001

FROM python-base AS train-deps
COPY requirements.txt ./
RUN python -m venv /opt/venv \
    && pip install --index-url https://download.pytorch.org/whl/cpu torch==2.13.0 \
    && pip install -r requirements.txt && pip check

FROM runtime-base AS trainer
COPY --from=train-deps /opt/venv /opt/venv
ENV DVC_NO_ANALYTICS=1 DVC_SITE_CACHE_DIR=/home/scoring/.cache/dvc
RUN mkdir -p .dvc data/raw && printf '[core]\n    no_scm = true\n' > .dvc/config \
    && chown -R scoring:scoring /service
COPY --chown=10001:10001 .dvcignore dvc.yaml dvc.lock params.yaml requirements.txt ./
COPY --chown=10001:10001 data/raw/*.dvc data/raw/
COPY --chown=10001:10001 src/*.py src/
COPY docker/entrypoint.py /entrypoint.py
USER 10001:10001
RUN python -c "import os, pwd, pathlib; u = pwd.getpwuid(os.getuid()); assert u.pw_name == 'scoring' and u.pw_dir == os.environ['HOME']; pathlib.Path(os.environ['DVC_SITE_CACHE_DIR']).mkdir(parents=True, exist_ok=True)" \
    && dvc remote add --local -d shared /dvc-store
ENTRYPOINT ["python", "/entrypoint.py"]
CMD ["dvc", "pull", "-r", "shared"]

FROM trainer AS airflow
ARG SOURCE_SHA=local
ENV SOURCE_SHA=$SOURCE_SHA
USER root
RUN /usr/local/bin/python -m venv /opt/airflow \
    && /opt/airflow/bin/pip install apache-airflow==2.10.5 \
       --constraint https://raw.githubusercontent.com/apache/airflow/constraints-2.10.5/constraints-3.12.txt \
    && /opt/airflow/bin/pip check
COPY app/*.py app/
COPY dags/*.py dags/
COPY scripts/check_airflow.py scripts/check_retraining.py scripts/
COPY tests/sample.json tests/
COPY retrain.yaml ./
ENV AIRFLOW_HOME=/home/scoring/airflow AIRFLOW__CORE__DAGS_FOLDER=/service/dags \
    AIRFLOW__CORE__LOAD_EXAMPLES=False AIRFLOW__CORE__DAGS_ARE_PAUSED_AT_CREATION=False \
    AIRFLOW__CORE__EXECUTOR=SequentialExecutor PATH="/opt/airflow/bin:$PATH"
USER 10001:10001
RUN mkdir -p /home/scoring/airflow /service/artifacts/retraining
ENTRYPOINT ["/opt/airflow/bin/airflow"]
CMD ["standalone"]

FROM alpine:3 AS web-files
WORKDIR /site
COPY frontend/index.html frontend/app.js frontend/style.css ./
RUN test -s index.html && test -s app.js && test -s style.css

FROM nginx:alpine AS frontend
COPY --from=web-files /site/ /usr/share/nginx/html/
COPY frontend/default.conf.template /etc/nginx/templates/default.conf.template
ENV BACKEND_URL=http://backend:8000
EXPOSE 80
