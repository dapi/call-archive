import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from types import SimpleNamespace

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from archive import asr, store
from archive.api import app
from archive.request_limits import BodyTooLarge, RequestLimits


def test_request_limits_without_buffering():
    async def exercise(parts, length=None, busy=False):
        reads, replies = [], []
        headers = [] if length is None else [(b"content-length", str(length).encode())]
        slots = asyncio.Semaphore(0 if busy else 1)
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/archive/v1/import_call/",
            "root_path": "/archive",
            "headers": headers,
            "app": SimpleNamespace(state=SimpleNamespace(max_request_bytes=8, import_slots=slots)),
        }

        async def receive():
            index = len(reads)
            reads.append(index)
            return {
                "type": "http.request",
                "body": parts[index],
                "more_body": index < len(parts) - 1,
            }

        async def send(message):
            replies.append(message)

        async def downstream(scope, receive, send):
            try:
                while (await receive())["more_body"]:
                    pass
                status = 200
            except BodyTooLarge:
                # Emulate FastAPI translating a receive failure into 400.
                status = 400
            await send({"type": "http.response.start", "status": status, "headers": []})

        await RequestLimits(downstream)(scope, receive, send)
        assert slots.locked() == busy
        return replies, reads

    for length, reads_expected in [(9, []), (None, [0, 1]), (1, [0, 1])]:
        replies, reads = asyncio.run(exercise([b"1234", b"56789", b"unread"], length))
        assert replies[0]["status"] == 413
        assert b"request_too_large" in replies[1]["body"]
        assert reads == reads_expected
    assert asyncio.run(exercise([b"12345678"], 8))[0][0]["status"] == 200
    replies, reads = asyncio.run(exercise([], busy=True))
    assert replies[0]["status"] == 429
    assert (b"retry-after", b"1") in replies[0]["headers"]
    assert not reads


def test_chunked_rejection_is_413_in_fastapi():
    test_app = FastAPI()
    test_app.state.max_request_bytes = 8
    test_app.state.import_slots = asyncio.Semaphore(1)
    test_app.add_middleware(RequestLimits)

    @test_app.post("/v1/import_call")
    def handler(payload: dict):
        pytest.fail("oversized JSON reached the handler")

    with TestClient(test_app) as client:
        response = client.post(
            "/v1/import_call",
            content=iter([b'{"one":', b"1234}"]),
            headers={"Content-Type": "application/json"},
        )
    assert response.request.headers["Transfer-Encoding"] == "chunked"
    assert response.status_code == 413
    assert response.json()["max_request_bytes"] == 8
    assert response.headers["Cache-Control"] == "private, no-store"


def test_import_admission_and_release(clients, monkeypatch):
    entered, release = Event(), Event()
    original = store.ingest
    lock = Lock()
    active = 0

    def blocked(*args):
        nonlocal active
        with lock:
            active += 1
            if active == 2:
                entered.set()
        assert release.wait(10)
        return original(*args)

    monkeypatch.setattr(store, "ingest", blocked)
    data = {
        "authority": "synthetic",
        "native_id": "1",
        "operation_id": "1",
        "artifacts": [{"role": "transcript", "name": "test.txt", "text": "Синтетика"}],
    }
    with ThreadPoolExecutor(2) as run:
        initial = [
            run.submit(clients, 0, "import_call", **(data | {"operation_id": str(i + 2)}))
            for i in range(2)
        ]
        try:
            assert entered.wait(5)
            response = clients(0, "import_call", **data)
            assert response.status_code == 429
            assert response.json()["code"] == "import_busy"
            assert response.headers["Retry-After"] == "1"
            assert clients(0, "list_calls").status_code == 200
        finally:
            release.set()
        for job in initial:
            job.result().raise_for_status()
    assert clients(0, "import_call", **data).json()["state"] == "done"


def test_asr_disabled_does_not_enqueue_and_can_retry(clients, monkeypatch):
    monkeypatch.setattr(
        "archive.media.upload",
        lambda *_: {
            "uri": "s3://synthetic/sources/audio",
            "version_id": "1",
        },
    )
    response = (
        clients(
            1,
            "import_call",
            operation_id="import",
            authority="synthetic",
            native_id="1",
            projects=["a"],
            artifacts=[{"role": "audio", "name": "test.wav", "base64_data": "AA=="}],
        )
        .raise_for_status()
        .json()
    )
    assert response["state"] == "done"
    req = {"key": response["call_id"], "media_id": response["added"][0], "operation_id": "asr"}
    assert clients(1, "asr_status").status_code == 403
    disabled = clients(1, "retranscribe", **req)
    assert disabled.status_code == 503
    assert disabled.json()["detail"]["code"] == "asr_disabled"
    assert clients(1, "get_import_status", operation_id="asr").status_code == 404
    assert clients(0, "asr_status").json() == {
        "enabled": False,
        "pending": 0,
        "running": 0,
        "retry": 0,
        "failed": 0,
        "oldest_waiting_seconds": None,
    }

    # Enable queue intake without starting a worker: advance it deterministically below.
    monkeypatch.setenv("ASR_URL", "synthetic")
    saved = clients(1, "retranscribe", **req).raise_for_status().json()
    assert clients(1, "retranscribe", **req).json() == saved
    assert clients(2, "get_import_status", operation_id="asr").status_code == 404

    def check(state, attempts):
        status = clients(1, "get_import_status", operation_id="asr").json()
        assert status == {**saved, "state": state, "attempts": attempts, "asr_enabled": True}
        aggregate = clients(0, "asr_status").json()
        assert aggregate["enabled"] and aggregate[state] == 1
        assert sum(aggregate[k] for k in ("pending", "running", "retry", "failed")) == 1
        if state in ("pending", "retry"):
            assert aggregate["oldest_waiting_seconds"] >= 0
        else:
            assert aggregate["oldest_waiting_seconds"] is None

    def fail(_):
        check("running", attempt)
        raise ValueError("synthetic failure")

    monkeypatch.setattr(asr, "transcribe", fail)
    check("pending", 0)
    with app.state.pool.connection() as db:
        db.execute(
            "UPDATE asr_jobs SET created_at=now()-interval '2 minutes' WHERE id=%s",
            (saved["job"],),
        )
    assert clients(0, "asr_status").json()["oldest_waiting_seconds"] >= 120
    for attempt in range(1, 4):
        with psycopg.connect(os.environ["TEST_DATABASE_URL"], row_factory=dict_row) as db:
            db.execute("UPDATE asr_jobs SET retry_at=now() WHERE id=%s", (saved["job"],))
        with pytest.raises(ValueError, match="synthetic failure"):
            asr.process(app.state.pool)
        check("retry" if attempt < 3 else "failed", attempt)
    assert not asr.process(app.state.pool)

    with app.state.pool.connection() as db:
        db.execute(
            "UPDATE asr_jobs SET state='running',retry_at=now() WHERE id=%s", (saved["job"],)
        )
    check("failed", 3)
    assert not asr.process(app.state.pool)

    monkeypatch.delenv("ASR_URL")
    assert clients(1, "retranscribe", **req).json() == saved
    status = clients(1, "get_import_status", operation_id="asr").json()
    assert status["state"] == "failed" and not status["asr_enabled"]
