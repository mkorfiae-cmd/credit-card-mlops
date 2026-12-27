# Кредитный скоринг · доставка и эксплуатация модели

Сервис оценивает вероятность дефолта по кредитной карте в следующем месяце. Он принимает 23 признака клиента и его платёжной истории, возвращает вероятность, класс и версию модели. Это учебный прогноз. Решение о выдаче кредита сервис не принимает.

[Быстрый запуск](#быстрый-запуск) · [Тестирование и скриншоты](docs/testing.md) · [Архитектура](docs/architecture.md) · [Результаты измерений](reports/benchmark.md) · [Инциденты и откат](docs/runbook.md)

## Как устроен проект

- **Данные и модели.** DVC хранит снимок UCI, разбиения и артефакты обучения. В Git находятся [описание конвейера](dvc.yaml) и [контрольные суммы](dvc.lock). На тестовой выборке из 4 046 заявок модель `v3` показала ROC-AUC **0,7798**. Вариант ONNX FP32 дал те же классы, что и исходная нейросеть.
- **Сервис.** FastAPI обслуживает запросы к модели. Через Docker Compose можно запустить веб-форму. В Minikube проверены обновление модели, откат и автоматическое масштабирование.
- **Мониторинг и переобучение.** Grafana показывает метрики Prometheus и логи Loki. Alertmanager сообщает о сбоях. Если доля изменившихся столбцов в отчёте Evidently достигает 10%, скрипт ставит задачу в очередь Airflow. Кандидат проходит проверку и сохраняется в DVC отдельно от действующей модели.

[Scoring CI](.github/workflows/ci.yml) проверяет код и конфигурации без облачных ключей. Для Yandex Cloud подготовлены [Terraform](infra), [манифесты Kubernetes](k8s) и [сценарий доставки](.github/workflows/delivery.yml). Из-за отсутствия доступа к облачной инфраструктуре ресурсы не создавались, развёртывание в staging и production не проверялось. Облачная доставка по умолчанию отключена. [Границы проверки](docs/testing.md#границы-проверки).

## Быстрый запуск

Для локального API нужны **Windows PowerShell 5.1, Git и Python 3.12 x64**. Для вычислений достаточно CPU. Для веб-формы дополнительно понадобится Docker Desktop в режиме Linux containers.

### 1. Создать окружение

Откройте PowerShell в папке, где хотите разместить проект. Если репозиторий уже клонирован, перейдите в его корень и пропустите первые две команды.

```powershell
git clone https://github.com/mkorfiae-cmd/credit-card-mlops.git
Set-Location .\credit-card-mlops

py -3.12 -m venv .venv-05
$Py = (Resolve-Path .\.venv-05\Scripts\python.exe).Path
& $Py -m pip install --upgrade pip
& $Py -m pip install --index-url https://download.pytorch.org/whl/cpu torch==2.13.0
& $Py -m pip install -r requirements.txt
& $Py -m pip check
```

Если окружение уже создано, достаточно заново задать `$Py` из корня проекта. Отдельная активация окружения не нужна.

### 2. Получить данные и модели

[Скачайте credit-card-dvc-store.zip с Google Drive](https://drive.google.com/file/d/11Hobok3XZ4H8XuygjOpMGuckUZVi5Axh/view?usp=sharing) и сохраните его **рядом с папкой репозитория**. Архив содержит исходные данные, готовые разбиения, модели и результаты проверки ONNX. Повторное обучение для запуска не требуется.

**SHA-256 архива** · 5 415 582 байта

```text
8aaae71484524c02e352e1857f55a584feefd22b49be469e3ba9b2da8f27f133
```

Из корня проекта проверьте контрольную сумму перед распаковкой. Если папка `..\credit-card-dvc-store` уже подготовлена, пропустите этот блок.

```powershell
$Zip = Resolve-Path ..\credit-card-dvc-store.zip -ErrorAction Stop
$Expected = '8aaae71484524c02e352e1857f55a584feefd22b49be469e3ba9b2da8f27f133'
if ((Get-FileHash -LiteralPath $Zip -Algorithm SHA256).Hash -ne $Expected) {
    throw 'SHA-256 не совпадает. Скачайте архив повторно.'
}
Expand-Archive -LiteralPath $Zip -DestinationPath .. -ErrorAction Stop
```

В архиве уже есть папка `credit-card-dvc-store`. После распаковки путь от корня проекта должен быть `..\credit-card-dvc-store\files\md5`. Подключите это хранилище к новому клону и восстановите версию из Git.

```powershell
$Store = (Resolve-Path ..\credit-card-dvc-store -ErrorAction Stop).Path
& $Py -m dvc remote add --local -d shared $Store
& $Py -m dvc pull -r shared
if ($LASTEXITCODE) { throw 'Проверьте путь к хранилищу DVC' }
& $Py -m dvc status
```

Ожидаемый результат — `Data and pipelines are up to date.` Если хранилище уже подключено, посмотрите его имя через `& $Py -m dvc remote list`. Пропустите `remote add` и используйте существующее имя вместо `shared` в команде `pull`.

### 3. Запустить API

```powershell
$env:MODEL_VERSION = 'v3'
$env:MODEL_DEVICE = 'cpu'
$env:OMP_NUM_THREADS = '1'
$env:OPENBLAS_NUM_THREADS = '1'
& $Py -m uvicorn app.api:app --host 127.0.0.1 --port 8000
```

Откройте [Swagger UI](http://127.0.0.1:8000/docs) → **POST /predict** → **Try it out**. Вставьте содержимое [тестовой заявки](tests/sample.json) и нажмите **Execute**. При успешном ответе появятся HTTP 200 и поля `prediction`, `probability` и `model_version`. Для остановки нажмите **Ctrl+C**.

### 4. Открыть веб-форму через Docker Compose

Этот шаг нужен только для работы с формой. Сначала остановите Uvicorn, чтобы освободить порт 8000.

```powershell
$env:MODEL_VERSION = 'v3'
docker compose up -d --build --wait backend frontend
```

Откройте [форму кредитного скоринга](http://127.0.0.1:8080), оставьте пример заявки и нажмите **Рассчитать вероятность**. После работы выполните `docker compose down`.

## Дальнейшая проверка

[Руководство по тестированию](docs/testing.md) содержит команды, ожидаемые результаты и скриншоты. Можно сразу перейти к [A/B и Evidently](docs/testing.md#evidently), [Kubernetes](docs/testing.md#kubernetes), [Grafana и инцидентам](docs/testing.md#monitoring), [Airflow и восстановлению из DVC](docs/testing.md#airflow) или [полному прогону](docs/testing.md#full-cycle). Для исследования данных откройте [ноутбук EDA](notebooks/eda.ipynb).
