# Восстановление скоринга

[Инструкция запуска](../README.md) · [Схема системы](architecture.md) · [Правила метрик](../monitoring/targets.yaml) · [Правило Loki](../monitoring/log-rules.yaml)

## Первые действия

В оповещении определите имя правила, пространство имён и время начала. Приостановите новые выпуски. Запишите версию до сбоя, число реплик и последние события. Не копируйте в тикет тело заявки, переменные окружения, секреты и записи из базы эксперимента.

Команды ниже выполняются из корня проекта в PowerShell. По умолчанию выбран изолированный Minikube. Для облака подставьте утверждённые контекст и namespace из того же окружения. Сначала сверьте их с уведомлением.

```powershell
$Ctx = 'credit-lab'
$Ns = 'scoring-local'
kubectl config get-contexts
kubectl --context $Ctx -n $Ns get deployments,pods,svc,hpa -o wide
kubectl --context $Ctx -n $Ns get events --sort-by=.metadata.creationTimestamp
kubectl --context $Ctx -n $Ns rollout history deployment/backend
kubectl --context $Ctx -n $Ns logs -l app=backend --since=15m --tail=100
kubectl --context $Ctx -n scoring-observe logs deployment/test-channel --since=30m
```

В Grafana выберите окно от 10 минут до инцидента и до текущего времени. Для одиночного запроса найдите значение заголовка `X-Request-ID` в источнике `ScoringLogs` по запросу `{service="backend", namespace="scoring-local"} | json | request_id="<ID>"`. В облаке замените namespace. Если журнал пуст, проверьте `alloy`, `loki`, `test-channel` и права чтения логов в нужном namespace. Отсутствие событий само по себе не подтверждает восстановление.

## ScoringUnavailable

**Симптом.** В течение минуты у backend нет доступных реплик либо максимум `scoring_ready` по пространству имён равен нулю. Пользователь получает 503 или не может подключиться.

