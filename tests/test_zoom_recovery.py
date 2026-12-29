"""Exercise the real CLI against a changing, synthetic Zoom inventory."""

import base64
import hashlib
import json
from copy import deepcopy

import httpx
import pytest

from loaders.__main__ import main
from loaders.collection import read_status


def meeting(uuid, *ids):
    return {
        "uuid": uuid,
        "start_time": "2026-03-05T12:00:00Z",
        "recording_count": len(ids),
        "recording_files": [
            {
                "id": ident,
                "file_type": "M4A",
                "status": "completed",
                "download_url": f"https://zoom.us/{ident}",
            }
            for ident in ids
        ],
    }


@pytest.mark.parametrize(
    "fault",
    ["page", "download", "later", "subset", "interrupt", "verify", "malformed", "missing_ids"],
)
def test_lost_inventory_blocks_checkpoint_until_each_file_is_verified(
    fault, tmp_path, monkeypatch, capsys
):
    state = tmp_path / "zoom.sqlite"
    first = meeting("meeting-A", "file-one", "file-two")
    second = meeting("meeting-B", "file-one")
    saved = {}
    rows = []

    def handle(request):
        if request.url.host == "api.zoom.us":
            if day == 21 and fault == "page":
                if "next_page_token" in request.url.params:
                    return httpx.Response(503)
                return httpx.Response(
                    200, json={"total_records": 2, "meetings": [first], "next_page_token": "next"}
                )
            return httpx.Response(200, json={"total_records": len(rows), "meetings": rows})
        if request.url.host == "zoom.us":
            if day == 21 and fault == "download":
                return httpx.Response(503)
            return httpx.Response(200, content=request.url.path.encode())
        assert request.url.host == "archive.example"
        data = json.loads(request.content)
        if request.url.path.endswith("/import_call"):
            if day == 21:
                if fault == "interrupt":
                    raise KeyboardInterrupt
                if fault != "verify":
                    return httpx.Response(503)
            key = data["native_id"]
            for f in data["artifacts"]:
                saved.setdefault(key, {})[f["name"]] = {
                    "name": f["name"],
                    "role": f["role"],
                    "id": f["name"],
                    "sha256": hashlib.sha256(base64.b64decode(f["base64_data"])).hexdigest(),
                }
            return httpx.Response(200, json={"call_id": key})
        assert request.url.path.endswith("/get_call")
        files = list(saved[data["key"]].values())
        if day == 21 and fault == "verify":
            files.pop()
        return httpx.Response(200, json={"artifacts": files})

    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handle), **kw)
    )
    monkeypatch.setenv("ZOOM_ACCESS_TOKEN", "synthetic")
    monkeypatch.setenv("CALL_ARCHIVE_TOKEN", "synthetic")
    monkeypatch.setenv("CALL_ARCHIVE_URL", "https://archive.example")

    def run():
        return main(
            [
                "zoom",
                "--checkpoint",
                str(state),
                "--scope",
                "test",
                "--media",
                "--apply",
                "--since",
                "2026-03-01",
                "--available-since",
                "2026-03-01",
                "--until",
                f"2026-03-{day:02d}",
            ]
        )

    day = 3
    assert run() == 0
    day = 21
    rows = [first, second] if fault == "later" else [first]
    if fault == "malformed":
        rows.append(meeting("meeting-B", ""))
    if fault == "missing_ids":
        rows = [dict(meeting("meeting-A"), recording_count=1)]
    if fault == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            run()
    else:
        assert run() == 1
    assert read_status(state, source="zoom", scope="test").checked_until == "2026-03-03"
    day = 22
    rows = []
    if fault == "later":
        rows = [first]
    elif fault in ("subset", "verify"):
        # The same file ID on a different meeting cannot settle A's missing file.
        rows = [meeting("meeting-A", "file-one"), meeting("meeting-B", "file-two")]
        if fault == "verify":
            saved.clear()
    assert run() == 1
    blocked = read_status(state, source="zoom", scope="test")
    assert blocked.error == "range_unavailable"
    assert blocked.checked_until == "2026-03-03"
    day = 23
    rows = [deepcopy(first), second]
    rows[0]["recording_files"].reverse()
    assert run() == 0
    assert read_status(state, source="zoom", scope="test").checked_until == "2026-03-23"
    assert set(saved["meeting-A"]) == {"file-one.m4a", "file-two.m4a"}
    output = capsys.readouterr()
    for private in ("meeting-A", "file-one", "https://zoom.us/"):
        assert private not in output.out + output.err
        assert private.encode() not in state.read_bytes()


