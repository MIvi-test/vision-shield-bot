# Эмулятор MAX для локального стенда

Локальный HTTP-сервис для MAX-адаптера Backend на `maxapi 1.2.3`.
S1-05 даёт сценарий v0 с текстом, тестовым фото и polling. S2-12 добавляет
загрузку из SDK, каналы, права бота, публикацию, чтение, удаление и callback.
S2-13 добавляет каталог входящих файлов, профили скачивания и журнал доставки.
Форматы основаны на [записях S1-04](../../packages/contracts/max/README.md).
Содержание ответов и состояние заявок определяет Backend.
[Контракт эмулятора](../../packages/contracts/max/emulator.md).

## Запуск

Из корня репозитория:

```bash
uv sync --locked
uv run uvicorn max_emulator:create_app --factory --app-dir apps/max-emulator --host 127.0.0.1 --port 8081 --no-access-log
```

Один процесс. Модель хранится в памяти, байты входящих фикстур во временном
каталоге. Перезапуск создаёт новый экземпляр с пустой историей.
По умолчанию используется синтетический токен `local-emulator-token`.
Для смены токена задайте переменную `MAX_EMULATOR_TOKEN` перед запуском;
настоящий токен MAX эмулятору не нужен. `.env` автоматически не загружается.
Интерактивное описание методов доступно на `http://localhost:8081/docs`.
Нажмите **Authorize** (кнопка с замком), в поле **Value** вставьте значение
`MAX_EMULATOR_TOKEN` из окружения процесса эмулятора, без слова `Bearer`.
Подтвердите **Authorize**, затем **Close**. Теперь раскройте метод, нажмите
**Try it out** и **Execute**: Swagger добавит заголовок авторизации сам.
Если переменная не задана, используется синтетическое значение по умолчанию,
описанное выше. После обновления страницы может потребоваться повторная
авторизация. Бот Backend для проверки `GET /me` не нужен.

## Отправка тестовых сообщений

Текст от синтетического пользователя:

```bash
export MAX_EMULATOR_TOKEN=local-emulator-token
curl -sS http://localhost:8081/__test__/messages \
  -H "Authorization: $MAX_EMULATOR_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"user_id":2001,"text":"/start"}'
```

Фото от того же пользователя:

```bash
curl -sS http://localhost:8081/__test__/messages \
  -H "Authorization: $MAX_EMULATOR_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"user_id":2001,"photo":true}'
```

Можно передать `text` вместе с `photo`. Служебный метод возвращает созданное
событие и маркер после него. В v0 `chat_id` диалога совпадает с `user_id`;
допускаются синтетические ID больше 1001. ID бота — 1001.
Вложения содержат `type=image`, `photo_id`, синтетический `token` и URL файла
на самом эмуляторе. `photo=true` использует одно
[сгенерированное фото растения](assets/README.md), доступное по
`/media/seedling.png` без авторизации. URL строится из адреса запроса добавления
сообщения: этот адрес должен быть доступен процессу, который скачивает фото.
Это позволяет проверить передачу настоящих байтов. Произвольные входящие
файлы доступны через каталог S2-13, сквозной прогон с fetcher относится к S2-10.

Просмотр ответов, которые клиент отправил через `POST /messages`:

```bash
curl -sS http://localhost:8081/__test__/outgoing \
  -H "Authorization: $MAX_EMULATOR_TOKEN"
```

Без подключённого клиента список ответов остаётся пустым.
Пути `/__test__/...` — собственный API управления эмулятором, не методы MAX.

## Совместимость с v0

| Метод | Поведение |
| --- | --- |
| `GET /me` | Синтетическая информация о боте для запуска SDK |
| `GET /subscriptions` | Пустой список для штатной проверки SDK перед polling |
| `GET /updates` | События `message_created` с текстом и/или фото |
| `POST /messages?chat_id=...` или `?user_id=...` | Текстовый ответ существующему тестовому пользователю; результат `{"message": ...}` |
| `POST /__test__/messages` | Добавление входящего сообщения |
| `GET /__test__/outgoing` | Ответы клиента в порядке отправки |
| `GET /media/seedling.png` | Синтетическая PNG-фикстура без авторизации |

Методы API требуют заголовок `Authorization: <тестовый токен>`;
раздача `/media/` доступна без него. Неверный или
отсутствующий токен даёт 401. Невалидные тела и параметры дают 422.
Текстовый ответ v0 адресуется существующему пользователю через `chat_id`
или `user_id`. Ошибки авторизации, валидации, маркера и адресата сохраняют
условия v0. Новые синтетические ошибки возвращают `code` и `message`.

