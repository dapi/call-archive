import asyncio
import hashlib
import io

import pytest
from botocore.exceptions import ClientError
from starlette.requests import ClientDisconnect

from archive import media, uploads
from archive.api import app
from archive.models import Import


class S3:
    def __init__(self):
        self.objects = {}
        self.parts = []
        self.aborts = 0
        self.writes = 0

    def head_object(self, Key, **kw):
        if Key not in self.objects:
            raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")
        return {"VersionId": "v1"}

    def create_multipart_upload(self, **kw):
        self.parts = []
        return {"UploadId": "part-id"}

    def upload_part(self, Body, PartNumber, UploadId, **kw):
        assert UploadId == "part-id" and PartNumber == len(self.parts) + 1
        assert len(Body) <= uploads.PART_SIZE
        self.parts.append(bytes(Body))
        return {"ETag": str(PartNumber)}

    def complete_multipart_upload(self, Key, MultipartUpload, **kw):
        assert [p["ETag"] for p in MultipartUpload["Parts"]] == [
            str(i + 1) for i in range(len(self.parts))
        ]
        self.objects[Key] = b"".join(self.parts)
        self.writes += 1
        return {"VersionId": "v1"}

    def abort_multipart_upload(self, UploadId, **kw):
        assert UploadId == "part-id"
        self.aborts += 1

    def get_object(self, Key, VersionId, **kw):
        assert VersionId == "v1"
        return {"Body": io.BytesIO(self.objects[Key]), "VersionId": VersionId}


@pytest.fixture
def storage(monkeypatch):
    s3 = S3()
    monkeypatch.setenv("S3_BUCKET", "synthetic")
    monkeypatch.setattr(media, "s3", lambda: s3)
    monkeypatch.setattr(uploads, "PART_SIZE", 4)
    return s3


def headers(body):
    return {
        "Content-Type": "application/octet-stream",
        "X-Content-Size": str(len(body)),
        "X-Content-SHA256": hashlib.sha256(body).hexdigest(),
    }


def test_upload_and_scoped_import_replay(clients, storage):
    data = b"012345678"
    receipt = clients.put(1, data, headers(data)).raise_for_status().json()
    assert set(receipt) == {"upload_id", "sha256", "size"}
    assert storage.parts == [b"0123", b"4567", b"8"]
    assert clients.put(1, data, headers(data)).json() == receipt
    assert clients.put(2, b"123456789", headers(data)).status_code == 409
    assert storage.writes == 1 and storage.aborts == 0
    artifact = dict(receipt, name="audio.wav", role="audio")
    info = {"operation_id": "op", "authority": "demo", "native_id": "42", "projects": ["a"]}

    def send(actor=1, **changes):
        return clients(actor, "import_call", **info, artifacts=[artifact | changes])

    info["projects"] = ["b"]
    assert send(2).status_code == 404
    assert send().status_code == 403
    info["projects"] = ["a"]
    assert send(size=10).status_code == 404
    assert send(sha256="0" * 64).status_code == 404
    assert send(text="extra").status_code == 422
    assert send(role="transcript").status_code == 422
    assert send(upload_id=None, locator={"uri": "s3://synthetic/sources/test"}).status_code == 403
    assert clients(1, "list_calls").json()["total"] == 0
    key = next(iter(storage.objects))
    storage.objects[key] = b"corrupt"
    assert send().status_code == 409
    storage.objects[key] = data
    result = send().raise_for_status().json()
    assert result["state"] == "done" and send().json() == result
    assert send(name="other").status_code == 409
    assert clients(1, "get_import_status", operation_id="op").json() == result
    assert clients(2, "get_call", key=result["call_id"]).status_code == 404


def test_legacy_fingerprint_has_no_new_fields():
    req = Import(
        operation_id="op",
        authority="demo",
        native_id="id",
        artifacts=[{"name": "a", "role": "audio", "base64_data": "AA=="}],
    )
    assert "upload_id" not in req.model_dump(mode="json")["artifacts"][0]


