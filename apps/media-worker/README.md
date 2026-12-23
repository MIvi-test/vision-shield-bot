# Media worker S2-04

Worker использует B2-очереди `media.tasks.1–3` и `media.exhausted`, читает
оригинал из MinIO и проверяет его размер и SHA-256. Принимается согласованный
снимок `media-v0`. Обновление декодера и профиля выполняется согласованно,
чтобы повтор задания давал тот же JPEG на своём неизменяемом ключе.

Декодер работает в дочернем процессе без переменных с учётными данными.
Поддерживаются JPEG, PNG и WebP. Pillow проверяет структуру и декодирует
не более одного кадра с лимитами на пиксели, стороны, время и адресное
пространство. Worker применяет EXIF-ориентацию, преобразует цвет в sRGB,
сводит прозрачность на белый фон и записывает JPEG без исходных метаданных.
Публикация результата с подтверждением предшествует ACK. Временная ошибка
проходит через штатные ступени RabbitMQ, финализатор выдаёт
`media.failed`. Невалидное сообщение отправляется в DLQ в виде digest и
ограниченной диагностики.

Контейнер подключён только к внутренней сети `processing`, использует роли
MinIO и RabbitMQ для media и не получает PostgreSQL, Redis или MAX credentials.
Профиль запуска для mock-стенда:

```bash
docker compose -f compose.yaml -f compose.s2-emulator.yaml \
  -f compose.media-worker.yaml --profile s2-emulator --profile media up -d --build
```

Одноразовый прогон с настоящими MinIO, RabbitMQ, Backend и MAX-эмулятором:

```bash
uv run --locked python infra/scripts/smoke_s2_backend.py \
  --media-worker --browser --emulator-context "$S2_EMULATOR_CONTEXT"
uv run --locked --group media pytest -q tests/test_media_decoder.py
```

Замеры на контрольном наборе и независимая проверка Dev3/Dev4 нужны для
приёмки ресурсных лимитов и файловых границ S2-08.

Аудит зависимостей обнаруживает
[GHSA-rr9w-vmjp-9cg9](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9)
в Pillow 13.0.0. Исправленного релиза в advisory пока нет.
[Исправление upstream](https://github.com/python-pillow/Pillow/commit/f1d7ae17507a9131ee5f7599dd045a6ef4d40e08)
есть в исходниках Pillow. Worker не
вызывает затронутый ImageMath и не декодирует TIFF. Запись оставлена в
аудите. PR остаётся черновиком до решения Dev3 и Dev4 по зависимости.