`GET /updates` поддерживает `limit=1..1000` (по умолчанию 100),
`timeout=0..90` секунд (по умолчанию 30), `types` через запятую и неотрицательный
целочисленный `marker`. Без маркера возвращается только последнее событие.
Для чтения всей локальной истории передайте `marker=0`.
Далее передавайте маркер предыдущего ответа. Маркер указывает на следующую
позицию в журнале и не зависит от `message.body.seq`.
Повторный запрос с тем же маркером сохраняет ID и содержание событий.
Фильтр пропускает неподходящие типы с продвижением маркера; пустая очередь
ожидает подходящее событие до таймаута. Маркер за пределами журнала даёт 400.
После перезапуска эмулятора сохранённый клиентом маркер нужно сбросить
вместе с тестовыми данными клиента. В расширенном профиле история
ограничена retention, описанным ниже.
Параметры и старт без маркера описаны в [контракте MAX](https://dev.max.ru/docs-api/methods/GET/updates).

## Каналы и загрузка фото в S2-12

Перед запуском локального процесса экспортируйте две переменные.
В Compose их можно задать в `.env`.

```bash
export MAX_EMULATOR_MANAGEMENT_TOKEN="$(openssl rand -hex 24)"
export MAX_EMULATOR_PUBLIC_ORIGIN=http://127.0.0.1:8081
```

Для SDK и fetcher внутри Compose используйте `http://max-emulator:8080`
в качестве origin. Он задаёт адрес, который поддерживаемые клиенты должны
видеть при получении upload URL и ссылок на файлы. Служебный клиент передаёт
`X-Emulator-Token` из отдельной переменной, SDK использует свой
`Authorization`. При включении расширенного управления старые
`/__test__/messages` и `/__test__/outgoing` тоже используют служебный заголовок.
В legacy-профиле эти два метода принимают прежний заголовок, а остальное
управление выключено.

Создайте тестовый канал.

```bash
curl -sS http://127.0.0.1:8081/__test__/channels \
  -H "X-Emulator-Token: $MAX_EMULATOR_MANAGEMENT_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"chat_id":-5001,"title":"Nature"}'
```

Передайте файл через штатный SDK. Пример запускается из корня репозитория
с экспортированным `MAX_EMULATOR_TOKEN`.

```python
import asyncio
import os
from pathlib import Path

from maxapi import Bot
from maxapi.types.input_media import InputMediaBuffer


async def main():
    bot = Bot(token=os.environ["MAX_EMULATOR_TOKEN"], auto_requests=False)
    bot.set_api_url("http://127.0.0.1:8081")
    try:
        photo = Path("apps/max-emulator/assets/seedling.png").read_bytes()
        attachment = await bot.upload_media(
            InputMediaBuffer(photo, filename="seedling", type="image")
        )
        await bot.send_message(chat_id=-5001, text="Nature", attachments=[attachment])
        history = await bot.get_messages(chat_id=-5001)
        print(len(history.messages))
    finally:
        await bot.close_session()


asyncio.run(main())
```

Служебное чтение `GET /__test__/channels/-5001/messages` показывает фактические
посты даже при снятом праве чтения у SDK. В `PUT /__test__/configuration` можно
передать `{"ready_after_attempts":2}` или `{"ready_delay_ms":500}`. Параметры
применяются к новым загрузкам. SDK может повторить запрос при
`attachment.not.ready`. Истечение и принудительный отказ настраиваются
отдельно через TTL и `PATCH /__test__/uploads/{id}`.

Один экземпляр обслуживает одного синтетического бота. Состояние ограничено
2048 сообщениями, 2048 пользователями, 64 чатами и 2048 callback. Upload
принимает один непустой multipart-файл до 10 МиБ по полю `data` SDK или
`file` для служебного HTTP-клиента. Экземпляр допускает до двух одновременных
загрузок, 128 upload-слотов и 32 МиБ сохранённых байтов. Временный файл
парсера освобождается после запроса. Для опубликованного вложения выдаются
сохранённые байты. Формат и размеры изображения проверяет media worker
в файловом пути приложения.

Сброс `DELETE /__test__/state` предназначен для отдельного тестового запуска.
Остановите polling и файловые передачи перед сбросом и смените `MAX_SOURCE_ID` Backend.
[Порядок сброса](../../docs/operations.md#остановка-перезапуск-и-данные).

## Входящие файлы и доставка событий в S2-13

В расширенном профиле зарегистрируйте пользователя и файл. Тело регистрации
содержит сырые байты. Имя в query сохраняется для отображения.

```bash
curl -sS "$MAX_EMULATOR_PUBLIC_ORIGIN/__test__/users" \
  -H "X-Emulator-Token: $MAX_EMULATOR_MANAGEMENT_TOKEN" \
  -H 'Content-Type: application/json' -d '{"user_id":2001}'

curl -sS "$MAX_EMULATOR_PUBLIC_ORIGIN/__test__/files?name=seedling.png" \
  -H "X-Emulator-Token: $MAX_EMULATOR_MANAGEMENT_TOKEN" \
  -H 'Content-Type: image/png' \
  --data-binary @apps/max-emulator/assets/seedling.png
```

Для первого файла в чистом экземпляре `file_id` равен 2147483648. Укажите
ID из ответа регистрации в событии. Для `attachment_type=file` SDK получает
обычное файловое вложение. По умолчанию используется форма фотовложения.

```bash
curl -sS "$MAX_EMULATOR_PUBLIC_ORIGIN/__test__/events" \
  -H "X-Emulator-Token: $MAX_EMULATOR_MANAGEMENT_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"events":[{"type":"message_created","user_id":2001,"file_id":2147483648}]}'

curl -sS "$MAX_EMULATOR_PUBLIC_ORIGIN/updates?marker=0&timeout=0" \
  -H "Authorization: $MAX_EMULATOR_TOKEN"
```

Для повтора передайте `event_id` из ответа, например
`POST /__test__/events/1/replay`. Пакет принимает порядок `order` как
перестановку индексов с нуля, а элемент принимает `delivery.delay_ms` или
`delivery.drop`. Задержанное событие получает marker, когда становится
доступным через polling. Повтор получает новую позицию с прежними ID события,
сообщения, callback и вложения.

`PUT /__test__/files/{file_id}/profile` заменяет профиль целиком. Например,
`{"mime":"application/octet-stream","chunk_bytes":512,"interval_ms":50}`
изменяет MIME и темп скачивания. `{}` восстанавливает штатную раздачу.
Редирект задают ID файла этого экземпляра или значением `witness`. Для
второго варианта стенд заранее задаёт `MAX_EMULATOR_WITNESS_ORIGIN` как
origin изолированного сервиса со служебным маршрутом `/witness`.

Каталог принимает до 128 файлов, до 16 МиБ на файл, до 40 МиБ суммарно и
до восьми одновременных файловых передач каталога. Пустые и повреждённые
байты допустимы как тестовые данные. Первичный формат определяется по
известным сигнатурам. Проверку целостности выполняет media worker.
Сброс и штатная остановка освобождают временный каталог.

По умолчанию polling хранит 512 позиций. `PUT /__test__/events/retention`
задаёт другое число или TTL. Устаревший marker получает синтетический
`409 marker.expired`. Нижняя граница `oldest_marker` доступна в
`GET /__test__/state`. [Формы запросов и правила доставки](../../packages/contracts/max/emulator.md#каталог-файлов-s2-13).

## Подключение maxapi и передача Dev2

Настройки адаптера Backend при запуске обоих процессов на хосте.

```dotenv
MAX_MODE=mock
MAX_API_BASE_URL=http://localhost:8081
```

На стороне SDK используется токен из окружения.

```python
import os

from maxapi import Bot

bot = Bot(token=os.environ["MAX_EMULATOR_TOKEN"], auto_requests=False)
bot.set_api_url("http://localhost:8081")
```

`auto_requests=False` отключает дополнительную загрузку чата для событий v0.
Отправитель, адресат и вложения доступны в самом событии.
В mock-режиме Dev2 должен выбрать синтетический токен вместо настоящего
`MAX_BOT_TOKEN`, направить SDK на `MAX_API_BASE_URL` и обеспечить обработку
и сохранение `marker` согласно [contracts.md](../../docs/contracts.md).
Приёмка первого пути с Backend описана в [S1-16](../../docs/results/sprint1-acceptance.md).

## Проверки и статус

```bash
uv run ruff check .
uv run ruff format --check .
uv run ty check
uv run pytest tests/test_max_emulator.py tests/test_max_emulator_s2_13.py
```

Тесты в `tests/test_max_emulator.py` проверяют polling v0, авторизацию,
формы ответов S1-04, временную неготовность и истечение загрузок,
отказы при нехватке прав и параллельные операции. Интеграционные тесты
поднимают Uvicorn на свободном порту `127.0.0.1` и проверяют SDK-пути
от получения обновления до текстового ответа и от upload до удаления
поста. Версии зависимостей закреплены в `pyproject.toml` и `uv.lock`.

**S1-05 выполнена Dev1 — Ильёй:** реализация и SDK/контрактные тесты вошли
в PR #7 (`5a4ac7a`), где зафиксированы 18 проходящих тестов. Выполненная
задача сохранена в [плане](../../docs/sprints.md#уже-выполнено).
