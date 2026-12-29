import json
import os
import secrets
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

from archive.api import app


@pytest.fixture()
def clients(monkeypatch):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL for a disposable archive_test database")
    with psycopg.connect(url) as db:
        assert db.info.dbname == "archive_test"
        db.execute("CREATE EXTENSION IF NOT EXISTS vector")
        db.execute(Path("archive/schema.sql").read_text())
        db.execute("TRUNCATE meetings,operations,asr_jobs,media_uploads CASCADE")
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.delenv("MAX_REQUEST_BYTES", raising=False)
    monkeypatch.delenv("IMPORT_CONCURRENCY", raising=False)
    users = [
        {
            "actor": name,
            "token": secrets.token_urlsafe(32),
            "projects": projects,
            "personal": not projects,
            "permissions": ["read", "edit", "import", "asr"] + ([] if projects else ["migrate"]),
        }
        for name, projects in [("owner", []), ("alpha", ["a"]), ("beta", ["b"])]
    ]
    monkeypatch.setenv("IDENTITIES", json.dumps(users))
    monkeypatch.delenv("JINA_URL", raising=False)
    monkeypatch.delenv("ASR_URL", raising=False)
    with TestClient(app) as client:

        def call(actor, op, **kwargs):
            headers = {"Authorization": "Bearer " + users[actor]["token"]}
            if op.startswith(("original/", "media/")):
                return client.get("/v1/" + op, headers=headers)
            return client.post("/v1/" + op, json=kwargs, headers=headers)

        def put(actor, content, headers):
            return client.put(
                "/v1/uploads",
                content=content,
                headers={"Authorization": "Bearer " + users[actor]["token"], **headers},
            )

        call.put = put
        yield call