1. В Prometheus проверьте `kube_deployment_status_replicas_available{deployment="backend"}`, `scoring_ready` и цель PodMonitor. Сопоставьте с панелями готовности и перезапусков. В Loki ищите `{service="backend"} | json | event="model_load_failed"`.
2. Выполните `kubectl --context $Ctx -n $Ns describe deployment/backend` и `kubectl --context $Ctx -n $Ns describe pod <имя>`. Для Pending проверьте свободные CPU, taints, селектор hardware, квоту и предел группы. Для ImagePullBackOff сверьте digest и права чтения реестра. Для CrashLoopBackOff откройте `logs <имя> --previous`.
3. Если пропала ёмкость, восстановите доступ к узлам или прежние лимиты в пределах бюджета. После теста с нулём реплик восстановите зафиксированное количество и HPA. При неудачном выпуске выполните [откат](#откат).
4. Проверьте, что число доступных реплик больше нуля, `scoring_ready=1` и у сервиса есть адреса. Выполните [контрольный запрос](#контроль-восстановления) и подтвердите `resolved` для ScoringUnavailable.

## ScoringErrors

**Симптом.** Доля ответов 5xx на `POST /predict` превышает 5 % по окну две минуты и остаётся выше порога одну минуту. Ответ 422 означает нарушение схемы и в числитель не входит.

1. В Grafana сравните графики ошибок, p95, CPU, памяти и рестартов. Убедитесь, что есть трафик. В Loki начните с `{service="backend"} | json | route="/predict" | status >= 500` и сопоставьте request_id с версией.
2. Проверьте `kubectl --context $Ctx -n $Ns top pods`, состояние HPA и события OOMKilled. Сравните запрос через frontend и напрямую к backend. Если прямой запрос проходит, проверьте BACKEND_URL, Ingress и NetworkPolicy.
3. При перегрузке снимите тестовую нагрузку. При регрессии версии выполните [откат](#откат). Если вырос счётчик `scoring_cache_total{result="unavailable"}`, проверьте сервис redis и доступ backend к порту 6379. Отказ кеша должен приводить к прямому расчёту. Не считайте его причиной 5xx без подтверждения.
4. Повторите [контроль](#контроль-восстановления) под обычной нагрузкой. Дождитесь окна с долей 5xx не выше 5 % и уведомления `resolved`. Для допуска выпуска применяется более строгий предел 1 %.

## ScoringModelLoadFailed

**Симптом.** Loki находит хотя бы одно событие `model_load_failed` за две минуты, условие удерживается 15 секунд. Старый pod ещё может обслуживать запросы.

1. В `ScoringLogs` выполните `{service="backend"} | json | event="model_load_failed" | __error__=""`. Сверьте время, версию и класс ошибки. В Prometheus сопоставьте `scoring_model`, `scoring_ready` и число готовых реплик.
2. Проверьте `MODEL_VERSION` в ConfigMap и переопределения Deployment. Сопоставьте digest образа, манифест, хеши графа и препроцессора. Для CUDA проверьте ресурс `nvidia.com/gpu` и реальный провайдер. Для INT8 проверьте допуск в манифесте.
3. Верните рабочую конфигурацию и комплект образов по [процедуре отката](#откат). Повреждённый комплект пересоберите из подтверждённой версии DVC. Не отключайте проверку контрольных сумм.
4. Выполните [контрольный запрос](#контроль-восстановления), убедитесь в отсутствии новых ошибок загрузки. Дождитесь выхода последнего события из двухминутного окна и `resolved` от Loki через Alertmanager.

## Откат

**Локальный стенд.** Если проблема возникла после изменения шаблона pod и известна исправная ревизия, укажите её номер из истории. Команда не возвращает отдельные ConfigMap, Secret или HPA. При изменении этих ресурсов восстановите их из соответствующей версии конфигурации.

```powershell
$Revision = Read-Host 'Номер исправной ревизии backend'
kubectl --context $Ctx -n $Ns rollout undo deployment/backend --to-revision=$Revision
kubectl --context $Ctx -n $Ns rollout status deployment/backend --timeout=300s
```

**Staging и production.** При сбое в ходе выпуска [deploy.py](../scripts/deploy.py) восстанавливает объекты из `scoring-last-good` и повторяет проверку. Смотрите `status`, `restored` и `recovery_seconds` в артефакте окружения. При первой неуспешной установке скрипт удаляет новый комплект, предыдущей версии нет.

После уже подтверждённого выпуска `scoring-last-good` указывает на него же. Для позднего отката возьмите сохранённый `verified-release/release.json` нужного успешного запуска и проверьте SHA, хеши и доступность обоих digest. Используйте защищённый runner и процедуру повторного применения этого комплекта с проверками `Cluster.apply` и `Cluster.monitor`. Подтверждайте через `Cluster.confirm` только после успешных проверок. Если комплект недоступен, остановите продвижение и передайте инцидент владельцу выпуска. Не меняйте ветку и теги для обхода проверки SHA.

## Контроль восстановления

В отдельном терминале с теми же `$Ctx` и `$Ns` откройте туннель к frontend. Для проверки backend напрямую используйте `service/backend 18082:8000` и адрес без `/api`.

```powershell
kubectl --context $Ctx -n $Ns port-forward service/frontend 18082:80
```

В основном терминале выполните проверку из корня проекта.

```powershell
$Api = 'http://127.0.0.1:18082/api'
$Info = Invoke-RestMethod "$Api/model/info"
Invoke-RestMethod "$Api/health/ready"
$Reply = Invoke-WebRequest -UseBasicParsing -Uri "$Api/predict" -Method Post -ContentType 'application/json' -InFile .\tests\sample.json
$Result = $Reply.Content | ConvertFrom-Json
if ($Reply.StatusCode -ne 200 -or !$Reply.Headers['X-Request-ID'] -or $Result.model_version -ne $Info.model_version -or $Result.probability -lt 0 -or $Result.probability -gt 1 -or $Result.prediction -ne [int]($Result.probability -ge $Info.threshold)) { throw 'Прогноз не прошёл контроль' }
$Info | Select-Object sha,model_version,model_hash,processor_hash,threshold
$Reply.Headers['X-Request-ID']
$Result
kubectl --context $Ctx -n scoring-observe logs deployment/test-channel --since=30m
```

Сверьте выведенные поля с исправным выпуском и повторите проверку через обычную точку входа. Для A/B нужен разрешённый тестовый `X-Subject-ID` и порог фактически выбранной группы. В журнале канала найдите состояния `firing` и `resolved` для одного имени, namespace и времени начала. Запишите длительность, причину, действия и контрольный request_id. Закройте туннель сочетанием Ctrl+C.

## Проверка на локальном стенде

На `credit-lab` команда `python scripts/check_monitoring.py --incidents` временно прерывает обслуживание и проверяет `ScoringUnavailable` и `ScoringModelLoadFailed`. Для отдельной проверки `ScoringErrors` при уже установленном мониторинге выполните из корня проекта следующую команду.

```powershell
& .\.venv-05\Scripts\python.exe scripts/check_errors.py
```

Скрипт создаёт временное пространство имён `credit-errors-*` и отдельный pod из локального образа backend. До срабатывания правила каждый пятый запрос к тестовой копии получает HTTP 503. Затем скрипт отправляет только корректные запросы и ждёт `resolved` для того же инцидента. Порог 5 % и окно в две минуты не меняются. Тестовый pod не подключается к пользовательскому Service. После проверки скрипт удаляет временное пространство имён и сохраняет результат в `artifacts/load/ScoringErrors.json`.

### Результаты 25.12.2026

| Сценарий | Наблюдение | Итог |
|---|---|---|
| ScoringUnavailable | Между первым HTTP 502 и следующим HTTP 200 прошло 99,55 с при опросе раз в 3 с | Получены firing и resolved, восстановлены реплики и HPA |
| ScoringModelLoadFailed | В Loki обнаружен `model_load_failed` для версии `invalid` | Получены оба уведомления, 43 из 43 запросов к действующей версии успешны |
| ScoringErrors | Тестовая копия вернула 9 ответов HTTP 503 и 68 ответов HTTP 200 | Оба уведомления получены, основной API ответил HTTP 200 |

Через источники данных Grafana проверены запросы всех 11 панелей при 120 успешных прогнозах и трёх ошибках валидации HTTP 422. После обновления Loki до 3.5.12 новый прогноз найден по `X-Request-ID`. За контрольные две минуты сообщение `negative structured metadata bytes received` не повторялось.

В этом профиле Minikube метрики etcd, kube-controller-manager и kube-scheduler доступны только на loopback узла. Prometheus показывает эти три цели как `down`. Проверяйте отдельно цель приложения и `scoring_ready`. В Grafana 13.4.1 запрос `/api/datasources/uid/alertmanager/health` вернул HTTP 500. Список оповещений через `/api/alertmanager/alertmanager/api/v2/alerts` доступен, в нём присутствует Watchdog. Доставку проверяйте по журналу `test-channel`.
