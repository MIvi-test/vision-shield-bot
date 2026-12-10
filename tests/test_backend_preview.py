import hashlib
import io
import secrets
from unittest.mock import Mock
from uuid import uuid4

import pytest
from backend import create_app
from backend.database import MediaOperation, PanelAccount
from backend.passwords import password_hash
from backend.submissions import register_campaign
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_backend_inbox import db_engine as db_engine
from test_backend_moderation import prepare_review


@pytest.fixture
def preview_panel(db_engine):
    password = secrets.token_urlsafe(24)
    image = b"synthetic-sanitized-jpeg"
    with Session(db_engine) as session, session.begin():
        session.add(
            PanelAccount(
                id=uuid4(),
                username="previewmod",
                password_hash=password_hash(password),
                role="moderator",
                active=True,
            )
        )
        campaign = register_campaign(session, "preview", "v1", "Test rules")
    submission_id, _, _ = prepare_review(db_engine, campaign)
    with Session(db_engine) as session, session.begin():
        media = session.scalars(select(MediaOperation)).one()
        media.sanitized_sha256 = hashlib.sha256(image).hexdigest()
        media.sanitized_size = len(image)
        key = media.target_key
    storage = Mock()
    storage.get_object.side_effect = lambda **kwargs: {
        "Body": io.BytesIO(image),
        "ContentLength": len(image),
    }
    app = create_app(
        engine=db_engine,
        allowed_origins=["http://testserver"],
        secure_cookie=False,
        preview_client=storage,
    )
    with TestClient(app) as client:
        yield client, password, submission_id, key, storage, image, db_engine


def test_preview_requires_role_and_reads_sanitized_only(preview_panel):
    client, password, submission_id, key, storage, image, engine = preview_panel
    path = f"/api/submissions/{submission_id}/preview"
    assert client.get(path).status_code == 401
    storage.get_object.assert_not_called()
    assert (
        client.post(
            "/api/auth/login",
            headers={"Origin": "http://testserver"},
            json={"username": "previewmod", "password": password},
        ).status_code
        == 200
    )
    response = client.get(path)
    assert response.status_code == 200 and response.content == image
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["cache-control"] == "no-store"
    storage.get_object.assert_called_once_with(Bucket="sanitized", Key=key)
    with Session(engine) as session, session.begin():
        account = session.scalars(
            select(PanelAccount).where(PanelAccount.username == "previewmod")
        ).one()
        account.role = "organizer"
    assert client.get(path).status_code == 403
    assert storage.get_object.call_count == 1


def test_preview_integrity_and_state_are_enforced(preview_panel):
    client, password, submission_id, key, storage, image, engine = preview_panel
    client.post(
        "/api/auth/login",
        headers={"Origin": "http://testserver"},
        json={"username": "previewmod", "password": password},
    )
    path = f"/api/submissions/{submission_id}/preview"
    storage.get_object.side_effect = lambda **kwargs: {
        "Body": io.BytesIO(b"x" * len(image)),
        "ContentLength": len(image),
    }
    response = client.get(path)
    assert (
        response.status_code == 503 and response.json()["code"] == "preview_unavailable"
    )
    assert image not in response.content
    with Session(engine) as session, session.begin():
        operation = session.scalars(select(MediaOperation)).one()
        operation.state = "rejected"
    storage.reset_mock()
    assert client.get(path).status_code == 404
    storage.get_object.assert_not_called()
    assert client.get(f"/api/submissions/{uuid4()}/preview").status_code == 404
