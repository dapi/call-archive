"""Zoom checkpoint wiring over in-memory HTTP transports only."""

import base64
import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx
import pytest

from loaders import zoom
from loaders.__main__ import main, parse


@pytest.mark.parametrize("extra", [["--limit", "10"], ["--offset", "0"], ["--overlap-days", "0"]])
def test_regular_cli_refuses_partial_scan(extra):
    with pytest.raises(SystemExit) as exc:
        parse(
            [
                "zoom",
                "--apply",
                "--scope",
                "demo",
                "--checkpoint",
                "state.sqlite",
                "--since",
                "2026-03-01",
                "--available-since",
                "2026-03-01",
                *extra,
            ]
        )
    assert exc.value.code == 2


@pytest.mark.parametrize("base64_mode", [False, True], ids=["stream", "base64"])
def test_zoom_regular_cli_pages_then_reports_blocked_range(
    tmp_path, monkeypatch, capsys, base64_mode
):
    today = datetime.now(UTC).date()
    day = today - timedelta(days=1)
    state = tmp_path / "state.sqlite"
    requests = []
    imports = []
    cards = {}
    operations = {}
    fail_page = True
    fail_download = True
    body = b"synthetic media"
    sha = hashlib.sha256(body).hexdigest()
    uploads = []
    fail_upload = True
    spool = tmp_path / "spool"
    spool.mkdir()
    monkeypatch.setattr(zoom, "TemporaryDirectory", lambda: TemporaryDirectory(dir=spool))

    def handler(request):
        requests.append(request.url)
        if request.url.host == "api.zoom.us":
            assert request.url.params["from"] == request.url.params["to"] == str(day)
            page = {"total_records": 11, "meetings": []}
            second = "next_page_token" in request.url.params
            if second and fail_page:
                return httpx.Response(503, text="private provider details")
            if not second:
                page["next_page_token"] = "page-two"
            for index in range(10, 11) if second else range(10):
                page["meetings"].append(
                    {
                        "uuid": f"synthetic-{index}",
                        "start_time": f"{day}T12:00:00Z",
                        "recording_files": [
                            {
                                "id": "1",
                                "file_type": "M4A",
                                "file_size": len(body),
                                "status": "completed",
                                "download_url": f"https://zoom.us/synthetic/{index}",
                            }
                        ],
                    }
                )
            return httpx.Response(200, json=page)
        if request.url.host == "zoom.us":
            if fail_download and request.url.path == "/synthetic/10":
                return httpx.Response(503, text="private download details")
            return httpx.Response(200, content=body)
        assert request.url.host == "archive.example"
        if request.url.path == "/v1/uploads":
            assert not base64_mode and request.method == "PUT"
            assert request.content == body
            assert request.headers["content-type"] == "application/octet-stream"
            assert request.headers["x-content-size"] == str(len(body))
            assert request.headers["x-content-sha256"] == sha
            if fail_upload:
                return httpx.Response(503, text="private upload details")
            # A replay gets a fresh receipt but must keep its operation ID.
            uploads.append(str(uuid4()))
            return httpx.Response(
                200, json={"upload_id": uploads[-1], "size": len(body), "sha256": sha}
            )
        data = json.loads(request.content)
        if request.url.path.endswith("/import_call"):
            native_id, operation_id = data["native_id"], data["operation_id"]
            artifact = data["artifacts"][0]
            if base64_mode:
                assert base64.b64decode(artifact["base64_data"]) == body
                assert "upload_id" not in artifact
            else:
                assert artifact["upload_id"] == uploads[-1] and "base64_data" not in artifact
                assert artifact["size"] == len(body) and artifact["sha256"] == sha
            imports.append(native_id)
            if operation_id not in operations:
                assert native_id not in cards, "replay changed the operation ID"
                operations[operation_id] = native_id
                cards[native_id] = [
                    {
                        "name": artifact["name"],
                        "role": "audio",
                        "id": "synthetic-file",
                        "sha256": sha,
                    }
                ]
            assert operations[operation_id] == native_id
            return httpx.Response(200, json={"call_id": native_id})
        assert request.url.path.endswith("/get_call")
        assert data["key"] == imports[-1]
        return httpx.Response(200, json={"artifacts": cards[data["key"]]})

    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handler), **kw)
    )
    monkeypatch.setenv("ZOOM_ACCESS_TOKEN", "synthetic")
    monkeypatch.setenv("CALL_ARCHIVE_TOKEN", "synthetic")
    monkeypatch.setenv("CALL_ARCHIVE_URL", "https://archive.example")
    regular = [
        "zoom",
        "--checkpoint",
        str(state),
        "--scope",
        "demo",
        "--apply",
        "--media",
        "--since",
        str(day),
    ]
    status = ["collection-status", str(state), "zoom", "--scope", "demo"]
    if base64_mode:
        regular.append("--base64")
    assert main(regular + ["--available-since", str(day)]) == 1
    failure = capsys.readouterr()
    assert "private provider details" not in failure.out + failure.err
    failed = json.loads(failure.out)
    assert failed["checked_until"] is None
    assert failed["completed"] == 0 and failed["error"] == "enumeration:HTTPStatusError"
    assert not imports and not uploads and not any(spool.iterdir())
    assert all(url.host == "api.zoom.us" for url in requests)
    assert main(status) == 1
    assert json.loads(capsys.readouterr().out) == failed

    fail_page = False
    if not base64_mode:
        assert main(regular + ["--available-since", str(day)]) == 1
        failure = capsys.readouterr()
        assert "private upload details" not in failure.out + failure.err
        failed = json.loads(failure.out)
        assert failed["checked_until"] is None and failed["completed"] == 0
        assert failed["error"] == "submission:HTTPStatusError"
        assert not imports and not any(spool.iterdir())
        fail_upload = False
    assert main(regular + ["--available-since", str(day)]) == 1
    failure = capsys.readouterr()
    assert "private download details" not in failure.out + failure.err
    assert not any(spool.iterdir())
    failed = json.loads(failure.out)
    assert failed["completed"] == 10 and failed["error"] == "enumeration:HTTPStatusError"
    assert failed["checked_until"] is None

    fail_download = False
    assert main(regular + ["--available-since", str(day)]) == 0
    replayed = [f"synthetic-{i}" for i in range(11)]
    assert imports == replayed[:10] + replayed
    assert len(uploads) == (0 if base64_mode else len(imports))
    assert not any(spool.iterdir())
    assert set(cards) == set(replayed) and len(operations) == 11
    successful = json.loads(capsys.readouterr().out)
    assert successful["checked_until"] == str(day) and successful["error"] is None

    requests.clear()
    assert main(regular + ["--available-since", str(today)]) == 1
    blocked = json.loads(capsys.readouterr().out)
    assert blocked["checked_until"] == str(day) and blocked["error"] == "range_unavailable"
    monkeypatch.delenv("CALL_ARCHIVE_TOKEN")
    monkeypatch.delenv("ZOOM_ACCESS_TOKEN")
    assert main(status) == 1
    assert json.loads(capsys.readouterr().out) == blocked
    assert requests == []


