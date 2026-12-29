"""Reusable disposable PostgreSQL schema, independent of the emulator version."""

import os
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text


@pytest.fixture
def db_engine():
    url = os.getenv("BACKEND_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Нужен BACKEND_TEST_DATABASE_URL для PostgreSQL-интеграции")
    admin = create_engine(url, hide_parameters=True)
    schema = "test_" + uuid4().hex
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(
        url, connect_args={"options": f"-csearch_path={schema}"}, hide_parameters=True
    )
    config = Config(str(Path(__file__).parents[1] / "apps/backend/alembic.ini"))
    try:
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()