def test_headers_limits_and_rejection(clients, storage, monkeypatch):
    data = b"12345"
    h = headers(data)
    assert clients.put(1, data, {}).status_code == 415
    assert clients.put(1, data, h | {"X-Content-SHA256": "bad"}).status_code == 422
    assert clients.put(1, data, h | {"Authorization": ""}).status_code == 401
    monkeypatch.setattr(app.state.users[1], "permissions", {"read"})
    assert clients.put(1, data, h).status_code == 403
    monkeypatch.setattr(app.state, "max_request_bytes", 5)
    for body, header in [(b"123456", h), (iter([data]), headers(b"123456"))]:
        assert clients.put(0, body, header).status_code == 413
    assert storage.aborts == 0
    resp = clients.put(0, iter([data, b"x"]), h)
    assert resp.status_code == 413 and resp.json()["max_request_bytes"] == 5
    assert storage.aborts == 1
    assert clients.put(0, b"1234", h).status_code == 409
    assert clients.put(0, b"54321", h).status_code == 409
    assert storage.aborts == 3
    assert clients.put(0, data, h).is_success
    monkeypatch.setattr(app.state, "import_slots", asyncio.Semaphore(0))
    assert clients.put(0, data, h).status_code == 429


@pytest.mark.parametrize("failure", ["upload_part", "complete_multipart_upload"])
def test_storage_failure_aborts(clients, storage, monkeypatch, failure):
    def fail(**kwargs):
        raise RuntimeError("private error")

    monkeypatch.setattr(storage, failure, fail)
    response = clients.put(0, b"12345", headers(b"12345"))
    assert response.status_code == 503 and "private" not in response.text
    assert storage.aborts == 1 and not storage.objects


@pytest.mark.parametrize("error", [ClientDisconnect, asyncio.CancelledError])
def test_cancelled_stream_aborts(storage, error):
    async def stream():
        yield b"1"
        yield b"23456"
        raise error()

    with pytest.raises(error):
        asyncio.run(uploads.receive(stream(), "0" * 64, 10))
    assert storage.parts == [b"1234"]
    assert storage.aborts == 1 and not storage.objects


def test_task_cancelled_while_s3_creates_upload(storage, monkeypatch):
    from threading import Event

    entered, finish = Event(), Event()
    original = storage.create_multipart_upload

    def create(**kwargs):
        entered.set()
        assert finish.wait(5)
        return original(**kwargs)

    async def stream():
        yield b"abc"

    async def exercise():
        task = asyncio.create_task(uploads.receive(stream(), "0" * 64, 3))
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    monkeypatch.setattr(storage, "create_multipart_upload", create)
    asyncio.run(exercise())
    assert storage.aborts == 1 and not storage.objects


def test_recovery_only_aborts_inactive_stream_uploads():
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from archive.cleanup_uploads import cleanup

    cutoff = datetime.now(UTC) - timedelta(days=1)
    old = cutoff - timedelta(hours=1)
    key = uploads.PREFIX + "a" * 64
    aborted = []

    def listing(Bucket):
        assert Bucket == "demo"
        for ident, name, date in [
            ("other", "sources/external", old),
            ("unknown", key + "/other", old),
            ("recent", key, cutoff),
            ("active", key, old),
            ("idle", key, old),
            ("empty", key, old),
        ]:
            yield {"Uploads": [{"UploadId": ident, "Key": name, "Initiated": date}]}

    def parts(UploadId, **kwargs):
        assert UploadId in {"idle", "empty", "active"}
        if UploadId != "empty":
            yield {"Parts": [{"LastModified": old}]}
        if UploadId == "active":
            yield {"Parts": [{"LastModified": cutoff}]}

    def paginator(kind):
        return SimpleNamespace(
            paginate={"list_multipart_uploads": listing, "list_parts": parts}[kind]
        )

    client = SimpleNamespace(
        get_paginator=paginator, abort_multipart_upload=lambda **kw: aborted.append(kw["UploadId"])
    )
    assert cleanup(client, "demo", cutoff) == (2, 0)
    assert not aborted
    assert cleanup(client, "demo", cutoff, apply=True) == (2, 2)
    assert aborted == ["idle", "empty"]
