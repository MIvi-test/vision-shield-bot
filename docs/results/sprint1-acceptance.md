# Спринт 1: техническая приёмка, 26 ноября 2026

Dev2 подготовил оставшуюся реализацию и интеграцию в последовательных PR:
[S1-17 #28](https://github.com/MIvi-test/vision-shield-bot/pull/28),
[S1-18 #29](https://github.com/MIvi-test/vision-shield-bot/pull/29), затем
ветка `s1-16-integration` с панелью и совместной приёмкой. Сначала принимается
#28, затем #29 перенаправляется в develop; после его принятия интеграционный
PR также переносится на develop. При squash-merge переносим только верхние
коммиты (rebase/cherry-pick поверх нового develop), затем повторяем checks/review;
одна смена base может снова показать уже принятый diff. Не сливать следующие ветки раньше базовых.

## Что работает

1. Чистый Compose запускает PostgreSQL, RabbitMQ, миграции, эмулятор,
   intake, dispatcher/notifier, HTTP API и панель.
2. Фото без согласия сохраняется как awaiting_consent. Правила отправляются
   через outbox/RabbitMQ. Согласие после подтверждённой отправки правил
   переводит заявку в validating, добавляет версию и аудит.
3. После перезапуска и повтора входных событий заявка, согласие, аудит
   и уведомление не дублируются. Том БД переживает замену контейнера.
4. Панель входит через отдельный аккаунт, читает реальные заявки,
   показывает согласие/историю, фильтрует список и восстанавливает сессию.
   После выхода серверная сессия недействительна.
5. Неавторизованные запросы и logout без CSRF отклоняются. MAX-ID, токены
   и вложения в API не выдаются. Все API-ответы no-store.

Скачивание, media/CV, публикация и реальные MAX polling/webhook не входят
в этот сценарий; validating не означает выполненную проверку изображения.

## Воспроизведение

```bash
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run ty check
# BACKEND_TEST_DATABASE_URL — локальная тестовая PostgreSQL, не production.
uv run pytest
python infra/scripts/smoke_compose.py --sprint-one --browser
```

Без BACKEND_TEST_DATABASE_URL SQL-тесты пропускаются; это не полная проверка.
Compose smoke не использует пользовательский .env, генерирует отдельные
пароли/порты и удаляет только свой проект. В CI тот же сценарий исполняется
в job Compose smoke, артефакты загружаются штатным upload-artifact.

## Полученные результаты

- Итоговая Python-регрессия: **253 passed**, без пропусков, PostgreSQL 18.
- Ruff/format/ty и diff --check успешны.
- Node 24: npm lint — 0 warnings/0 errors; TypeScript/Vite production build успешен.
- Изолированный Compose/API/Chromium: вход (включая ошибочный пароль), список
  трёх заявок, карточка, фильтр, reload, ширина 375 px и logout — PASSED.
- Визуально просмотрены снимки списка и мобильной панели. Артефакты содержат
  только синтетические данные; cookies/passwords/traces не сохраняются.
- uv lock --check и аудит 51 Python-пакета — без известных уязвимостей.
  Gitleaks 8.30.1 по опубликованной истории — без находок. После финального
  коммита checks GitHub проверяются отдельно.

## Подтверждение CI на develop, 2 декабря 2026

На коммите [`c8ac41e`](https://github.com/MIvi-test/vision-shield-bot/commit/c8ac41ea73a0845c819c639563029be7d9d8b7d7)
прошли [Python checks](https://github.com/MIvi-test/vision-shield-bot/actions/runs/46922139877/job/143606410356)
с pytest, [Compose smoke](https://github.com/MIvi-test/vision-shield-bot/actions/runs/46922139877/job/143606410794)
с `--sprint-one --browser` и выгрузкой артефактов, а также
[Frontend build](https://github.com/MIvi-test/vision-shield-bot/actions/runs/46922139877/job/143606411209)
с `npm ci`, lint, production build и smoke контейнера Caddy.
Это подтверждает часть Dev1 по S1-16. Общая приёмка включает проверку Dev4
по S1-13 и согласование панели.

## Ограничения стенда

Продуктовые решения не подменены реализацией: `nature-v0`/manual и правила
demo — технический стенд. До реальных данных нужны утверждённые условия,
сроки хранения/удаления и правовые основания. До S5-03 требуется согласовать
источник рейтинга и правила розыгрыша; владелец запроса — Dev4. До ограниченной
эксплуатации Dev1/Dev2 фиксируют реальный MAX-доступ, HTTPS/webhook и ресурсы.
