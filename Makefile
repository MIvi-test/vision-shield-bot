PYTHON ?= python3
.DEFAULT_GOAL := help

.PHONY: help env up infra down restart logs clean test

help:
	@echo "make up       — локальный стенд с эмулятором и панелью"
	@echo "make infra    — только PostgreSQL, RabbitMQ, MinIO и Redis"
	@echo "make env      — дополнить .env без запуска Docker"
	@echo "make test     — тесты Python через uv"
	@echo "make logs     — следить за логами"
	@echo "make down     — остановить стенд с сохранением томов"
	@echo "make restart  — пересоздать стенд с новой историей эмулятора"
	@echo "make clean    — удалить стенд и тома после явного подтверждения"

env:
	@$(PYTHON) infra/scripts/setup_env.py

up infra down logs restart:
	@$(PYTHON) infra/scripts/local_stack.py $@

clean:
	@test "$(CONFIRM)" = "yes" || { echo "Для удаления данных этого проекта выполните make clean CONFIRM=yes"; exit 1; }
	@$(PYTHON) infra/scripts/local_stack.py clean --confirm

test:
	uv run --locked pytest tests
