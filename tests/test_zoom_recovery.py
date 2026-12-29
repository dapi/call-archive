"""Exercise the real CLI against a changing, synthetic Zoom inventory."""

import base64
import hashlib
import json
import sqlite3
from copy import deepcopy
from datetime import date
from uuid import uuid4

import httpx
import pytest

from loaders import zoom
from loaders.__main__ import main, parse
from loaders.collection import _file_hash, collect, read_status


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


class ArchiveMedia:
    """Model the two media transports with a new receipt for every PUT."""

    def __init__(self, stream):
        self.flags = [] if stream else ["--base64"]
        self.uploads = {}

    def upload(self, request):
        assert not self.flags and request.method == "PUT"
        size = len(request.content)
        sha = hashlib.sha256(request.content).hexdigest()
        assert request.headers["x-content-size"] == str(size)
        assert request.headers["x-content-sha256"] == sha
        receipt = str(uuid4())
        self.uploads[receipt] = sha
        return httpx.Response(200, json={"upload_id": receipt, "size": size, "sha256": sha})

    def sha(self, artifact):
        if self.flags:
            assert "upload_id" not in artifact
            return hashlib.sha256(base64.b64decode(artifact["base64_data"])).hexdigest()
        assert "base64_data" not in artifact
        return self.uploads[artifact["upload_id"]]


@pytest.fixture(params=[True, False], ids=["stream", "base64"])
def archive_media(request):
    return ArchiveMedia(request.param)


