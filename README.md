# vision-shield-bot

Бот для тематической фотоленты в MAX. Пользователь отправляет фото и подтверждает
согласие с правилами; цель проекта — проверка изображения, автоматическая
и ручная модерация, публикация в канале и уведомление автора.

Сейчас работают эмулятор MAX и Backend: приём заявок, согласия, PostgreSQL-inbox
и аудит, outbox/RabbitMQ-доставка, защищённый API и минимальная панель
со списком и карточкой. Стенд S2 также запускает MinIO, Redis и очереди файлового
конвейера. Обработчики файлов подключаются в следующих задачах спринта.
Локальные сценарии используют эмулятор MAX.

## Быстрый старт

Нужны Docker Engine и Docker Compose 2.24.4+. Из корня репозитория:

```bash
cp .env.example .env
```

Заполните пароли PostgreSQL, RabbitMQ, MinIO и Redis, а также
`MAX_EMULATOR_TOKEN` и `MAX_EMULATOR_MANAGEMENT_TOKEN` в `.env`.
Для каждого значения используйте отдельный результат `openssl rand -hex 24`.
Затем запустите стенд:

```bash
docker compose up --build -d --wait
```

Проверка Backend: <http://127.0.0.1:8000/health/live>.
Swagger эмулятора: <http://127.0.0.1:8081/docs>.

Чтобы запустить стенд с панелью, включите профиль `frontend`:

```bash
docker compose --profile frontend up --build -d --wait
docker compose exec backend python apps/backend/create_account.py --username moderator
```

Пароль задаётся явно, вводится дважды без эха. Панель:
<http://127.0.0.1:8080>. Публичной регистрации и стандартного пароля нет.
Чтобы в списке появились заявки, включите кампанию по инструкции ниже.
Полная [приёмка спринта 1](docs/results/sprint1-acceptance.md) включает
проверки API и настоящего браузера, а не только запуск контейнеров.

По умолчанию бот работает в режиме проверки связи. Чтобы включить приём заявок,
[создайте кампанию и пройдите демо](docs/operations.md#включить-приём-заявок-и-пройти-демо).
Для [проверки таймаутов и лимитов](apps/max-emulator/README.md#управляемые-отказы-s2-14)
используйте отдельный экземпляр. По умолчанию отказы выключены.
Перед перезапуском эмулятора остановите `bot`, `dispatcher` и `notifier`,
затем задайте новый `MAX_SOURCE_ID` по
[инструкции перезапуска](docs/operations.md#остановка-перезапуск-и-данные).
Секреты храните в локальном `.env`, исключённом из Git.

## Разработка и проверки

Нужны Python 3.14+ и uv 0.13.6:

```bash
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run ty check
uv run pytest tests
```

Проверка запуска стенда и заявок — `python3 infra/scripts/smoke_compose.py`.
Права MinIO, Redis и изоляцию workers проверяет `python3 infra/scripts/smoke_pipeline.py`.
Оба теста используют одноразовые проекты и временные пароли.
[Подробности и диагностика](docs/operations.md#автоматический-smoke-тест).

## Документация

Развитие тестового MAX-стенда описано в [плане S2-12–S2-17](docs/max-emulator-plan.md).
[Scenario Runner](tests/scenarios/max/README.md) запускает автономные
YAML-сценарии публикации, повтора событий и потери ответа без Docker.

```bash
uv run --locked python -m infra.scenario_runner run tests/scenarios/max/regression
```

- [Архитектура](docs/ARCHITECTURE.md) и [план задач](docs/sprints.md).
- [Запуск и эксплуатация](docs/operations.md).
- [Backend](apps/backend/README.md) и [эмулятор MAX](apps/max-emulator/README.md).
- [Правила участия](CONTRIBUTING.md), [роли команды](docs/team.md) и [история изменений](CHANGELOG.md).