@pytest.mark.parametrize("mode", [[], ["--base64"]], ids=["stream", "base64"])
@pytest.mark.parametrize(
    "status, error", [("processing", zoom.RangeUnavailable), ("completed", ValueError)]
)
def test_zoom_checkpoint_rejects_pending_or_truncated_media(monkeypatch, mode, status, error):
    monkeypatch.setenv("ZOOM_ACCESS_TOKEN", "synthetic")
    args = parse(
        [
            "zoom",
            "--scope",
            "demo",
            "--since",
            "2026-03-01",
            "--until",
            "2026-03-01",
            "--media",
            *mode,
        ]
    )
    recording = {
        "id": "1",
        "file_type": "M4A",
        "status": status,
        "file_size": 100,
        "download_url": "https://zoom.us/synthetic",
    }
    meeting = {"uuid": "test", "recording_files": [recording], "start_time": "2026-03-01T12:00:00Z"}

    def handler(request):
        if request.url.host == "api.zoom.us":
            return httpx.Response(200, json={"meetings": [meeting], "total_records": 1})
        assert status == "completed"
        return httpx.Response(200, content=b"truncated")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client, pytest.raises(error):
        next(zoom.load(args, client, require_complete=True))


@pytest.mark.parametrize(
    "page",
    [
        {"meetings": [], "total_records": 1},
        {"meetings": [{"uuid": "one"}], "total_records": 0, "next_page_token": "two"},
        {"meetings": [], "from": "2026-03-02"},
        {"meetings": [{"uuid": "same"}, {"uuid": "same"}]},
    ],
)
def test_zoom_rejects_signals_of_incomplete_enumeration(page):
    day = date(2026, 3, 1)
    with pytest.raises(zoom.RangeUnavailable):
        list(zoom.iter_recordings(lambda _: page, day, day, require_complete=True))


def test_zoom_requires_a_count_to_confirm_the_last_page_only_in_regular_mode():
    day = date(2026, 3, 1)

    def page(_):
        return {"meetings": [{"uuid": "one"}]}

    assert list(zoom.iter_recordings(page, day, day)) == [{"uuid": "one"}]
    records = zoom.iter_recordings(page, day, day, require_complete=True)
    with pytest.raises(zoom.RangeUnavailable):
        next(records)