@pytest.mark.parametrize(
    "fault",
    ["page", "download", "later", "subset", "interrupt", "verify", "malformed", "missing_ids"],
)
def test_lost_inventory_blocks_checkpoint_until_each_file_is_verified(
    fault, tmp_path, monkeypatch, capsys, archive_media
):
    state = tmp_path / "zoom.sqlite"
    first = meeting("meeting-A", "file-one", "file-two")
    second = meeting("meeting-B", "file-one")
    saved = {}
    rows = []

    def handle(request):
        if request.url.host == "api.zoom.us":
            if request.url.params["from"] > "2026-03-05":
                return httpx.Response(200, json={"total_records": 0, "meetings": []})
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
        if request.url.path == "/v1/uploads":
            return archive_media.upload(request)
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
                    "sha256": archive_media.sha(f),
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
                *archive_media.flags,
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
def test_incomplete_inventory_needs_a_valid_full_window(case, tmp_path, monkeypatch, archive_media):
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
            if request.url.params["from"] > "2026-03-05":
                return httpx.Response(200, json={"total_records": 0, "meetings": []})
            if "next_page_token" in request.url.params:
                return httpx.Response(503)
            return httpx.Response(200, json=page)
        if request.url.host == "zoom.us":
            requests.append(request.url.path)
            return httpx.Response(200, content=request.url.path.encode())
        assert request.url.host == "archive.example"
        if request.url.path == "/v1/uploads":
            return archive_media.upload(request)
        if request.url.path.endswith("/import_call"):
            for f in json.loads(request.content)["artifacts"]:
                saved[f["name"]] = {
                    "name": f["name"],
                    "role": f["role"],
                    "id": f["name"],
                    "sha256": archive_media.sha(f),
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
                *archive_media.flags,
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
    if case == "later_page":
        # The failed scan promised two meetings, not just two files in one.
        assert run(23) == 1
        page = {"meetings": [full, meeting("recovered-peer")], "total_records": 2}
    assert run(23) == 0
    assert set(saved) == {"a.m4a", "b.m4a"}
    assert read_status(state, source="zoom", scope="demo").checked_until == "2026-03-23"


@pytest.fixture
def replay(tmp_path, monkeypatch):
    """Reopen the checkpoint for each attempt, with a synthetic provider and archive."""
    state = tmp_path / "replay.sqlite"
    monkeypatch.setenv("ZOOM_ACCESS_TOKEN", "synthetic")
    args = parse(["zoom", "--scope", "demo", "--media"])
    saved = set()
    requests = []

    def run(*pages, end=20, overlap=2, fail=False, scope="demo", repairs=None):
        args.repairs = zoom.blank_id_repairs(repairs) if repairs else None
        responses = iter(pages)

        def handle(request):
            if request.url.host == "api.zoom.us":
                requests.append((request.url.params["from"], request.url.params["to"]))
                page = next(responses)
                if isinstance(page, int):
                    return httpx.Response(page)
                return httpx.Response(200, json=page)
            assert request.url.host == "zoom.us"
            if request.url.path == "/speech":
                return httpx.Response(
                    200, content=b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello\n"
                )
            return httpx.Response(200, content=request.url.path.encode())

        def inventory(start, until, remember):
            args.since, args.until = start, until
            with httpx.Client(transport=httpx.MockTransport(handle)) as client:
                yield from zoom.load(args, client, require_complete=True, remember=remember)

        def submit(item):
            if fail:
                raise ConnectionError
            saved.update((item["native_id"], f["name"]) for f in item["artifacts"])

        return collect(
            state,
            source="zoom",
            scope=scope,
            since=date(2026, 3, 1),
            until=date(2026, 3, end),
            overlap_days=overlap,
            enumerate_inventory=inventory,
            submit_record=submit,
        )

    assert run(page(), end=3).checked_until == "2026-03-03"
    requests.clear()
    return run, saved, requests, state


def page(*rows, **extra):
    return {"total_records": len(rows), "meetings": list(rows), **extra}


def test_token_without_total_requires_another_meeting_after_restart(replay):
    run, saved, _, _ = replay
    rows = [meeting(f"m-{i}") for i in range(300)]
    first = {"meetings": rows, "next_page_token": "more"}
    assert run(first, 503).error == "enumeration:HTTPStatusError"
    retry = run(page(*rows))
    assert retry.error == "range_unavailable" and retry.checked_until == "2026-03-03"
    assert run(first, page(meeting("last", "a"), total_records=301)).error is None
    assert saved == {("last", "a.m4a")}


@pytest.mark.parametrize("size", [0, 300])
def test_token_outweighs_an_exhausted_total_across_restarts(replay, size):
    run, saved, requests, _ = replay
    rows = [meeting(f"m-{i}") for i in range(size)]
    first = page(*rows, next_page_token="more")
    assert run(first, 503).error == "range_unavailable"
    assert len(requests) == 1  # The contradiction is already on the first page.
    retry = run(page(*rows))
    assert retry.error == "range_unavailable" and retry.checked_until == "2026-03-03"
    last = meeting("last", "a")
    assert (
        run(dict(first, total_records=size + 1), page(last, total_records=size + 1)).error is None
    )
    assert saved == {("last", "a.m4a")}


def test_continuation_only_applies_to_the_requested_dates(replay):
    run, _, _, _ = replay
    empty = {"meetings": [], "next_page_token": "more"}
    assert run(dict(empty, **{"from": "2026-02-01"})).error == "range_unavailable"
    assert run(page()).error is None
    assert run(empty, 503, end=21).error == "enumeration:HTTPStatusError"
    assert run(page(), end=21).error == "range_unavailable"
    last = dict(meeting("last"), start_time="2026-03-21T00:00:01Z")
    assert run(page(last), end=21).error is None


def test_token_on_later_page_cannot_be_satisfied_by_empty_last_page(replay):
    run, _, _, _ = replay
    a, b, c = meeting("A"), meeting("B"), meeting("C")
    first = page(a, total_records=2, next_page_token="second")
    second = {"meetings": [b], "next_page_token": "third"}
    assert run(first, second, {"meetings": []}).error == "range_unavailable"
    assert run(page(a, b)).error == "range_unavailable"
    assert run(page(a, b, c)).error is None


@pytest.mark.parametrize("anonymous", [True, False])
def test_null_file_type_preserves_transcript_id_until_verified(replay, anonymous):
    run, saved, _, _ = replay
    speech = meeting("A", "speech")
    file = speech["recording_files"][0]
    file.update(recording_type="audio_transcript", file_type=None, status="processing")
    initial = dict(speech)
    if anonymous:
        del initial["uuid"]
    assert run(page(initial)).error == "range_unavailable"
    cc = dict(meeting("A"), recording_count=1, recording_files=[{"file_type": "CC"}])
    assert run(page(cc)).error == "range_unavailable"
    assert not saved
    file["status"] = "completed"
    assert run(page(speech), fail=True).error == "submission:ConnectionError"
    assert run(page(cc)).error == "range_unavailable"
    assert run(page(speech)).error is None
    assert saved == {("A", "transcript.md"), ("A", "subtitles-speech.vtt")}


def test_retain_meeting_total_after_interrupted_pagination(replay):
    run, saved, requests, state = replay
    a, b = meeting("A", "a"), meeting("B", "b")
    assert run(page(a, total_records=2, next_page_token="next"), 503).error
    assert run(page(a)).error == "range_unavailable"
    assert run(page(), scope="other").error is None
    # A later day cannot make up for a missing meeting in the original window.
    requests.clear()
    assert run(page(a), page(b), end=21).error == "range_unavailable"
    assert requests[0] == ("2026-03-02", "2026-03-20")
    assert read_status(state, source="zoom", scope="demo").checked_until == "2026-03-03"
    requests.clear()
    assert run(page(), page(a, b), page(), end=21, overlap=3).error is None
    assert requests == [
        ("2026-03-01", "2026-03-01"),
        ("2026-03-02", "2026-03-20"),
        ("2026-03-21", "2026-03-21"),
    ]
    assert saved == {("A", "a.m4a"), ("B", "b.m4a")}
    assert run(page(), end=22).error is None


@pytest.mark.parametrize("bad", [{}, {"id": "b"}, {"file_type": " "}, {"file_type": "M4A"}])
def test_placeholders_do_not_count_as_recovered_files(replay, bad):
    run, saved, _, _ = replay
    first = dict(meeting("A", "a"), recording_count=2)
    assert run(page(first)).error == "range_unavailable"
    first["recording_files"].append(bad)
    assert run(page(first)).error == "range_unavailable"
    assert not saved
    assert run(page(meeting("A", "a", "b"))).error is None
    assert saved == {("A", "a.m4a"), ("A", "b.m4a")}


def test_whitespace_id_does_not_leave_an_impossible_filename(replay):
    run, saved, _, _ = replay
    assert run(page(meeting("A", "   "))).error == "range_unavailable"
    assert run(page()).error == "range_unavailable"
    assert run(page(meeting("A", "a"))).error is None
    assert saved == {("A", "a.m4a")}


@pytest.mark.parametrize("case", ["mixed", "pages", "legacy"])
def test_repair_conflicting_formats_by_verified_id(replay, case):
    run, saved, _, state = replay
    fixed = meeting("A", "a", "b")
    fixed["recording_files"][0]["file_type"] = "MP4"
    if case == "legacy":
        # adada1d could persist both names before the next page failed.
        with sqlite3.connect(state) as db:
            db.executemany(
                "INSERT INTO pending_submissions VALUES ('zoom','demo',?)",
                [(_file_hash("A", name),) for name in ("a.mp4", "a.m4a")],
            )
    elif case == "mixed":
        conflict = meeting("A", "a", "a")
        conflict["recording_files"][1]["file_type"] = "CHAT"
        assert run(page(conflict)).error == "range_unavailable"
    else:
        other = meeting("A", "a")
        other["recording_files"][0]["file_type"] = "MP4"
        first = page(meeting("A", "a"), total_records=2, next_page_token="next")
        assert run(first, page(other, total_records=2)).error == "range_unavailable"
        # The first page promised another meeting. The duplicate UUID cannot fill it.
        assert run(page(fixed)).error == "range_unavailable"
    peers = [meeting("B")] if case == "pages" else []
    assert run(page(meeting("A", "b", "c"), *peers)).error == "range_unavailable"
    assert run(page(fixed, *peers), fail=True).error == "submission:ConnectionError"
    assert run(page()).error == "range_unavailable"
    assert run(page(fixed, *peers)).error is None
    assert ("A", "a.mp4") in saved


@pytest.mark.parametrize("case", ["bounds", "no_files", "no_uuid", "no_uuid_with_peer", "replaced"])
def test_rejected_page_keeps_evidence_until_a_valid_replay(replay, case):
    run, saved, _, _ = replay
    a, b = meeting("A", "a"), meeting("B", "b")
    if case in ("bounds", "no_files"):
        if case == "no_files":
            a = meeting("A")
        rejected = page(a, **{"from": "2026-03-01"})
        retry = page(b)
    else:
        missing = {k: v for k, v in a.items() if k != "uuid"}
        rejected = page(missing, b) if case == "no_uuid_with_peer" else page(missing)
        retry = page(b) if case in ("no_uuid_with_peer", "replaced") else page()
    assert run(rejected).error == "range_unavailable"
    assert run(retry).error == "range_unavailable"
    assert run(page(a, b)).error is None
    assert ("B", "b.m4a") in saved


def test_ignore_out_of_window_evidence_from_misrouted_page(replay):
    run, saved, _, _ = replay
    other = dict(meeting("outside", "a"), start_time="2026-02-28T12:00:00Z")
    assert run(page(other, **{"from": "2026-02-27"})).error == "range_unavailable"
    assert run(page()).error is None
    assert not saved


def test_incomplete_row_without_count_cannot_be_replaced_by_empty_list(replay):
    run, saved, _, _ = replay
    broken = meeting("A")
    del broken["recording_count"]
    broken["recording_files"] = [{}]
    assert run(page(broken)).error == "range_unavailable"
    assert run(page(meeting("A"))).error == "range_unavailable"
    assert run(page(meeting("A", "a"))).error is None
    assert saved == {("A", "a.m4a")}


def test_window_survives_a_failed_checkpoint_commit(replay):
    run, _, _, state = replay
    a, b = meeting("A", "a"), meeting("B", "b")
    assert run(page(a, total_records=2, next_page_token="more"), 503).error
    with sqlite3.connect(state) as db:
        db.execute("""CREATE TRIGGER fail_success BEFORE INSERT ON collection
            WHEN NEW.error IS NULL BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
    assert run(page(a, b)).error == "enumeration:IntegrityError"
    with sqlite3.connect(state) as db:
        db.execute("DROP TRIGGER fail_success")
        assert db.execute("SELECT expected FROM pending_windows").fetchall() == [(2,)]
    assert run(page(a)).error == "range_unavailable"
    assert run(page(a, b)).error is None
    with sqlite3.connect(state) as db:
        assert db.execute("SELECT count(*) FROM pending_windows").fetchone() == (0,)


def test_wrong_day_cannot_satisfy_a_previous_total(replay):
    run, saved, _, _ = replay
    a, b = meeting("A", "a"), meeting("B", "b")
    c = dict(meeting("C", "c"), start_time="2026-03-21T00:00:01Z")
    assert run(page(a, total_records=2, next_page_token="next"), 503).error
    assert run(page(a, c), page(c), end=21).error == "range_unavailable"
    assert not saved
    # The date of an offset timestamp is checked in UTC.
    b["start_time"] = "2026-03-21T01:00:00+03:00"
    assert run(page(a, b), page(c), end=21).error is None
    assert saved == {("A", "a.m4a"), ("B", "b.m4a"), ("C", "c.m4a")}


@pytest.mark.parametrize("known", [True, False])
def test_missing_uuid_preserves_file_count(replay, known):
    run, saved, _, _ = replay
    broken = meeting("A", "a") if known else meeting("A")
    broken["recording_count"] = 2
    del broken["uuid"]
    assert run(page(broken)).error == "range_unavailable"
    assert run(page(meeting("A", "a"))).error == "range_unavailable"
    assert run(page(meeting("A", "a", "b"))).error is None
    assert saved == {("A", "a.m4a"), ("A", "b.m4a")}


def test_anonymous_files_cannot_be_split_between_meetings(replay):
    run, _, _, _ = replay
    broken = meeting("A", "a", "b")
    del broken["uuid"]
    assert run(page(broken)).error == "range_unavailable"
    assert run(page(meeting("A", "a", "c"), meeting("B", "b", "d"))).error == "range_unavailable"
    assert run(page(meeting("A", "a", "b", "c"), meeting("B", "b", "d"))).error is None


def test_legacy_repair_rejects_valid_ids_and_ambiguous_aliases():
    entry = {"uuid": "A", "old_name": " padded .m4a", "id": "new"}
    for name in ("real.m4a", "subtitles-real.vtt", "subtitles- padded .txt", " .mp4\0"):
        with pytest.raises(ValueError):
            zoom.blank_id_repairs([dict(entry, old_name=name)])
    with pytest.raises(ValueError):
        zoom.blank_id_repairs([entry, dict(entry, id="another")])
    with pytest.raises(ValueError):
        zoom.blank_id_repairs([entry, dict(entry, old_name=" other .mp4")])


@pytest.mark.parametrize("legacy_id", ["   ", " padded "])
@pytest.mark.parametrize("marker", ["names", "shared", "both"])
@pytest.mark.parametrize("same_target", [False, True])
def test_legacy_formats_require_all_mapped_files(replay, legacy_id, marker, same_target):
    run, saved, _, state = replay
    names = [legacy_id + ".m4a", legacy_id + ".mp4"]
    keys = names.copy() if marker != "shared" else []
    if marker != "names":
        keys.append("\0" + legacy_id)
    with sqlite3.connect(state) as db:
        db.executemany(
            "INSERT INTO pending_submissions VALUES ('zoom','demo',?)",
            [(_file_hash("A", key),) for key in keys],
        )
    repairs = [
        {"uuid": "A", "old_name": names[0], "id": "first"},
        {"uuid": "A", "old_name": names[1], "id": "first" if same_target else "second"},
    ]
    full = meeting("A", "first")
    if not same_target:
        assert run(page(full), repairs=repairs).error == "range_unavailable"
        full = meeting("A", "first", "second")
        full["recording_files"][1]["file_type"] = "MP4"
    if marker != "shared":
        assert run(page(full), repairs=repairs[:1]).error == "range_unavailable"
    assert run(page(full), repairs=repairs, fail=True).error == "submission:ConnectionError"
    assert run(page(full)).error == "range_unavailable"
    assert run(page(full), repairs=repairs).error is None
    assert ("A", "first.m4a") in saved
    if not same_target:
        assert ("A", "second.mp4") in saved


@pytest.mark.parametrize(
    "old,legacy_key",
    [
        ("   .m4a", "   .m4a"),
        ("   .m4a", "\0   "),
        (" padded .m4a", " padded .m4a"),
        ("subtitles-padded .vtt", "\0padded "),
        ("subtitles-padded .mp4", "\0subtitles-padded "),
    ],
)
def test_legacy_blank_repair_needs_explicit_mapping_and_verified_import(
    tmp_path, monkeypatch, capsys, old, legacy_key, archive_media
):
    import io
    import sys

    state = tmp_path / "old.sqlite"
    args = [
        "zoom",
        *archive_media.flags,
        "--scope",
        "test",
        "--apply",
        "--media",
        "--checkpoint",
        str(state),
        "--since",
        "2026-03-01",
        "--available-since",
        "2026-03-01",
        "--until",
        "2026-03-20",
        "--overlap-days",
        "20",
    ]
    fail = False
    current = meeting("A", "   ")

    def handle(req):
        if req.url.host == "api.zoom.us":
            return httpx.Response(200, json=page(current))
        if req.url.host == "zoom.us":
            return httpx.Response(200, content=b"x")
        assert req.url.host == "archive.example"
        if req.url.path == "/v1/uploads":
            return archive_media.upload(req)
        if req.url.path.endswith("/import_call"):
            (artifact,) = json.loads(req.content)["artifacts"]
            assert archive_media.sha(artifact) == hashlib.sha256(b"x").hexdigest()
            return httpx.Response(200, json={"call_id": "A"})
        return httpx.Response(
            503 if fail else 200,
            json={
                "artifacts": [
                    {
                        "name": "corrected.m4a",
                        "role": "audio",
                        "id": "f",
                        "sha256": hashlib.sha256(b"x").hexdigest(),
                    }
                ]
            },
        )

    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handle), **kw)
    )
    monkeypatch.setenv("ZOOM_ACCESS_TOKEN", "synthetic")
    monkeypatch.setenv("CALL_ARCHIVE_TOKEN", "synthetic")
    monkeypatch.setenv("CALL_ARCHIVE_URL", "https://archive.example")
    assert main(args) == 1
    current = meeting("A", "corrected")
    with sqlite3.connect(state) as db:
        db.execute(
            "INSERT INTO pending_submissions VALUES ('zoom','test',?)",
            (_file_hash("A", legacy_key),),
        )

    def repair(uuid="A", ident="corrected", name=old):
        entries = [{"uuid": uuid, "old_name": name, "id": ident}]
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(entries)))
        return main(args + ["--repair-blank-ids"])

    assert main(args) == 1
    assert repair(name="real.m4a") == 1
    assert repair(name="  .m4a") == 1
    if legacy_key == old:
        assert repair(name="   .mp4") == 1
    assert repair(uuid="B") == 1
    assert repair(ident="another") == 1
    fail = True
    assert repair() == 1
    fail = False
    assert main(args) == 1
    assert repair() == 0
    assert main(args) == 0
    out = capsys.readouterr()
    assert "corrected" not in out.out + out.err


@pytest.mark.parametrize("peer", ["known", "previous", "anonymous", "identical"])
def test_each_missing_uuid_needs_a_distinct_replacement(replay, peer):
    run, _, _, _ = replay
    x, y = meeting("X", "a"), meeting("Y", "b")
    del y["uuid"]
    if peer in ("known", "previous"):
        x = meeting("X", "a", "b")
        y = dict(y, recording_count=2, recording_files=[])
    else:
        del x["uuid"]
        if peer == "identical":
            x = deepcopy(y)
    if peer == "previous":
        result = run(page(x, total_records=2, next_page_token="next"), page(y, total_records=2))
    else:
        result = run(page(x, y))
    assert result.error == "range_unavailable"
    complete = meeting("X", "a", "b")
    unrelated = dict(meeting("Z", "z"), start_time="2026-03-08T12:00:00Z")
    assert run(page(complete, unrelated)).error == "range_unavailable"
    # Preserve all observed IDs, including Z.
    restored = meeting("Y", "b", "c")
    assert run(page(complete, restored, unrelated)).error is None


def test_misplaced_meeting_must_reappear_inside_the_requested_span(replay):
    run, saved, _, _ = replay
    a, b = meeting("A", "a"), meeting("B", "b")
    c = dict(meeting("C", "c"), start_time="2026-03-21T01:00:00Z")
    assert run(page(a, total_records=2, next_page_token="more"), 503).error
    assert run(page(a, c), page(c), end=21).error == "range_unavailable"
    assert run(page(a, b), page(), end=21).error == "range_unavailable"
    assert ("C", "c.m4a") not in saved
    assert run(page(a, b), page(c), end=21).error is None
    assert ("C", "c.m4a") in saved


def test_legacy_anonymous_id_only_resolves_after_verification(replay):
    run, _, _, state = replay
    key = _file_hash("\0" + "2026-03-02/2026-03-20", "a")
    with sqlite3.connect(state) as db:
        db.execute("INSERT INTO pending_submissions VALUES ('zoom','demo',?)", (key,))
    assert run(page(meeting("A", "b"))).error == "range_unavailable"
    assert run(page(meeting("A", "a")), fail=True).error
    assert run(page(meeting("A", "b"))).error == "range_unavailable"
    assert run(page(meeting("A", "a"))).error is None


def test_reassign_anonymous_match_across_pages(replay):
    run, _, _, _ = replay
    small, large = meeting("A", "a"), meeting("B", "a", "b")
    first, second = deepcopy(small), deepcopy(large)
    del first["uuid"], second["uuid"]
    assert run(page(first, second)).error == "range_unavailable"
    # Matching the first row to B would leave no candidate for the second.
    assert (
        run(
            page(large, total_records=2, next_page_token="next"), page(small, total_records=2)
        ).error
        is None
    )


def test_previous_single_group_checkpoint_keeps_minimum(replay):
    run, _, _, state = replay
    evidence = json.dumps([None, [hashlib.sha256(b"a").hexdigest()]])
    with sqlite3.connect(state) as db:
        db.execute(
            "INSERT INTO pending_groups VALUES ('zoom','demo','2026-03-02','2026-03-20',?,2)",
            (evidence,),
        )
    assert run(page(meeting("A", "a"))).error == "range_unavailable"
    assert run(page(meeting("A", "a", "b"))).error is None


def test_legacy_groups_in_one_window_need_distinct_matches(replay):
    run, _, _, state = replay
    with sqlite3.connect(state) as db:
        db.execute("INSERT INTO pending_windows VALUES ('zoom','demo','2026-03-02','2026-03-20',2)")
        for ident in (b"a", b"b"):
            evidence = json.dumps([None, [hashlib.sha256(ident).hexdigest()]])
            db.execute(
                "INSERT INTO pending_groups VALUES ('zoom','demo','2026-03-02','2026-03-20',?,1)",
                (evidence,),
            )
    combined, unrelated = meeting("X", "a", "b"), meeting("Z", "c")
    assert run(page(combined, unrelated)).error == "range_unavailable"
    assert run(page(combined, unrelated, meeting("Y", "b"))).error is None


def test_duplicate_uuid_cannot_fill_a_second_window(replay):
    run, _, _, state = replay
    a, b = meeting("A", "a"), meeting("B", "b")
    c = dict(meeting("C", "c"), start_time="2026-03-21T12:00:00Z")
    d = dict(meeting("D", "d"), start_time=c["start_time"])
    assert run(page(a, total_records=2, next_page_token="n"), 503).error
    assert run(page(a, b), page(c, total_records=2, next_page_token="n"), 503, end=21).error
    duplicate = dict(a, start_time=c["start_time"])
    assert run(page(a, b), page(c, duplicate), end=21).error == "range_unavailable"
    assert read_status(state, source="zoom", scope="demo").checked_until == "2026-03-03"
    assert run(page(a, b), page(c, d), end=21).error is None


def test_misplaced_uuid_cannot_change_day_on_retry(replay):
    run, _, _, _ = replay
    a, b = meeting("A", "a"), meeting("B", "b")
    c = dict(meeting("C", "c"), start_time="2026-03-21T12:00:00Z")
    assert run(page(a, total_records=2, next_page_token="n"), 503).error
    assert run(page(a, c), end=21).error == "range_unavailable"
    assert (
        run(page(a, dict(c, start_time=a["start_time"])), page(), end=21).error
        == "range_unavailable"
    )
    assert run(page(a, b), page(c), end=21).error is None


def test_legacy_single_meeting_history_survives_higher_total_and_failed_import(replay):
    run, _, _, state = replay
    with sqlite3.connect(state) as db:
        db.execute("INSERT INTO pending_windows VALUES ('zoom','demo','2026-03-02','2026-03-20',1)")
        for files in ((b"a",), (b"a", b"b")):
            evidence = json.dumps([None, sorted(hashlib.sha256(x).hexdigest() for x in files)])
            db.execute(
                "INSERT INTO pending_groups VALUES ('zoom','demo','2026-03-02','2026-03-20',?,?)",
                (evidence, len(files)),
            )
    recovered = page(meeting("X", "a", "b"), meeting("Y", "c"))
    assert run(recovered, fail=True).error == "submission:ConnectionError"
    assert run(recovered).error is None