@pytest.mark.parametrize(
    "case",
    ["no_count", "lower_count", "empty", "rejected", "later_page", "duplicate", "mixed_types"],
)
def test_incomplete_inventory_needs_a_valid_full_window(case, tmp_path, monkeypatch):
    state = tmp_path / "inventory.sqlite"
    full = meeting("same-meeting", "a", "b")
    partial = meeting("same-meeting", "a")
    initial = dict(partial, recording_count=2)
    retry = deepcopy(partial)
    if case == "no_count":
        del retry["recording_count"]
    if case == "empty":
        initial = dict(meeting("same-meeting"), recording_count=1)
        retry = meeting("same-meeting")
        del retry["recording_count"]
    if case in ("rejected", "later_page"):
        # A valid-looking file list on a rejected page/window cannot clear an
        # earlier marker. Use unselected files so no file hashes mask this bug.
        initial = dict(meeting("same-meeting"), recording_count=1)
        retry = dict(
            meeting("same-meeting"), recording_count=1, recording_files=[{"file_type": "CC"}]
        )
    if case in ("duplicate", "mixed_types"):
        initial = meeting("same-meeting", "a", "a")
        if case == "mixed_types":
            initial["recording_files"][1]["file_type"] = "MP4"
    requests = []
    saved = {}

    def handle(request):
        if request.url.host == "api.zoom.us":
            if "next_page_token" in request.url.params:
                return httpx.Response(503)
            return httpx.Response(200, json=page)
        if request.url.host == "zoom.us":
            requests.append(request.url.path)
            return httpx.Response(200, content=request.url.path.encode())
        assert request.url.host == "archive.example"
        if request.url.path.endswith("/import_call"):
            for f in json.loads(request.content)["artifacts"]:
                saved[f["name"]] = {
                    "name": f["name"],
                    "role": f["role"],
                    "id": f["name"],
                    "sha256": hashlib.sha256(base64.b64decode(f["base64_data"])).hexdigest(),
                }
            return httpx.Response(200, json={"call_id": "same-meeting"})
        assert request.url.path.endswith("/get_call")
        return httpx.Response(200, json={"artifacts": list(saved.values())})

    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handle), **kw)
    )
    monkeypatch.setenv("ZOOM_ACCESS_TOKEN", "synthetic")
    monkeypatch.setenv("CALL_ARCHIVE_TOKEN", "synthetic")
    monkeypatch.setenv("CALL_ARCHIVE_URL", "https://archive.example")

    def run(day):
        return main(
            [
                "zoom",
                "--scope",
                "demo",
                "--apply",
                "--media",
                "--checkpoint",
                str(state),
                "--since",
                "2026-03-01",
                "--available-since",
                "2026-03-01",
                "--until",
                f"2026-03-{day:02d}",
            ]
        )

    page = {"meetings": [], "total_records": 0}
    assert run(3) == 0
    page = {"meetings": [initial], "total_records": 1}
    assert run(20) == 1
    assert not requests
    page = {"meetings": [retry], "total_records": 1}
    if case == "rejected":
        page["total_records"] = 0
    if case == "later_page":
        page.update(next_page_token="more", total_records=2)
    assert run(21) == 1
    page = {"meetings": [], "total_records": 0}
    assert run(22) == 1
    status = read_status(state, source="zoom", scope="demo")
    assert status.error == "range_unavailable" and status.checked_until == "2026-03-03"
    page = {"meetings": [full], "total_records": 1}
    assert run(23) == 0
    assert set(saved) == {"a.m4a", "b.m4a"}
    assert read_status(state, source="zoom", scope="demo").checked_until == "2026-03-23"
