# Инфраструктура

Для всего стенда выполните `make up`, для инфраструктуры с портами
на loopback выполните `make infra`. Оба режима используют
[`setup_env.py`](scripts/setup_env.py) и [`local_stack.py`](scripts/local_stack.py).
[Команды и параметры](../docs/operations.md#локальный-compose-s2).
[Проверка локального запуска S2-19](../docs/results/s2-19-local-start.md).

Стенд S2 описан в [compose.yaml](../compose.yaml). Обычный запуск поднимает
PostgreSQL, RabbitMQ, MinIO, Redis, MAX-эмулятор, миграции, HTTP Backend,
inbox-бот, dispatcher, notifier, панель, Fetcher, отправку заданий и приём
результатов media, Publisher, уведомления о решении и GC. [Dockerfile](../Dockerfile) содержит цели `backend`
и `max-emulator`; зависимости устанавливаются из `uv.lock` без dev-группы.
Приложения работают с непривилегированным UID и read-only rootfs.
База, брокер, MinIO и Redis доступны внутри сети Compose. HTTP-порты приложений
привязаны к loopback. Тома БД, брокера и MinIO сохраняются при `docker compose down`.
Профиль `probe` позволяет проверить cgroup Media (768 МиБ) и CV
(3072 МиБ) и изоляцию обоих контейнеров. Команда и ожидаемые значения
указаны в [инструкции для S2-01](../docs/operations.md#файловый-стенд-s2-01).
CPU/RAM/PID и ротация логов заданы по [плану ресурсов, §6](../docs/results/capacity-planning.md#6-лимиты-начального-compose).
[Руководство по RabbitMQ](rabbitmq/README.md) объясняет запуск отдельного
vhost файлового конвейера, маршрут повторов B2, границы прав сервисов и
порядок разбора DLQ. Конфигурация инициализируется при запуске Compose.

Запуск, настройка кампании, перезапуск и ограничения описаны в
[operations.md](../docs/operations.md#локальный-compose-s2).
Профиль `frontend` добавляет `moderator-ui`: Node собирает статику,
Caddy раздаёт её на loopback-порту `PANEL_PORT` (8080) и проксирует API
к `backend:8000`. Запуск: `docker compose up --build -d --wait moderator-ui backend`;
для всего стенда — `make up`.
Тома `panel-caddy-data` и `panel-caddy-config` сохраняют данные Caddy.

`python3 infra/scripts/smoke_compose.py` собирает образы и проверяет
текущий сценарий в одноразовом проекте со случайными портами и отдельными
томами; cleanup удаляет только его тестовые ресурсы. Та же команда
запускается в CI job `Compose smoke`. Нужен Compose 2.24.4+;
[подробности и артефакты](../docs/operations.md#автоматический-smoke-тест).

`scripts/install-gitleaks.sh` устанавливает Gitleaks для Linux x64 в GitHub Actions:
скачивает архив, проверяет SHA-256 и добавляет каталог бинарника в `GITHUB_PATH`.
Версия и контрольная сумма задаются в `.github/workflows/secrets.yml`.
Workflow вызывает скрипт через `bash`; сканирование запускается отдельным шагом.

`scripts/smoke_moderator_ui.py` собирает контейнер панели на Caddy и проверяет
статику, proxy API/webhook, кеширование, заголовки и конфигурацию HTTPS.
Запускается из корня репозитория с Docker и Python 3.14; использует временные
контейнеры и сеть с уникальными именами, удаляет только свои ресурсы.
Команда включена в `Frontend build`. [Запуск панели и HTTPS](../apps/moderator-ui/README.md#контейнер-node-24--caddy).

Владелец — Dev1. Окружения и диагностика — в [operations.md](../docs/operations.md).


`uv run --no-sync python infra/scripts/check_backend_pipeline.py` проверяет
Backend с настоящими MinIO/RabbitMQ и их ролями в отдельном Compose project.
Нужны установленные locked-зависимости Python; локальный `.env` не используется.
Команда включена в `Pipeline Compose smoke`.
[Сценарии, очистка и границы](../docs/results/s2-backend-pipeline.md).
Для [S2-18](../docs/results/s2-18-gc.md) этот же стенд запускает
`quarantine-gc`, создаёт роли из `storage/gc.sql` и `storage/gc.json`
и проверяет очистку незарегистрированного дубля.
