"""Synthetic source contracts only. Never invoke live providers or read personal folders."""

import json
import sqlite3
from pathlib import Path

import httpx
import pytest

from loaders import krisp, local, mymeet, telegram, voice_memos, youtube, zoom
from loaders.__main__ import main, parse
from loaders.common import download, submit

STAMP = "2026-03-04T10:00:00Z"
VTT = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello"
WINDOW = ["--since", "2026-03-01", "--until", "2026-03-05"]


def options(name, *extra):
    return parse([name, "--scope", "demo", *map(str, extra)])


def test_zoom_oauth_pages_and_cdn(monkeypatch):
    monkeypatch.delenv("ZOOM_ACCESS_TOKEN", raising=False)
    for var in ["ZOOM_ACCOUNT_ID", "ZOOM_CLIENT_ID", "ZOOM_CLIENT_SECRET"]:
        monkeypatch.setenv(var, "sample")
    monkeypatch.setenv("ZOOM_DOWNLOAD_HOSTS", "cdn.example.org")

    def reply(request):
        if request.url.path == "/oauth/token":
            assert request.headers["authorization"].startswith("Basic ")
            return httpx.Response(200, json={"access_token": "sample"})
        if request.url.host == "download.zoom.us":
            assert "authorization" not in request.headers
            return httpx.Response(302, headers={"Location": "https://cdn.example.org/test"})
        if request.url.host == "cdn.example.org":
            assert "authorization" not in request.headers
            return httpx.Response(200, content=VTT)
        assert request.headers["authorization"] == "Bearer sample"
        if request.url.path == "/transcript":
            return httpx.Response(302, headers={"Location": "https://download.zoom.us/test"})
        if request.url.path == "/audio":
            return httpx.Response(200, content=b"audio")
        assert request.url.path == "/v2/accounts/me/recordings"
        if "next_page_token" not in request.url.params:
            return httpx.Response(200, json={"meetings": [], "next_page_token": "next"})
        meeting = {
            "uuid": "id/1=",
            "start_time": STAMP,
            "recording_files": [
                {
                    "id": "1",
                    "recording_type": "audio_transcript",
                    "status": "completed",
                    "download_url": "https://zoom.us/transcript",
                },
                {
                    "id": "2",
                    "file_type": "M4A",
                    "status": "completed",
                    "download_url": "https://zoom.us/audio",
                },
                {"id": "3", "file_type": "MP4", "status": "processing"},
            ],
        }
        return httpx.Response(200, json={"meetings": [meeting]})

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        (item,) = zoom.load(options("zoom", *WINDOW, "--media", "--base64"), client)
        assert "base64_data" in item["artifacts"][2]
        for streamed in zoom.load(options("zoom", *WINDOW, "--media"), client):
            path = streamed["artifacts"][2]["_source"]
            assert path.read_bytes() == b"audio"
        assert not path.exists()
    assert item["native_id"] == "id/1="
    assert [a["role"] for a in item["artifacts"]] == ["transcript", "subtitles", "audio"]
    assert item["artifacts"][0]["text"].endswith("Hello\n")
    assert item["artifacts"][1]["text"].encode() == VTT


def test_krisp_sections_and_empty_page(monkeypatch):
    def command(tool, *args):
        if "search" in tool:
            return json.dumps(
                {"structuredContent": {"meetings": [{"meeting_id": "k1", "date": STAMP}]}}
            )
        doc = "# Summary\nPrivate\n## Transcript 1\nHello\n# Recording Download Link\nhttps://example.org"
        return json.dumps({"structuredContent": {"results": [{"id": "k1", "document": doc}]}})

    monkeypatch.setattr(krisp, "command", command)
    (item,) = krisp.load(options("krisp", *WINDOW), None)
    assert item["artifacts"][0]["text"] == "## Transcript 1\nHello\n"
    monkeypatch.setattr(krisp, "command", lambda *a: '{"structuredContent":{"meetings":[]}}')
    assert list(krisp.load(options("krisp", *WINDOW), None)) == []


