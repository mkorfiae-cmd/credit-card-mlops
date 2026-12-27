# Тестирование кредитного скоринга

[Быстрый запуск](../README.md#быстрый-запуск) · [Архитектура](architecture.md) · [Измерения](../reports/benchmark.md) · [Восстановление после сбоев](runbook.md)

Для проверки отдельных компонентов пройдите разделы 1–7. Для проверки чистого клона сразу перейдите к [автоматическому прогону](#full-cycle). Скриншоты показывают локальный запуск 27.12.2026. В другом запуске идентификаторы, время и задержки будут отличаться.

| Что проверить | Признак успешной проверки |
|---|---|
| [API и модель](#api) | Прогноз соответствует версии и порогу модели |
| [Нагрузка, A/B и Evidently](#evidently) | Есть отчёты для резерва и искусственного сдвига |
| [Docker и Redis](#compose) | Прямой вызов и прокси дают одинаковый ответ, кеш обслуживает повторный запрос |
| [Kubernetes](#kubernetes) | Выполнены обновление, откат и масштабирование |
| [Мониторинг и инциденты](#monitoring) | Приходят уведомления `firing` и `resolved`, API восстанавливается |
| [Airflow и DVC](#airflow) | Кандидат связан с окном дрейфа, восстановлен и выполнил прогноз |
| [CI и облачные конфигурации](#ci) | Проверки проходят без создания облачных ресурсов |

Выполняйте команды из **корня репозитория** в Windows PowerShell. Если в новом терминале переменная `$Py` не задана, выполните `$Py = (Resolve-Path .\.venv-05\Scripts\python.exe).Path`. Если команда завершилась ошибкой, исправьте её до перехода к следующему шагу. Для работы с моделями сначала восстановите DVC по [инструкции](../README.md#быстрый-запуск).

<a id="api"></a>

## 1. Проверить API и модель

Запустите Uvicorn по README. В [Swagger UI](http://127.0.0.1:8000/docs) откройте **POST /predict → Try it out**. Отправьте [пример заявки](../tests/sample.json). Поля `prediction`, `probability` и `model_version` видны в **Server response → Response body**.

![Swagger UI с маршрутами проверки готовности, версии и прогноза](screenshots/01_swagger_ui.png)

![Ответ на тестовую заявку. HTTP 200, класс 1, вероятность 0,674793 и версия v3](screenshots/02_swagger_prediction.png)

Во втором терминале проверьте готовность модели, порог классификации и метрику `scoring_ready`.

```powershell
$Api = 'http://127.0.0.1:8000'
Invoke-RestMethod "$Api/health/ready"
$Info = Invoke-RestMethod "$Api/model/info"
$Info | Select-Object model_version,threshold,engine,device,model_hash
$Result = Invoke-RestMethod -Uri "$Api/predict" -Method Post -ContentType 'application/json' -InFile .\tests\sample.json
$Result
if ($Result.model_version -ne 'v3' -or $Result.prediction -ne [int]($Result.probability -ge $Info.threshold)) { throw 'Проверьте версию и порог' }
(Invoke-WebRequest -UseBasicParsing "$Api/metrics").Content -split "\n" | Select-String '^scoring_ready '
```

У готового сервиса `scoring_ready` равна 1. Для заявки без обязательного поля ожидается HTTP 422. Если модель не загрузилась, `/health/live` остаётся доступен, а `/health/ready` возвращает 503. Варианты `MODEL_VERSION` — `pd01`, `v3` и `v3-int8`. При смене версии перезапустите Uvicorn.

Остановите Uvicorn сочетанием **Ctrl+C**. В терминале для дальнейших проверок сбросьте параметры, которые могут изменить поведение тестов.

```powershell
$Py = (Resolve-Path .\.venv-05\Scripts\python.exe).Path
Remove-Item Env:MODEL_VERSION,Env:EXPERIMENT_ID,Env:REDIS_HOST -ErrorAction SilentlyContinue
& $Py -m pytest -q -rs
if ($LASTEXITCODE) { throw 'Есть ошибки тестов' }
& $Py -m dvc status
```

Проверьте число пропущенных тестов в выводе `pytest -rs`. Для проверок манифестов требуется kubectl. DVC должен сообщить `Data and pipelines are up to date.`

<details>
<summary>Повторить анализ данных или обучение</summary>

После `dvc pull` откройте [ноутбук EDA](../notebooks/eda.ipynb) в VS Code с расширениями Python и Jupyter. Выберите ядро `.venv-05` и нажмите **Run All**. Для исходного снимка ожидается матрица признаков 18 902 × 23 и успешная проверка `assert_frame_equal`.

Для повторного обучения используйте отдельную копию репозитория с настроенным DVC. Если доступны только исходные данные, загрузите `& $Py -m dvc pull -r shared data/raw/UCI_Credit_Card.csv.dvc` и выполните `& $Py -m dvc repro`. Для принудительного пересчёта всех стадий используйте `& $Py -m dvc repro --force`. При этом изменятся результаты замеров и может обновиться `dvc.lock`. Для сравнения с опубликованными числами используйте исходный архив.

</details>

<a id="evidently"></a>

## 2. Измерить нагрузку и проверить дрейф

### Окружение мониторинга

Evidently и Locust используют отдельное окружение с [собственными зависимостями](../requirements-monitor.txt). Если оба окружения уже созданы, в новом терминале повторите только строки, задающие `$Py` и `$Monitor`.

```powershell
$Py = (Resolve-Path .\.venv-05\Scripts\python.exe).Path
py -3.12 -m venv .venv-monitor
$Monitor = (Resolve-Path .\.venv-monitor\Scripts\python.exe).Path
& $Monitor -m pip install -r requirements-monitor.txt
& $Monitor -m pip check
```

### Нагрузка и A/B

Без `--cluster` скрипт запускает временный API на порту 18081. Освободите порт перед проверкой. Результаты Locust сохраняются в `artifacts/load`.

```powershell
& $Py scripts/check_k8s.py --version v3
& $Py -m src.replay
& $Monitor -m src.drift
if ($LASTEXITCODE) { throw 'Проверьте запуск replay и окружение мониторинга' }

$WindowId = (Get-Content .\artifacts\monitoring\latest -Raw).Trim()
$ReportDir = Join-Path .\artifacts\monitoring $WindowId
Get-Content (Join-Path $ReportDir 'report.json') -Raw
```

В контрольном запуске Locust выполнил 4 127 запросов без ошибок. Для 3 135 запросов `/predict` время ответа p95 составило 41 мс. Отдельная проверка A/B сопоставила метки со всеми 3 003 заявками. В группе B задержка p95 была ниже, но 95%-е интервалы для разницы ROC-AUC, recall и F1 включали ноль. Преимущество по качеству не установлено.

### Отчёты Evidently

```powershell
Start-Process (Join-Path $ReportDir 'observed.html')
Start-Process (Join-Path $ReportDir 'shifted.html')
Start-Process (Join-Path $ReportDir 'concept.html')
```

| Отчёт | Ожидаемый результат |
|---|---|
| `observed.html` | В резерве Evidently не обнаружил дрейф столбцов. Решение `stable` |
| `shifted.html` | Изменились распределения `AGE`, `LIMIT_BAL` и оценки `risk`. Доля составила 3/24 = 12,5% |
| `concept.html` | Признаки сохранены, связь с целевой переменной изменилась. Проверяйте `synthetic.concept.conditional_change` в JSON |

**Почему в обоих отчётах написано «Dataset Drift is NOT detected»?** Порог сводки Evidently равен 50%. В [правилах переобучения](../retrain.yaml) порог составляет 10%. Обычная команда проверяет резерв. Событие по искусственному сдвигу создаётся отдельно в [разделе Airflow](#airflow). Дополнительные тесты KS и χ² в консоли могут дать другие результаты, поскольку используют собственные критерии.

![Резервная выборка. Дрейф не обнаружен ни в одном из 24 столбцов](screenshots/04_evidently_observed.png)

![Искусственный сдвиг. Evidently выделил три изменившихся столбца](screenshots/03_evidently_shifted.png)

Подробнее о методике см. [сравнение моделей](../reports/benchmark.md#резервная-выборка-и-проверка-дрейфа). Для A/B на собственном стенде нужны `MODEL_VERSION=pd01`, `EXPERIMENT_ID`, защищённая `EXPERIMENT_SALT`, `EVENT_DB` и заголовок `X-Subject-ID`.

<a id="compose"></a>

## 3. Проверить Docker Compose и Redis

Запустите Docker Desktop в режиме Linux containers. Порты 8000 и 8080 должны быть свободны. Для локального хранилища задайте `DVC_STORE_PATH` и уберите облачный адрес из текущего сеанса.

```powershell
$env:DVC_STORE_PATH = (Resolve-Path ..\credit-card-dvc-store).Path
Remove-Item Env:DVC_REMOTE_URL -ErrorAction SilentlyContinue
$env:MODEL_VERSION = 'v3'
docker compose up -d --build --wait backend frontend
docker compose ps --format "table {{.Service}}\t{{.Status}}\t{{.Ports}}"
Invoke-RestMethod 'http://127.0.0.1:8080/api/health/ready'
```

Откройте [веб-форму](http://127.0.0.1:8080) и нажмите **Рассчитать вероятность**. На исходной заявке результат совпадает с ответом Swagger с учётом округления.

![Контейнеры backend и frontend. Проверка готовности backend пройдена](screenshots/05_docker_compose.png)

![Прогноз модели v3 в веб-форме. Вероятность дефолта 67,48%](screenshots/06_frontend.png)

Остановите ручной запуск. Проверка Compose использует временные порты 18000 и 18080. Если Airflow уже работает, сначала завершите его проверку и остановите контейнер.

```powershell
docker compose down
& $Py scripts/check_compose.py
if ($LASTEXITCODE) { throw 'Проверка Docker Compose завершилась ошибкой' }
& $Py scripts/check_redis.py
```

Ожидаются `COMPOSE CHECK PASSED` и `Redis check passed`. Первый скрипт сравнивает прогнозы напрямую и через прокси до и после перезапуска. Второй проверяет пропуск и попадание в кеш для `pd01` и `v3`, затем повторяет запрос после остановки Redis.

Чтобы оставить сервис с Redis запущенным после проверки, задайте разные секретные значения для переменных окружения `REDIS_PASSWORD` и `CACHE_KEY_SECRET`. Используйте `docker compose -f docker-compose.yml -f docker-compose.redis.yml up -d --build`. При остановке укажите те же два файла с командой `down`.

<a id="kubernetes"></a>

## 4. Развернуть Kubernetes и проверить откат

### Установка Minikube и Helm в Windows

В PowerShell установите только те инструменты, которых ещё нет на компьютере. Если оба уже установлены, сразу проверьте версии.

```powershell
winget install Kubernetes.minikube
winget install Helm.Helm
```

После установки откройте новое окно PowerShell. Если работаете во встроенном терминале VS Code, перезапустите VS Code, чтобы обновился `PATH`. Проверьте все три команды до запуска кластера.

```powershell
minikube version
helm version
kubectl version --client
```

В выводе должны появиться версии Minikube и Helm, а для kubectl — строка `Client Version`. Для этой проверки подключение к кластеру не требуется. Если PowerShell не находит `kubectl`, установите его командой `winget install Kubernetes.kubectl`, откройте новый терминал и повторите проверку.

### Запуск кластера

Откройте корень проекта в PowerShell. Убедитесь, что Docker Desktop работает в режиме Linux containers и оба Python-окружения созданы. Скрипт сам запускает профиль `credit-lab` с драйвером Docker. Во время проверки он меняет число реплик и версию модели. Оставьте порт 18081 свободным.

При первом запуске используйте `--cluster`. Если кластер уже запущен с теми же образами и исходной моделью pd01, повторите нагрузочный тест командой `& $Py scripts/check_k8s.py --cluster --reuse`. Она применяет локальные манифесты без пересборки образов. Не запускайте две проверки одновременно. Перед повтором сохраните нужные CSV из `artifacts/load`, поскольку Locust записывает результаты под теми же именами.

На локальном стенде Locust обращается к `/api/model/info` и `/api/predict` через Ingress и frontend. В CSV они обозначены как `/model/info` и `/predict` для сравнения с прямым вызовом FastAPI. При ошибке сначала откройте `<этап>_failures.csv` и `<этап>_stats.csv`. В первом файле указаны HTTP-ошибки по маршрутам, во втором — число запросов и задержки.

```powershell
$Py = (Resolve-Path .\.venv-05\Scripts\python.exe).Path
& $Py scripts/check_k8s.py --cluster
if ($LASTEXITCODE) { throw 'Откройте отчёты в artifacts/load' }
kubectl --context credit-lab get nodes
kubectl --context credit-lab -n scoring-local get pods,svc,ingress,hpa
```

Скрипт сравнивает одну и две реплики, обновляет `pd01` до `v3`, откатывает версию и проверяет изоляцию Pod с некорректной моделью. В конце HPA увеличивает число реплик под нагрузкой и возвращает его к одной. Дождитесь `Minikube checks passed`. Оставьте кластер работающим для мониторинга.

![Узел credit-lab готов. В scoring-local работают backend, frontend, Ingress и HPA](screenshots/07_kubernetes.png)

<a id="monitoring"></a>

## 5. Проверить мониторинг и восстановление

### Метрики и журналы

Установите Prometheus, Grafana, Loki и Alertmanager в кластер Minikube `credit-lab`. Дождитесь сообщения `Monitoring installed in credit-lab` и проверьте готовность Pod.

```powershell
& $Py scripts/check_monitoring.py
kubectl --context credit-lab -n scoring-observe get pods,svc
```

### Вход в Grafana на локальном стенде

После установки мониторинга откройте отдельный терминал PowerShell и оставьте его работающим.

```powershell
kubectl --context credit-lab -n scoring-observe port-forward --address 127.0.0.1 service/scoring-grafana 13000:80
```

Откройте [Grafana](http://127.0.0.1:13000/login). Для локального профиля `credit-lab` и пространства имён `scoring-local` скрипт `scripts/check_monitoring.py` задаёт **логин `admin` и пароль `admin`**. Если Grafana предложит сменить пароль при первом входе, на локальном стенде можно выбрать `Skip`.

Перейдите на [дашборд «Кредитный скоринг»](http://127.0.0.1:13000/d/credit-scoring/kreditnyj-skoring) и выберите `scoring-local`. Проверьте версию модели и логи backend. Если после перезапуска Grafana туннель закрылся, повторите команду выше.

Используйте `admin/admin` только на своём компьютере. Не открывайте этот порт для других устройств. В staging и production используйте отдельные учётные данные.

Выберите интервал, в котором шла нагрузка. Если мониторинг впервые установлен после проверки кластера, прошлых измерений может не быть. При готовом стенде с `pd01` можно повторить `& $Py scripts/check_k8s.py --cluster --reuse`. В панели **Журнал запросов и ошибок** найдите запись по `request_id` из заголовка `X-Request-ID`.

![Grafana. Запросы в секунду, время ответа p95, версии модели, CPU и память](screenshots/08_grafana_dashboard.png)

![Loki в Grafana. Маршрут, статус, версия модели и идентификатор запроса](screenshots/09_grafana_logs.png)

### Моделирование отказа backend и ошибки загрузки модели

**Предупреждение.** Следующая команда временно прерывает работу backend в `credit-lab/scoring-local`. Запускайте эту проверку только на изолированном тестовом стенде. Дождитесь завершения восстановления. Если процесс остановился с ошибкой, сверьтесь с [инструкцией по откату](runbook.md#откат).

```powershell
& $Py scripts/check_monitoring.py --incidents
kubectl --context credit-lab -n scoring-observe logs deployment/test-channel --since=30m |
    Where-Object { $_ -match '^\{' } |
    ForEach-Object { $_ | ConvertFrom-Json } |
    Format-Table alert, state, namespace, start, end -AutoSize
kubectl --context credit-lab -n scoring-local get pods,hpa
```

| Оповещение | Действие скрипта | Подтверждение восстановления |
|---|---|---|
| `ScoringUnavailable` | Временно убирает HPA и уменьшает число реплик backend до нуля | Возвращены реплики и HPA, прогноз снова доступен |
| `ScoringModelLoadFailed` | Задаёт `MODEL_VERSION=invalid` | Выполнен откат к рабочей ревизии |

Для каждого события сверьте `firing` и `resolved` с одинаковыми `start` и `namespace`. В `artifacts/load/ScoringUnavailable.json` и `artifacts/load/ScoringModelLoadFailed.json` поле `probe` содержит HTTP 200, идентификатор запроса и исходную версию. В показанном запуске обе проверки вернули `pd01`. Статус 204 в журнале приёмника означает доставку уведомления.

![Grafana во время двух сбоев. Разрыв в готовности и Pod с версией invalid](screenshots/10_grafana_incidents.png)

![Журнал приёмника Alertmanager. Обе тревоги открыты и затем сняты](screenshots/11_alertmanager.png)

### Отдельная проверка доли ошибок

Третий [сценарий ScoringErrors](runbook.md#проверка-на-локальном-стенде) создаёт изолированную копию backend, вызывает ошибки 503 и проверяет снятие тревоги. Результат записывается в `artifacts/load/ScoringErrors.json`.

```powershell
& $Py scripts/check_errors.py
```

После проверок закройте туннель Grafana сочетанием **Ctrl+C**. Если кластер больше не нужен, выполните `minikube stop -p credit-lab`. Для следующего раздела оставьте Docker Desktop запущенным.

<a id="airflow"></a>

## 6. Проверить цепочку Evidently → Airflow → DVC

Нужны [окно replay и отчёт Evidently](#evidently), локальное хранилище рядом с репозиторием и свободный порт 18080. Используйте один и тот же клон и коммит от создания окна до проверки кандидата. Для независимого повтора с чистыми очередями используйте новый клон.

### Запуск Airflow

В корне проекта откройте PowerShell. Локальный сценарий отключает передачу кандидатов в GitHub. Airflow и мониторинг обмениваются событиями через `artifacts/retraining`.

```powershell
$Py = (Resolve-Path .\.venv-05\Scripts\python.exe).Path
$Monitor = (Resolve-Path .\.venv-monitor\Scripts\python.exe).Path
$env:DVC_STORE_PATH = (Resolve-Path ..\credit-card-dvc-store).Path
$env:SOURCE_SHA = git rev-parse HEAD
if ($LASTEXITCODE) { throw 'Запускайте Airflow из Git-клона' }
$env:COMPOSE_DISABLE_ENV_FILE = '1'
Remove-Item Env:DELIVERY_REPOSITORY,Env:DELIVERY_TOKEN,Env:RELEASE_SIGNING_KEY,Env:DVC_REMOTE_URL,Env:RETRAIN_HOME -ErrorAction SilentlyContinue
docker compose -f docker-compose.airflow.yml up -d --build
docker compose -f docker-compose.airflow.yml ps
```

Когда веб-сервер запустится, проверьте планировщик и базу метаданных. Если соединение пока недоступно, посмотрите `docker compose -f docker-compose.airflow.yml logs --tail 50 airflow` локально и повторите проверку готовности.

```powershell
Invoke-RestMethod 'http://127.0.0.1:18080/health'
docker compose -f docker-compose.airflow.yml exec airflow airflow dags list
docker compose -f docker-compose.airflow.yml exec airflow airflow dags list-import-errors
```

Ожидаются `healthy` для `scheduler` и `metadatabase`, три DAG с `is_paused=False` и `No data found` в списке ошибок импорта. SQLite и SequentialExecutor используются для локального запуска.

<a id="airflow-login"></a>

### Как получить пароль Airflow

Откройте [Airflow](http://127.0.0.1:18080). В локальном контейнере Airflow работает в режиме `standalone`. Имя пользователя — `admin`. После инициализации прочитайте сгенерированный пароль в своём терминале.

```powershell
docker compose -f docker-compose.airflow.yml exec -T airflow cat /home/scoring/airflow/standalone_admin_password.txt
```

Скопируйте значение в поле **Password** и нажмите **Sign In**. Если файл ещё не появился, дождитесь готовности сервисов. Не добавляйте пароль в Git, отчёты или скриншоты. У Grafana отдельная учётная запись.

### Создать события

Вручную создайте событие о поступлении данных. Затем запустите Evidently для выборки с искусственным сдвигом признаков. Планировщик должен забрать оба события самостоятельно. Не нажимайте **Trigger DAG** и не запускайте `--consume` вручную.

```powershell
docker compose -f docker-compose.airflow.yml exec -T airflow /opt/venv/bin/python -m src.retrain data --enqueue
if ($LASTEXITCODE) { throw 'Событие data не создано' }
& $Monitor -m src.drift --simulate-drift
if ($LASTEXITCODE) { throw 'Проверьте окно src.replay и окружение мониторинга' }
$WindowId = (Get-Content .\artifacts\monitoring\latest -Raw).Trim()
$Report = Get-Content ".\artifacts\monitoring\$WindowId\report.json" -Raw | ConvertFrom-Json
$Report.retraining | ConvertTo-Json -Depth 4
```

Для нового окна ожидается `queued` с причиной `feature_drift`. Для моделирования дрейфа скрипт увеличивает `AGE` на 25 лет и умножает `LIMIT_BAL` на 3 в копии резервной выборки. Доля сдвинувшихся столбцов с учётом `risk` равна 0,125 при пороге 0,10. Появляется файл `artifacts/retraining/inbox/drift/shifted-<окно>.json`. Повтор того же события может вернуть `duplicate`.

### Проверить задачи в интерфейсе

На странице **DAGs** откройте **Grid** и проверьте задачу `evaluate_candidate`. Обновляйте страницу через **Auto-refresh** или **F5**. Для пустой очереди Airflow показывает `skipped`, при этом весь запуск может иметь статус `success`.

| DAG | Расписание | Что проверить |
|---|---|---|
| `credit_retrain_schedule` | Раз в сутки | Подготовка кандидата на исходном снимке |
| `credit_retrain_data` | Каждые 5 минут | При совпадении с уже подготовленным снимком допустим `duplicate` с `previous=prepared` |
| `credit_retrain_drift` | Каждые 5 минут | Обработано нужное окно и подготовлен отдельный кандидат |

![Airflow. Три активных DAG, последние задачи завершились успешно](screenshots/12_airflow_dags.png)

![Grid для credit_retrain_drift. Выбран интервал 00:35 UTC с пустой очередью, справа видна зелёная задача следующего интервала](screenshots/13_airflow_drift.png)

На снимке Grid выбран запуск **00:35 UTC**. Событие дрейфа обработал соседний запуск **00:40 UTC**. Для своего опыта ориентируйтесь на `run_id` из отчёта. Дождитесь записи в `artifacts/retraining/processed/drift` и успешных плановых задач во всех трёх DAG.

### Восстановить кандидата из DVC

Скрипт в контейнере сверяет идентификатор окна, плановый запуск, версию кода и контрольные суммы. Он восстанавливает два разных комплекта из DVC. Последняя команда дополнительно проверяет кандидата на компьютере в пустом временном каталоге.

```powershell
$WindowId = (Get-Content .\artifacts\monitoring\latest -Raw).Trim()
docker compose -f docker-compose.airflow.yml exec -T airflow /opt/airflow/bin/python scripts/check_airflow.py --window $WindowId
if ($LASTEXITCODE) { throw 'Проверьте задачи в Airflow и содержимое очередей' }

$Check = Get-Content .\artifacts\retraining\airflow-check.json -Raw | ConvertFrom-Json
$Check.drift | ConvertTo-Json -Depth 5
& $Py scripts/check_retraining.py --release $Check.drift.release
if ($LASTEXITCODE) { throw 'Не удалось восстановить кандидата' }
```

Ожидаются `Airflow checks passed` и `Restored candidate`. Сравните идентификатор после `Restored candidate` с `$Check.drift.release`. Идентификатор планового комплекта `$Check.release` должен отличаться.

В контрольном запуске на 1 502 заявках ROC-AUC действующей модели составил 0,7480, кандидата — 0,7434. Кандидат прошёл [критерии допуска](../retrain.yaml). Статус `prepared` означает, что комплект сохранён. Действующая модель осталась прежней.

![Отчёт Airflow. Событие feature_drift, результат prepared, проверки API и ONNX пройдены](screenshots/14_airflow_dvc.png)

![DVC восстановил именно кандидата 3be68e82db5bf6c87c02e585. Модель v3 вернула прогноз класса 1](screenshots/15_dvc_restore.png)

После сверки остановите Airflow.

```powershell
docker compose -f docker-compose.airflow.yml down
```

<details>
<summary>Отдельный опыт без Airflow</summary>

Для автономного опыта используйте локальную копию DVC. Сценарий с исходным снимком выделяет новые строки из резерва. Результат не отправляется в GitHub. Все команды выполняйте из корня репозитория.

```powershell
& $Py -m src.retrain data --enqueue
& $Py -m src.retrain data --consume
& $Py scripts/check_retraining.py
```

При статусе `prepared` указатель на комплект записан в `artifacts/retraining/outbox`. Проверка восстанавливает его из отдельного хранилища в пустую папку. Повтор того же задания может вернуть `duplicate`. Для новых размеченных данных передайте `--snapshot` с путём к файлу `.dvc` уже загруженного CSV. При отсутствии меток задача ждёт следующего снимка.

Проводите этот опыт в отдельной копии. Ручная обработка забирает событие из очереди до запуска планировщика.

</details>

<a id="ci"></a>

## 7. Проверить CI и конфигурации

При каждом обычном push в `main` запускается [Scoring CI](../.github/workflows/ci.yml). Для него не нужны аккаунт Yandex Cloud, ключи DVC, обученные модели или работающий кластер. Runner загружает открытые зависимости, провайдер Terraform и базы аудита из интернета.

1. [Подготовка Python](../.github/actions/setup/action.yml) устанавливает зависимости и выполняет `pip check`.
2. [Скрипт CI](../scripts/check_ci.py) проверяет четыре конфигурации Compose, собирает манифесты Kustomize, запускает Terraform с отключённым backend и выполняет выбранные тесты инфраструктуры, мониторинга и доставки.
3. После запуска pytest отчёт `out/ci/pytest.xml` доступен в Actions как `scoring-ci-tests`. Trivy проверяет репозиторий и инфраструктуру, pip-audit — установленные пакеты.

Проверки реальных прогнозов, ONNX и кеша Redis требуют моделей. Они входят в [полный локальный прогон](#full-cycle). В облачном сценарии полный набор выполняется после восстановления DVC, до сборки образов для выпуска.

Чтобы повторить проверки конфигураций и выбранные тесты на компьютере, выполните шаг 1 [быстрого запуска](../README.md#быстрый-запуск), установите Docker Compose, kubectl и Terraform 1.12.2, затем запустите команду из корня проекта. Скачивать CSV и модели для этой команды не нужно.

```powershell
& .\.venv-05\Scripts\python.exe scripts/check_ci.py
```

### Границы проверки

| Компонент | Что проверено локально | Что требует доступа к облаку |
|---|---|---|
| [Terraform](../infra) | Форматирование, инициализация с `-backend=false` и `terraform validate` | Удалённое состояние в Object Storage, план и применение с реальными ресурсами |
| [Kubernetes](../k8s) | Работа приложения в Minikube, обновление, откат, масштабирование и сборка манифестов для окружений | Создание Managed Kubernetes, настройка облачной сети и испытания на CPU/GPU |
| [Доставка](../.github/workflows/delivery.yml) | Тесты выбора ревизии, проверки артефактов и логики отката | Публикация образов в реестр и выпуск в staging и production |

По умолчанию облачная доставка отключена. Для выполнения [Scoring delivery](../.github/workflows/delivery.yml) требуется событие `workflow_dispatch`, значение `true` у переменной репозитория `ENABLE_CLOUD_DEPLOY` и точный SHA ветки `main`. При отсутствующей переменной задания доставки пропускаются. Обычный push запускает только CI. Результаты локальных испытаний приведены в [отчёте](../reports/benchmark.md).

### Проверка конфигурации без создания ресурсов

Для Terraform используется версия 1.12.2, провайдер закреплён в каждом корневом модуле. Следующие команды проверяют конфигурации и рендеринг без применения.

```powershell
$Py = (Resolve-Path .\.venv-05\Scripts\python.exe).Path
& $Py scripts/check_terraform.py
kubectl kustomize k8s/overlays/staging | Out-Null
kubectl kustomize k8s/overlays/production | Out-Null
kubectl kustomize monitoring | Out-Null
```

<a id="full-cycle"></a>

## Полный локальный прогон

Откройте PowerShell без активного venv в корне репозитория на ветке `main` с чистым рабочим деревом. Держите скачанный ZIP за пределами репозитория. Нужны системный Python 3.12 x64, Git, kubectl и локальное хранилище DVC. Если оно расположено в другом месте, укажите `-DvcStore` с полным путём. Скрипт создаёт оба окружения сам.

| Параметр | Действие |
|---|---|
| `-Mode Clone` | Проверяет текущий коммит в новом локальном клоне. Подходит перед публикацией. |
| `-Mode Existing` | Переносит прежние окружения и результаты в резерв, затем проверяет рабочую папку. |
| `-Mode Both` | Последовательно выполняет Existing и Clone и сопоставляет отчёты. |
| `-Scope Core` | Проверяет DVC, обучение, ONNX, тесты, API, нагрузку, A/B, дрейф и переобучение. |
| `-Scope Full` | Добавляет Docker, Redis, Minikube, мониторинг, три инцидента, Airflow, Terraform и аудит. |

Для `Full` запустите Docker Desktop в режиме Linux containers, проверьте доступность Minikube, Helm, Terraform и Trivy в `PATH`. Остановите локальный API, Compose и туннели на портах 8000, 8080, 18000, 18080–18082 и 13000. Для проверки выделите отдельный профиль Minikube `credit-lab`. Флаг `-AllowIncidents` разрешает временные отказы на этом стенде.

Сначала просмотрите план. Без `-Apply` команды ничего не меняют.

```powershell
git status --short
.\cleanup_local.ps1
.\run_full_cycle.ps1 -Mode Clone -Scope Full
```

Для полной проверки в копии выполните следующую команду. Предварительная очистка не нужна.

```powershell
.\run_full_cycle.ps1 -Mode Clone -Scope Full -AllowIncidents -Apply
```

Результаты находятся в соседнем каталоге `cc-checks`. Откройте `B-…/results/summary.json`, `execution.log` и `load.csv`. Для двух прогонов замените `Clone` на `Both`. Появится также каталог `A-…`. Для отдельной очистки рабочей папки после просмотра списка используйте `.\cleanup_local.ps1 -Apply`. Данные в исходном хранилище DVC сохраняются.
