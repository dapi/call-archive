"""Zoom checkpoint wiring over in-memory HTTP transports only."""

import hashlib
import json
from datetime import UTC, date, datetime, timedelta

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


def test_zoom_regular_cli_pages_then_reports_blocked_range(tmp_path, monkeypatch, capsys):
    today = datetime.now(UTC).date()
    day = today - timedelta(days=1)
    state = tmp_path / "state.sqlite"
    requests = []
    imports = []
    cards = {}
    operations = {}
    fail_page = True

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
                                "status": "completed",
                                "download_url": "https://zoom.us/synthetic",
                            }
                        ],
                    }
                )
            return httpx.Response(200, json=page)
        if request.url.host == "zoom.us":
            return httpx.Response(200, content=b"synthetic media")
        assert request.url.host == "archive.example"
        data = json.loads(request.content)
        if request.url.path.endswith("/import_call"):
            native_id, operation_id = data["native_id"], data["operation_id"]
            imports.append(native_id)
            if operation_id not in operations:
                assert native_id not in cards, "replay changed the operation ID"
                operations[operation_id] = native_id
                artifact = data["artifacts"][0]
                cards[native_id] = [
                    {
                        "name": artifact["name"],
                        "role": "audio",
                        "id": "synthetic-file",
                        "sha256": hashlib.sha256(b"synthetic media").hexdigest(),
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
    assert main(regular + ["--available-since", str(day)]) == 1
    failure = capsys.readouterr()
    assert "private provider details" not in failure.out + failure.err
    failed = json.loads(failure.out)
    assert failed["checked_until"] is None
    assert failed["completed"] == 10 and failed["error"] == "enumeration:HTTPStatusError"
    assert main(status) == 1
    assert json.loads(capsys.readouterr().out) == failed

    fail_page = False
    assert main(regular + ["--available-since", str(day)]) == 0
    replayed = [f"synthetic-{i}" for i in range(11)]
    assert imports == replayed[:10] + replayed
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


def test_zoom_rejects_token_cycle_before_publishing_that_page():
    day = date(2026, 3, 1)
    pages = iter(
        [
            {"meetings": [{"uuid": "first"}], "next_page_token": "same"},
            {"meetings": [{"uuid": "unverified"}], "next_page_token": "same"},
        ]
    )
    records = zoom.iter_recordings(lambda _: next(pages), day, day, require_complete=True)
    assert next(records)["uuid"] == "first"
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