def test_mymeet_report_and_media(monkeypatch):
    monkeypatch.setenv("MYMEET_API_KEY", "sample")
    report = {
        "meetingId": "a",
        "date": STAMP,
        "status": "processed",
        "file_path": "https://storage.yandexcloud.net/example/movie.mp4?signature=private",
        "chapters": [
            {"transcript": [{"timestamp": "0:05", "speaker": {"speaker": "A"}, "text": "Hello"}]}
        ],
    }

    def reply(request):
        if request.url.host == "storage.yandexcloud.net":
            assert "x-api-key" not in request.headers
            return httpx.Response(200, content=b"movie")
        assert request.headers["x-api-key"] == "sample"
        if request.url.path.endswith("report"):
            return httpx.Response(200, json={"followup_v2": report})
        return httpx.Response(
            200,
            json={
                "total": 2,
                "followups": [{"id": "a", "status": "processed"}, {"id": "b", "status": "pending"}],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        (item,) = mymeet.load(options("mymeet", "--media", "--base64"), client)
        assert "base64_data" in item["artifacts"][1]
        for streamed in mymeet.load(options("mymeet", "--media"), client):
            path = streamed["artifacts"][1]["_source"]
            assert path.read_bytes() == b"movie"
        assert not path.exists()
        assert item["artifacts"][0]["text"] == "[0:05] A: Hello\n"
        assert item["artifacts"][1]["role"] == "video"
        assert "signature" not in str(item)
        report["date"] = "Wed, 04 Mar 2026 10:00:00 GMT"
        assert (
            next(mymeet.load(options("mymeet"), client))["recorded_at"]
            == "2026-03-04T10:00:00+00:00"
        )
        report["date"] = STAMP[:-1]
        assert next(mymeet.load(options("mymeet"), client))["recorded_at"] is None
        report["meetingId"] = "other"
        with pytest.raises(ValueError):
            list(mymeet.load(options("mymeet"), client))


def test_telegram_only_supported_media(monkeypatch):
    monkeypatch.setenv("TGCLI_SAVED_MESSAGES_CHAT_ID", "123")
    downloads = []

    def invoke(args):
        assert args[args.index("--chat") + 1] == "123"
        if "list" in args:
            return json.dumps(
                {
                    "messages": [
                        {"messageId": i, "media": {"type": kind}, "date": STAMP}
                        for i, kind in enumerate(["photo", "voice", "video_note"])
                    ]
                }
            ).encode()
        out = Path(args[-1])
        downloads.append(out)
        out.write_bytes(b"fixture")

    monkeypatch.setattr(telegram, "run", invoke)
    items = list(telegram.load(options("telegram", "--base64"), None))
    assert all("base64_data" in i["artifacts"][0] for i in items)
    assert [i["artifacts"][0]["role"] for i in items] == ["audio", "video"]
    for streamed in telegram.load(options("telegram"), None):
        assert streamed["artifacts"][0]["_source"].read_bytes() == b"fixture"
    assert all(not path.exists() for path in downloads)


def test_voice_memos_read_only(tmp_path):
    path = tmp_path / "CloudRecordings.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE ZCLOUDRECORDING(ZUNIQUEID,ZPATH,ZDATE)")
    db.executemany(
        "INSERT INTO ZCLOUDRECORDING VALUES(?,?,?)", [("a", "memo.m4a", 1), ("b", "pending.m4a", 2)]
    )
    db.commit()
    db.close()
    raw = path.read_bytes()
    (tmp_path / "memo.m4a").write_bytes(b"audio")
    (item,) = voice_memos.load(options("voice-memos", tmp_path), None)
    assert item["artifacts"][0]["_source"] == tmp_path / "memo.m4a"
    assert item["recorded_at"] == "2001-01-01T00:00:01+00:00"
    assert item["native_id"] == "a" and path.read_bytes() == raw


def test_youtube_offline_export(tmp_path):
    (tmp_path / "video.info.json").write_text('{"id":"abcdefghijk","title":"Test"}')
    (tmp_path / "video.en.vtt").write_bytes(VTT)
    (tmp_path / "video.mp4").write_bytes(b"video")
    (item,) = youtube.load(options("youtube", tmp_path, "--media"), None)
    assert [f["role"] for f in item["artifacts"]] == ["subtitles", "video"]
    assert item["artifacts"][1]["_source"] == tmp_path / "video.mp4"


def test_preview_is_offline_and_private(monkeypatch, tmp_path, capsys):
    path = tmp_path / "speech.txt"
    path.write_text("hidden text")
    args = [
        "local",
        "--id",
        "x",
        "--scope",
        "demo",
        "--title",
        "hidden title",
        "--recorded-at",
        STAMP,
        "--transcript",
        str(path),
    ]
    monkeypatch.delenv("CALL_ARCHIVE_TOKEN", raising=False)
    monkeypatch.setattr(
        httpx.Client, "send", lambda *a, **kw: pytest.fail("Unexpected network access")
    )
    assert main(args) == 0
    assert main(args + ["--apply"]) == 1
    output = capsys.readouterr()
    assert "preview 1" in output.out
    assert "hidden" not in output.out + output.err


def test_local_roundtrip(clients, tmp_path):
    class API:
        def post(self, operation, json):
            return clients(1, operation, **json)

    path = tmp_path / "note.txt"
    path.write_text("Поставка во вторник.")
    args = options(
        "local",
        "--id",
        "42",
        "--title",
        "Test",
        "--recorded-at",
        STAMP,
        "--transcript",
        path,
        "--project",
        "a",
        "--apply",
    )
    for _ in range(2):
        submit(API(), args, next(local.load(args, None)))
    assert clients(1, "list_calls").json()["total"] == 1
    (hit,) = clients(1, "search_calls", query="поставка").json()["results"]
    assert hit["key"] == "local/demo/42"
    assert clients(1, "read_transcript", key=hit["uri"]).json()["text"] == path.read_text()


def test_reject_unknown_redirect():
    def reply(request):
        assert request.url.host == "zoom.us"
        return httpx.Response(302, headers={"location": "https://example.org/private"})

    with httpx.Client(transport=httpx.MockTransport(reply)) as client, pytest.raises(ValueError):
        download(client, "https://zoom.us/file", lambda host: host == "zoom.us")


def test_asr_replay_reuses_job(clients, monkeypatch):
    monkeypatch.setenv("ASR_URL", "synthetic")
    monkeypatch.setattr("archive.media.upload", lambda stream, sha, size: {"key": sha})
    jobs = []

    class API:
        def post(self, operation, json):
            response = clients(1, operation, **json)
            if operation == "retranscribe":
                jobs.append(response.json()["job"])
            return response

    args = options("telegram", "--apply", "--asr", "--project", "a")
    item = telegram.record("42", "Test", STAMP, [telegram.media(b"audio", "voice.ogg")])
    for _ in range(2):
        submit(API(), args, item)
    assert len(jobs) == 2 and jobs[0] == jobs[1]


def test_shared_inventory_rejects_repeated_pages_and_foreign_documents(monkeypatch):
    from datetime import date

    day = date(2026, 2, 1)
    with pytest.raises(ValueError, match="Repeated Zoom"):
        list(zoom.iter_recordings(lambda _: {"meetings": [], "next_page_token": "same"}, day, day))
    monkeypatch.setattr(
        krisp, "command", lambda *a: '{"structuredContent":{"results":[{"id":"other"}]}}'
    )
    with pytest.raises(ValueError, match="Unexpected Krisp"):
        krisp.get_documents(["demo"])
    with pytest.raises(ValueError, match="prefix"):
        telegram.list_messages("1", 1, invoke=lambda _: 'unexpected\n{"messages":[]}')


def test_shared_voice_inventory_and_local_identity(tmp_path):
    import hashlib

    path = tmp_path / "demo.qta"
    path.write_bytes(b"fixture")
    with sqlite3.connect(tmp_path / "CloudRecordings.db") as db:
        db.execute("CREATE TABLE ZCLOUDRECORDING(ZUNIQUEID,ZPATH,ZDATE,ZDURATION)")
        db.execute("INSERT INTO ZCLOUDRECORDING VALUES ('a','demo.qta',0,2.5)")
        db.execute("INSERT INTO ZCLOUDRECORDING VALUES ('b','missing.qta',1,5)")
    (row,) = voice_memos.recordings(tmp_path, suffixes={".qta"}, newest_first=False)
    assert row["duration_seconds"] == 2.5
    assert row["recorded_at"].isoformat() == "2001-01-01T00:00:00+00:00"
    digest = hashlib.sha256(b"fixture").hexdigest()
    assert local.sha256_file(row["audio"]) == digest
    assert local.stable_local_key(path, digest) == "demo-" + digest[:12]


def test_shared_krisp_retry_and_fallback(monkeypatch):
    import subprocess
    import time

    replies = iter(
        [
            subprocess.TimeoutExpired("krisp", 1),
            b"{",
            b"## Transcript\n123\n# Recording Download Link\nprivate",
        ]
    )

    def invoke(args, **kwargs):
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(time, "sleep", lambda _: None)
    monkeypatch.setattr(krisp, "run", invoke)
    monkeypatch.setenv("KRISP_MAX_ATTEMPTS", "2")
    assert krisp.extract_transcript(krisp.get_documents(["demo"])["demo"]) == "## Transcript\n123\n"


@pytest.mark.parametrize("flags", [[], ["--stream"]])
def test_streaming_loader_does_not_buffer_or_send_paths(tmp_path, monkeypatch, flags):
    import hashlib
    from uuid import uuid4

    path = tmp_path / "private-name.wav"
    body = b"x" * (1024**2 + 13)
    path.write_bytes(body)
    args = options(
        "local",
        *flags,
        "--id",
        "recording",
        "--file",
        path,
        "--title",
        "Test",
        "--recorded-at",
        STAMP,
    )
    sha = hashlib.sha256(body).hexdigest()
    receipt = {"upload_id": str(uuid4()), "sha256": sha, "size": len(body)}
    operations = []

    class API:
        def put(self, operation, content, headers):
            assert operation == "uploads" and headers["X-Content-SHA256"] == sha
            assert [len(c) for c in content] == [1024**2, 13]
            return httpx.Response(200, json=receipt, request=httpx.Request("PUT", "http://test"))

        def post(self, operation, json):
            if operation == "import_call":
                assert str(path) not in str(json) and "base64_data" not in str(json)
                assert json["artifacts"][0]["upload_id"] == receipt["upload_id"]
                operations.append(json["operation_id"])
                result = {"call_id": "call"}
            else:
                assert operation == "get_call"
                result = {
                    "preferred": None,
                    "artifacts": [
                        {"name": "recording.wav", "role": "audio", "sha256": sha, "id": "media"}
                    ],
                }
            return httpx.Response(200, json=result, request=httpx.Request("POST", "http://test"))

    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail("buffered the file"))
    item = next(local.load(args, None))
    assert submit(None, args, item) == "preview"
    args.apply = True
    for _ in range(2):
        assert submit(API(), args, item) == "verified"
    assert len(set(operations)) == 1


