"""Synthetic migration fixtures. No historical account names or live credentials."""

import pytest
from fastapi import HTTPException

from archive.media import object_args
from loaders.__main__ import parse
from loaders.common import identity, record, submit, text_file


def test_read_only_bucket_prefix(monkeypatch):
    monkeypatch.setenv("S3_BUCKET", "primary")
    monkeypatch.setenv("S3_READ_PREFIXES", '["s3://prior/sources/video/"]')
    loc = {"uri": "s3://prior/sources/video/a.mp4", "version_id": "v1"}
    assert object_args(loc) == {"Bucket": "prior", "Key": "sources/video/a.mp4", "VersionId": "v1"}
    for path in ["video-private/a", "video/../other", "other/a", "video/a?url=x"]:
        with pytest.raises(HTTPException):
            object_args({"uri": "s3://prior/sources/" + path})
    monkeypatch.delenv("S3_READ_PREFIXES")
    with pytest.raises(HTTPException):
        object_args(loc)


def test_explicit_identity():
    args = parse(["voice-memos", ".", "--legacy-identity"])
    assert identity(args, "ABC") == ("local", "", "voice-memo-abc")
    args = parse(["telegram", "--legacy-identity"])
    assert identity(args, "1") == ("telegram", "saved-messages", "1")
    args = parse(["zoom", "--scope", "other"])
    assert identity(args, "id") == ("zoom", "other", "id")
    with pytest.raises(SystemExit):
        parse(["zoom", "--legacy-identity", "--scope", "other"])


def test_legacy_replay_and_links(clients, monkeypatch):
    monkeypatch.setenv("LEGACY_ZOOM_KEYS", "1")
    monkeypatch.setenv("LEGACY_PROCESSOR", "prior-worker")
    monkeypatch.setenv("LEGACY_SOURCE_PREFIX", "repo://example/sources/")
    data = {
        "authority": "zoom",
        "native_id": "a+/=",
        "operation_id": "demo",
        "projects": ["a"],
        "artifacts": [text_file("Line one\nLine two", "old.txt")],
    }
    call = clients(0, "import_call", **data).raise_for_status().json()
    key = "zoom/a-_"
    card = clients(1, "get_call", key=key).raise_for_status().json()
    assert card["id"] == call["call_id"]

    class API:
        def post(self, operation, json):
            return clients(1, operation, **json)

    args = parse(["zoom", "--legacy-identity", "--project", "a", "--apply"])
    for _ in range(2):
        submit(API(), args, record("a+/=", "Demo", None, [text_file("Line one\nLine two")]))
    assert clients(1, "get_call", key=key).json() == card
    assert clients(0, "list_calls").json()["total"] == 1
    for prefix in ("repo://example/sources/", "legacy://sources/"):
        link = prefix + key + "/old.txt#L2"
        assert clients(1, "read_transcript", key=link).json()["text"] == "Line two"
        assert clients(2, "read_transcript", key=link).status_code == 404
    clients(
        0,
        "import_call",
        **dict(
            data,
            operation_id="update",
            metadata={"processor": "prior-worker", "summary": "Updated"},
        ),
    ).raise_for_status()
    assert clients(1, "get_call", key=key).json()["summary"] == "Updated"
    assert clients(2, "get_call", key=key).status_code == 404