def test_zoom_rejects_token_cycle_before_publishing_the_window():
    day = date(2026, 3, 1)
    pages = iter(
        [
            {"meetings": [{"uuid": "first"}], "next_page_token": "same"},
            {"meetings": [{"uuid": "unverified"}], "next_page_token": "same"},
        ]
    )
    records = zoom.iter_recordings(lambda _: next(pages), day, day, require_complete=True)
    with pytest.raises(zoom.RangeUnavailable):
        next(records)


def test_zoom_splits_long_range_without_gaps():
    calls = []

    def page(params):
        calls.append((params["from"], params["to"]))
        return {"meetings": [], "total_records": 0}

    assert (
        list(zoom.iter_recordings(page, date(2026, 3, 1), date(2026, 5, 1), require_complete=True))
        == []
    )
    assert calls == [
        ("2026-03-01", "2026-03-28"),
        ("2026-03-29", "2026-04-25"),
        ("2026-04-26", "2026-05-01"),
    ]


def audio_meeting(identity):
    return {
        "uuid": identity,
        "start_time": "2026-03-01T12:00:00Z",
        "recording_count": 1,
        "recording_files": [
            {
                "id": "one",
                "file_type": "M4A",
                "status": "completed",
                "download_url": "https://zoom.us/audio",
            }
        ],
    }


def load_zoom(monkeypatch, handler, *, regular=True):
    monkeypatch.setenv("ZOOM_ACCESS_TOKEN", "synthetic")
    args = parse(
        ["zoom", "--scope", "demo", "--media", "--since", "2026-03-01", "--until", "2026-03-01"]
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return list(zoom.load(args, client, require_complete=regular))


@pytest.mark.parametrize("reported", [1, -1, "0", False, None])
def test_zoom_rejects_inconsistent_file_count(monkeypatch, reported):
    meeting = dict(audio_meeting("one"), recording_count=reported, recording_files=[])

    def handler(request):
        return httpx.Response(200, json={"total_records": 1, "meetings": [meeting]})

    with pytest.raises(zoom.RangeUnavailable):
        load_zoom(monkeypatch, handler)
    assert load_zoom(monkeypatch, handler, regular=False) == []


@pytest.mark.parametrize("regular", [True, False])
def test_zoom_counts_but_does_not_sort_unselected_files_without_ids(monkeypatch, regular):
    meeting = audio_meeting("one")
    meeting["recording_count"] = 3
    meeting["recording_files"].extend([{"file_type": "CC"}, {"file_type": "TB"}])

    def handler(request):
        if request.url.host == "api.zoom.us":
            return httpx.Response(200, json={"total_records": 1, "meetings": [meeting]})
        assert request.url.path == "/audio"
        return httpx.Response(200, content=b"synthetic audio")

    (item,) = load_zoom(monkeypatch, handler, regular=regular)
    assert [f["name"] for f in item["artifacts"]] == ["one.m4a"]


def test_zoom_finishes_pagination_before_slow_media_downloads(monkeypatch):
    elapsed = 0
    requests = []

    def handler(request):
        nonlocal elapsed
        if request.url.host == "api.zoom.us":
            token = request.url.params.get("next_page_token")
            requests.append(token)
            if token and elapsed >= 900:
                return httpx.Response(400, json={"error": "expired"})
            page = {"total_records": 2, "meetings": [audio_meeting(token or "first")]}
            if not token:
                page["next_page_token"] = "second"
            return httpx.Response(200, json=page)
        requests.append("download")
        elapsed += 901
        return httpx.Response(200, content=b"synthetic audio")

    assert [r["native_id"] for r in load_zoom(monkeypatch, handler)] == ["first", "second"]
    assert requests == [None, "second", "download", "download"]


@pytest.mark.parametrize("regular", [False, True])
def test_zoom_only_buffers_the_current_window_in_regular_mode(regular):
    requests = []

    def page(params):
        requests.append(params["from"])
        token = params.get("next_page_token")
        return {
            "total_records": 2,
            "meetings": [{"uuid": token or "first"}],
            "next_page_token": "" if token else "second",
        }

    records = zoom.iter_recordings(
        page, date(2026, 3, 1), date(2026, 3, 29), require_complete=regular
    )
    assert next(records)["uuid"] == "first"
    assert requests == ["2026-03-01"] * (2 if regular else 1)
    assert next(records)["uuid"] == "second"
    assert requests == ["2026-03-01", "2026-03-01"]
    assert next(records)["uuid"] == "first"
    assert requests[-1] == "2026-03-29"
