import json
import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

from archive import search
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
        db.execute("TRUNCATE meetings,operations,asr_jobs CASCADE")
    monkeypatch.setenv("DATABASE_URL", url)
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
    with TestClient(app) as client:

        def call(actor, op, **kwargs):
            headers = {"Authorization": "Bearer " + users[actor]["token"]}
            if op.startswith(("original/", "media/")):
                return client.get("/v1/" + op, headers=headers)
            return client.post("/v1/" + op, json=kwargs, headers=headers)

        yield call


def source(num=1):
    return {
        "authority": "synthetic",
        "native_id": str(num),
        "operation_id": str(num),
        "title": "Проверка встречи",
        "recorded_at": "2026-12-27T14:00:00+03:00",
        "projects": ["a"],
        "artifacts": [
            {
                "role": "transcript",
                "name": "raw.txt",
                "text": "Первый абзац.\nОбсуждали сроки поставки.",
            }
        ],
    }


def test_import_and_scoping(clients):
    data = source()
    with ThreadPoolExecutor(max_workers=3) as executor:
        replies = list(executor.map(lambda _: clients(0, "import_call", **data), range(3)))
    assert all(r.status_code == 200 for r in replies)
    assert len({r.json()["call_id"] for r in replies}) == 1
    key = replies[0].json()["call_id"]
    assert clients(0, "import_call", **(data | {"title": "Другой"})).status_code == 409
    assert clients(1, "list_calls").json()["total"] == 1
    assert clients(2, "list_calls").json()["total"] == 0
    assert clients(2, "read_transcript", key=key).status_code == 404
    assert clients(2, "search_calls", query="сроки").json()["results"] == []
    assert clients(1, "search_calls", query="поставка").json()["results"][0]["call_id"] == key
    assert clients(1, "update_call", key=key, revision=1, projects=["b"]).status_code == 403
    assert clients(1, "update_call", key=key, revision=1, title="Новая тема").status_code == 200
    assert clients(1, "update_call", key=key, revision=1, title="Гонка").status_code == 409
    assert clients(0, "import_call", **(data | {"operation_id": "replay"})).json()["added"] == []
    assert clients(0, "get_call", key=key).json()["title"] == "Новая тема"
    assert len(clients(0, "call_history", key=key).json()["changes"]) == 2


def test_versions_meetings_and_lines(clients):
    first = clients(0, "import_call", **source()).json()["call_id"]
    second = clients(0, "import_call", **source(2)).json()["call_id"]
    assert clients(1, "suggest_meetings", key=first).json()["candidates"][0]["id"] == second
    assert clients(1, "merge_meetings", calls={first: 1, second: 1}).status_code == 200
    raw = clients(0, "read_transcript", key=first, start_line=2).json()
    assert raw["text"] == "Обсуждали сроки поставки."
    changed = source()
    changed.update(operation_id="later", preferred="raw.txt")
    long = "Длинная запись.\n" * 40000
    changed["artifacts"][0]["text"] = long
    assert clients(0, "import_call", **changed).status_code == 200
    assert (
        clients(0, "read_transcript", key=first, version=raw["version"], start_line=2).json() == raw
    )
    parts = []
    offset = 0
    while offset is not None:
        part = clients(0, "read_transcript", key=first, offset=offset).json()
        parts.append(part["text"])
        offset = part["next_offset"]
    assert "".join(parts) == long
    assert clients(0, "read_transcript", key=second, version=raw["version"]).status_code == 404


def test_processor(clients):
    import base64

    data = source()
    key = clients(0, "import_call", **data).json()["call_id"]
    (row,) = clients(0, "processor_files").json()["files"]
    for operation in ("processor_files", "processor_batch"):
        assert clients(1, operation, ids=[row["id"]]).status_code in (403, 404)
    batch = clients(0, "processor_batch", ids=[row["id"]]).json()["files"]
    assert base64.b64decode(batch[0]["data"]).decode() == data["artifacts"][0]["text"]
    assert clients(0, "update_call", key=key, revision=1, title="Правка").is_success
    change = data | {
        "operation_id": "stage",
        "metadata": {"processor": "import-worker", "summary": "Итог", "display": {"private": True}},
    }
    for _ in range(2):
        assert clients(0, "import_call", **change).is_success
    card = clients(1, "get_call", key=key).json()
    assert card["title"] == "Правка" and card["summary"] == "Итог" and card["revision"] == 3
    assert not card["display"] and "private" not in clients(1, "call_history", key=key).text


def test_vector_search(clients, monkeypatch):
    clients(0, "import_call", **source())
    monkeypatch.setenv("JINA_URL", "http://localhost/v1/embeddings")
    if not os.getenv("JINA_SOCKET"):
        monkeypatch.setattr(
            search, "embed", lambda texts, task: [json.dumps([1.0] * 1024) for _ in texts]
        )
    with app.state.pool.connection() as db:
        search.index_terms(db)
        assert search.index_batch(db) == 1
    result = clients(1, "search_calls", query="Когда привезут товары?").json()
    assert result["mode"] == "hybrid" and len(result["results"]) == 1
    assert clients(2, "search_calls", query="Когда привезут товары?").json()["results"] == []


def test_identical_embeddings_receive_the_same_weight(clients, monkeypatch):
    for num in (1, 2):
        assert clients(0, "import_call", **source(num)).status_code == 200
    monkeypatch.setenv("JINA_URL", "http://localhost/v1/embeddings")
    monkeypatch.setattr(
        search, "embed", lambda texts, task: [json.dumps([1.0] * 1024)] * len(texts)
    )
    with app.state.pool.connection() as db:
        search.index_terms(db)
        assert search.index_batch(db) == 2
    rows = clients(1, "search_calls", query="Товары").json()["results"]
    assert len(rows) == 2
    assert rows[0]["score"] == rows[1]["score"] == pytest.approx(0.2)


def test_snapshot_and_original(clients):
    data = source()
    data["artifacts"][0]["text"] = "\ufeffОдин\r\nСрок поставки\r\n"
    key = clients(0, "import_call", **data).json()["call_id"]
    row = clients(0, "verify_import", key=key).json()["artifacts"][0]
    original = f"original/{key}/{row['id']}"
    assert clients(1, original).content == data["artifacts"][0]["text"].encode()
    assert clients(2, original).status_code == 404
    snapshot = {
        "profile": "test",
        "projects": [],
        "items": [row | {"key": "synthetic/1", "path": "alias/file.txt"}],
    }
    assert clients(1, "register_snapshot", **snapshot).status_code == 404
    assert clients(0, "register_snapshot", **snapshot).json()["verified"] == 1
    assert clients(0, "register_snapshot", **snapshot).json()["verified"] == 1
    path = "legacy://sources/alias/file.txt#L2"
    assert clients(1, "read_transcript", key=path).json()["text"] == "Срок поставки\r\n"
    assert clients(2, "read_transcript", key=path).status_code == 404
    hit = clients(1, "search_calls", query="неизвестный срок").json()["results"][0]
    assert clients(1, "read_transcript", key=hit["uri"]).json()["text"] == hit["passage"]
    assert clients(2, "read_transcript", key=hit["uri"]).status_code == 404
    snapshot["items"][0]["size"] = 1
    assert clients(0, "register_snapshot", **snapshot).status_code == 409
