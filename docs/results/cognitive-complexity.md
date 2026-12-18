# Когнитивная сложность проекта

Локальный замер в рабочем дереве S2-14 после расширения Ruff, база PR #37.
Complexipy 9.0.0 обработал 61 файл Python, включая тесты, миграции, исследования
и инфраструктуру. В трёх точках входа нет определений функций. Вложенные
обработчики входят в оценку внешней функции. Порог 15 выбран для разбора
результатов. В CI Ruff C901 измеряет цикломатическую сложность по Маккейбу.
Одинаковый численный порог у этих метрик имеет разный смысл. Замер
Complexipy не входит в CI. Исключения C901 в `panel.router`,
`emulator_max_api.bot_router` и `emulator_management.management_router`
действуют только для Ruff.

| Баллы | Записей Complexipy |
| --- | ---: |
| 0–5 | 443 |
| 6–10 | 39 |
| 11–15 | 15 |
| 16–25 | 9 |
| 26+ | 2 |

## Где результат выше 15

| Файл и функция | Баллы |
| --- | ---: |
| [panel.py](../../apps/backend/backend/panel.py#L126) · router | 73 |
| [emulator_max_api.py](../../apps/max-emulator/emulator_max_api.py#L24) · bot_router | 29 |
| [submissions.py](../../apps/backend/backend/submissions.py#L82) · process_message | 24 |
| [emulator_events.py](../../apps/max-emulator/emulator_events.py#L130) · EventLog._poll | 23 |
| [emulator_faults.py](../../apps/max-emulator/emulator_faults.py#L62) · Engine.install | 21 |
| [emulator_faults.py](../../apps/max-emulator/emulator_faults.py#L121) · Engine.choose | 20 |
| [emulator_state.py](../../apps/max-emulator/emulator_state.py#L220) · State.create_events | 19 |
| [__init__.py](../../apps/backend/backend/__init__.py#L22) · create_app | 16 |
| [bench_cpu.py](../../apps/cv-worker/research/bench_cpu.py#L282) · run_single | 16 |
| [emulator_rate_limits.py](../../apps/max-emulator/emulator_rate_limits.py#L87) · Limiter.admit | 16 |
| [smoke_rabbitmq.py](../../infra/scripts/smoke_rabbitmq.py#L77) · managed_retries | 16 |

Для двух фабрик обработчики дополнительно измерены по отдельности. Каждый
вложенный def скопирован во временный файл без декоратора и внешнего отступа.
Эти измерения исключены из общей таблицы. В bot_router максимум у get_messages
(9). В router максимум у [login](../../apps/backend/backend/panel.py#L157)
(34). Функция проверяет источник запроса и тип тела, блокирует счётчики попыток,
проверяет учётную запись и управляет сессией. При следующей правке можно вынести
проверку заголовков и работу со счётчиками, сохранив границу транзакции.
В process_message пересекаются согласие и приём фото. В _poll основная
вложенность приходится на фильтрацию журнала с продвижением курсора и дедлайном.

SonarJS 3.0.7 с правилом sonarjs/cognitive-complexity локально проверил
App.tsx, main.tsx, vite.config.ts и sprint_one.cjs. Максимум у
[load](../../apps/moderator-ui/src/App.tsx#L71) (7), затем App (6).
Два shell-скрипта без объявленных функций, декларативные конфигурации,
зависимости и результаты сборки в подсчёт не входят.

## Повторный запуск для Python

```bash
uvx complexipy==9.0.0 --isolated --plain -i apps/backend apps/cv-worker/research apps/max-emulator tests datasets/tools infra/scripts infra/rabbitmq
```

В рабочей ветке Ruff и ty выполнены локально. При запуске pytest по каталогу
tests выполнена 281 проверка, 53 пропущены без тестовой PostgreSQL.