def test_explicit_base64_uses_legacy_request(tmp_path):
    import hashlib

    path = tmp_path / "old.wav"
    path.write_bytes(b"audio")
    args = options(
        "local",
        "--id",
        "1",
        "--title",
        "Test",
        "--recorded-at",
        STAMP,
        "--file",
        path,
        "--base64",
        "--apply",
    )
    calls = []

    def reply(request):
        assert request.method == "POST"
        calls.append(request.url.path)
        if request.url.path == "/v1/import_call":
            assert json.loads(request.content)["artifacts"] == [
                {
                    "role": "audio",
                    "name": "recording.wav",
                    "mime": "audio/wav",
                    "base64_data": "YXVkaW8=",
                }
            ]
            return httpx.Response(200, json={"call_id": "call"})
        return httpx.Response(
            200,
            json={
                "artifacts": [
                    {
                        "role": "audio",
                        "name": "recording.wav",
                        "id": "media",
                        "sha256": hashlib.sha256(b"audio").hexdigest(),
                    }
                ]
            },
        )

    with httpx.Client(
        base_url="https://archive.example.org/v1/", transport=httpx.MockTransport(reply)
    ) as client:
        assert submit(client, args, next(local.load(args, None))) == "verified"
    assert calls == ["/v1/import_call", "/v1/get_call"]
    with pytest.raises(SystemExit):
        options("telegram", "--stream", "--base64")


@pytest.mark.parametrize("status", [404, 405, 413, 429, 503])
def test_stream_error_never_retries_as_base64(tmp_path, monkeypatch, capsys, status):
    path = tmp_path / "private.wav"
    path.write_bytes(b"audio")
    monkeypatch.setenv("CALL_ARCHIVE_TOKEN", "synthetic")
    monkeypatch.setenv("CALL_ARCHIVE_URL", "https://archive.example.org")
    calls = []

    def reject(self, request, **kwargs):
        calls.append((request.method, request.url.path))
        return httpx.Response(status, request=request, text="private error")

    monkeypatch.setattr(httpx.Client, "send", reject)
    assert (
        main(
            [
                "local",
                "--id",
                "1",
                "--scope",
                "demo",
                "--title",
                "Test",
                "--recorded-at",
                STAMP,
                "--file",
                str(path),
                "--apply",
            ]
        )
        == 1
    )
    assert calls == [("PUT", "/v1/uploads")]
    error = capsys.readouterr().err
    assert ("--base64" in error) == (status in (404, 405))
    assert str(status) in error and "private" not in error
