"""Regular Voice Memos collection uses only a synthetic catalog and archive."""

import base64
import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import httpx
import pytest

from loaders.__main__ import main, parse


def stamp(day):
    return (day - date(2001, 1, 1)).days * 86400


@pytest.fixture
def catalog(tmp_path):
    with closing(sqlite3.connect(tmp_path / "CloudRecordings.db")) as db:
        db.execute("CREATE TABLE ZCLOUDRECORDING(ZUNIQUEID, ZPATH, ZDATE)")

        def replace(*rows):
            with db:
                db.execute("DELETE FROM ZCLOUDRECORDING")
                db.executemany("INSERT INTO ZCLOUDRECORDING VALUES(?,?,?)", rows)

        yield replace


@pytest.fixture
def regular(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CALL_ARCHIVE_TOKEN", "synthetic")
    monkeypatch.setenv("CALL_ARCHIVE_URL", "https://archive.example")
    monkeypatch.setattr(httpx.Client, "send", lambda *_a, **_kw: pytest.fail("Unexpected HTTP"))
    monkeypatch.setattr("loaders.__main__.submit", lambda *_: None)

    def run(*extra, expected=1):
        code = main(
            [
                "voice-memos",
                str(tmp_path),
                "--scope",
                "demo",
                "--apply",
                "--checkpoint",
                str(tmp_path / "state.sqlite"),
                "--since",
                "2026-03-01",
                "--available-since",
                "2026-03-01",
                "--until",
                "2026-03-31",
                *extra,
            ]
        )
        output = capsys.readouterr()
        assert code == expected, output
        assert not output.err and str(tmp_path) not in output.out
        return json.loads(output.out)

    return run


def test_missing_memo_cannot_disappear_on_retry(tmp_path, catalog, regular):
    day = stamp(date(2026, 3, 1))
    row = ("private-id", "private.m4a", day)
    catalog(row)
    assert regular()["error"] == "range_unavailable"
    catalog(("replacement", "other.m4a", day))
    (tmp_path / "other.m4a").write_bytes(b"other")
    assert regular()["checked_until"] is None
    assert regular("--scope", "other", expected=0)["completed"] == 1
    (tmp_path / "private.m4a").write_bytes(b"audio")
    catalog(("private-id", "private.m4a", day + 86400))
    assert regular()["error"] == "range_unavailable"
    catalog(row, ("replacement", "other.m4a", day))
    assert regular(expected=0)["completed"] == 2
    raw = (tmp_path / "state.sqlite").read_bytes()
    assert b"private-id" not in raw and b"private.m4a" not in raw


@pytest.mark.parametrize("option", ["--stream", "--base64"])
def test_voice_cli_replays_snapshot_across_outage(tmp_path, catalog, monkeypatch, capsys, option):
    end = datetime.now(UTC).date() - timedelta(days=1)
    start = end - timedelta(days=40)
    state = tmp_path / "state.sqlite"
    cli = [
        "voice-memos",
        str(tmp_path),
        "--scope",
        "demo",
        "--apply",
        option,
        "--checkpoint",
        str(state),
        "--since",
        str(start),
        "--available-since",
        str(start),
        "--overlap-days",
        "2",
    ]
    status = ["collection-status", str(state), "voice-memos", "--scope", "demo"]
    cards, operations, deliveries = {}, {}, []
    fail = True

    def handler(request):
        assert request.url.host == "archive.example"
        if request.method == "PUT":
            assert option == "--stream"
            assert request.url.path == "/v1/uploads"
            return httpx.Response(
                200,
                json={
                    "upload_id": str(uuid4()),
                    "size": len(request.content),
                    "sha256": hashlib.sha256(request.content).hexdigest(),
                },
            )
        data = json.loads(request.content)
        if request.url.path == "/v1/import_call":
            key = data["native_id"]
            deliveries.append(key)
            assert (data["authority"], data["scope"]) == ("voice-memos", "demo")
            assert operations.setdefault(key, data["operation_id"]) == data["operation_id"]
            (file,) = data["artifacts"]
            sha = (
                file.get("sha256")
                or hashlib.sha256(base64.b64decode(file["base64_data"])).hexdigest()
            )
            assert sha == hashlib.sha256(key.encode()).hexdigest()
            cards[key] = {
                "artifacts": [{"name": "memo.m4a", "role": "audio", "sha256": sha, "id": key}]
            }
            return httpx.Response(200, json={"call_id": key})
        assert request.url.path == "/v1/get_call"
        if fail and data["key"] == "middle":
            return httpx.Response(503, text="private response")
        return httpx.Response(200, json=cards[data["key"]])

    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(handler), **kw)
    )
    monkeypatch.setenv("CALL_ARCHIVE_TOKEN", "synthetic")
    monkeypatch.setenv("CALL_ARCHIVE_URL", "https://archive.example")

    def run(args, code):
        assert main(args) == code
        output = capsys.readouterr()
        assert not output.err and "private" not in output.out
        return json.loads(output.out)

    def row(key, offset):
        name = f"{key}.m4a"
        (tmp_path / name).write_bytes(key.encode())
        return key, name, stamp(start) + offset

    first = row("first", 0)
    catalog(first, ("older", "missing.m4a", stamp(start) - 1))
    initial = start + timedelta(days=3)
    assert run([*cli, "--until", str(initial)], 0)["checked_until"] == str(initial)
    rows = [row(f"gap{i}", (i + 5) * 86400) for i in range(12)]
    middle = row("middle", 20 * 86400)
    last = row("last", 41 * 86400 - 1)
    catalog(first, *rows, middle, last, ("future", "missing.m4a", stamp(end) + 86400))
    failed = run(cli, 1)
    assert failed["checked_until"] == str(initial) and failed["lag_days"] == 37
    assert failed["error"] == "submission:HTTPStatusError"
    assert run(status, 1) == failed
    fail = False
    # Remove a known but not yet submitted row, then restore it.
    unseen = next(row for row in [*rows, last] if row[0] not in cards)
    catalog(middle, *(row for row in [*rows, last] if row != unseen))
    assert run(cli, 1)["error"] == "range_unavailable"
    catalog(first, *rows, middle, last)
    success = run(cli, 0)
    assert success["checked_since"] == str(initial - timedelta(days=1))
    assert success["completed"] == 14 and success["lag_days"] == 0
    assert deliveries.count("middle") >= 2
    catalog(last, row("late", 39 * 86400))
    assert run(cli, 0)["completed"] == 2
    assert (
        set(operations) == set(cards) == {"first", "middle", "last", "late", *(r[0] for r in rows)}
    )
    assert run([*cli, "--available-since", str(end)], 1)["error"] == "range_unavailable"
    monkeypatch.delenv("CALL_ARCHIVE_TOKEN")
    assert run(status, 1)["checked_until"] == str(end)


@pytest.mark.parametrize(
    "extra",
    [
        ["--limit", "1"],
        ["--offset", "0"],
        ["--repair-blank-ids"],
        ["--overlap-days", "0"],
    ],
)
def test_voice_disallows_partial_scans_and_zoom_repairs(extra):
    with pytest.raises(SystemExit):
        parse(
            [
                "voice-memos",
                ".",
                "--scope",
                "demo",
                "--apply",
                "--checkpoint",
                "state.sqlite",
                "--since",
                "2026-03-01",
                "--available-since",
                "2026-03-01",
                *extra,
            ]
        )


@pytest.mark.parametrize(
    "broken",
    [
        ("memo", None, 0),
        ("memo", "memo.m4a", None),
        ("memo", "memo.m4a", "not-a-date"),
        ("memo", "memo.unknown", 0),
        (None, "memo.m4a", 0),
        ("  ", "memo.m4a", 0),
    ],
)
def test_incomplete_catalog_requires_recovery(tmp_path, catalog, regular, broken):
    day = stamp(date(2026, 3, 15))
    key, name, when = broken
    catalog((key, name, day if when == 0 else when))
    (tmp_path / "memo.m4a").write_bytes(b"audio")
    assert regular()["error"] == "range_unavailable"
    catalog()
    assert regular()["error"] == "range_unavailable"
    catalog(("memo", "memo.m4a", day))
    assert regular(expected=0)["completed"] == 1


def test_anonymous_memo_requires_its_own_time_and_filename(tmp_path, catalog, regular):
    day = stamp(date(2026, 3, 1))
    peer = ("peer", "peer.m4a", day)
    for name in ("peer", "memo"):
        (tmp_path / f"{name}.m4a").write_bytes(b"audio")
    catalog(peer, (None, "memo.m4a", day))
    assert regular()["error"] == "range_unavailable"
    assert b"memo.m4a" not in (tmp_path / "state.sqlite").read_bytes()
    (tmp_path / "later.m4a").write_bytes(b"audio")
    (tmp_path / "other.m4a").write_bytes(b"audio")
    other = ("other", "other.m4a", day)
    later = ("later", "memo.m4a", day + 1)
    catalog(peer, later, other)
    assert regular()["error"] == "range_unavailable"
    catalog(peer, ("later", "later.m4a", day + 1), other, ("memo", "memo.m4a", day))
    assert regular(expected=0)["completed"] == 4


def test_conflicting_catalog_does_not_start_submission(tmp_path, catalog, regular):
    day = stamp(date(2026, 3, 15))
    for name in ("a", "b"):
        (tmp_path / f"{name}.wav").write_bytes(b"audio")
    a = ("a", "a.wav", day)
    catalog(a, ("a", "b.wav", day))
    assert regular()["completed"] == 0
    catalog(a, ("b", "a.wav", day))
    assert regular()["completed"] == 0
    catalog(a, ("b", "b.wav", day))
    assert regular(expected=0)["completed"] == 2


def test_regular_rejects_symlinks_and_empty_media_without_writing_catalog(
    tmp_path, catalog, regular
):
    catalog(("memo", "memo.m4a", stamp(date(2026, 3, 1))))
    db = tmp_path / "CloudRecordings.db"
    original = db.read_bytes()
    path = tmp_path / "memo.m4a"
    path.symlink_to(db)
    assert regular()["error"] == "range_unavailable"
    path.unlink()
    path.touch()
    assert regular()["error"] == "range_unavailable"
    path.write_bytes(b"audio")
    assert regular(expected=0)["completed"] == 1
    with pytest.raises(SystemExit):
        regular("--checkpoint", str(db))
    assert db.read_bytes() == original


@pytest.mark.parametrize("source", ["krisp", "mymeet", "telegram", "local", "youtube"])
def test_status_cannot_claim_coverage_for_one_off_loaders(source):
    with pytest.raises(SystemExit):
        parse(["collection-status", "state.sqlite", source, "--scope", "demo"])


def test_duplicate_id_cannot_hide_missing_recording(tmp_path, catalog, regular):
    day = stamp(date(2026, 3, 15))
    first = ("a", "first.wav", day)
    for name in ("first.wav", "second.wav", "other.wav"):
        (tmp_path / name).write_bytes(b"audio")
    catalog(first, ("a", "second.wav", day))
    assert regular()["completed"] == 0
    assert b"second.wav" not in (tmp_path / "state.sqlite").read_bytes()
    catalog(first)
    assert regular()["checked_until"] is None
    # A different recording with the same timestamp cannot fill the gap.
    other = ("c", "other.wav", day)
    catalog(first, other)
    assert regular()["error"] == "range_unavailable"
    catalog(first, other, ("b", "second.wav", day))
    assert regular(expected=0)["completed"] == 3


@pytest.mark.parametrize("fix_first", [True, False])
def test_duplicate_id_can_be_reassigned_across_days(tmp_path, catalog, regular, fix_first):
    day = stamp(date(2026, 3, 15))
    for name in ("first.wav", "second.caf"):
        (tmp_path / name).write_bytes(b"audio")
    catalog(("a", "first.wav", day), ("a", "second.caf", day + 86400))
    assert regular()["completed"] == 0
    catalog(
        ("b" if fix_first else "a", "first.wav", day),
        ("a" if fix_first else "b", "second.caf", day + 86400),
    )
    assert regular(expected=0)["completed"] == 2


@pytest.mark.parametrize(
    ("second", "extra", "offset"),
    [("b.wav", True, 1), ("b.caf", False, 1), ("b.caf", False, 86400)],
)
def test_partial_recovery_never_binds_or_submits_conflicting_id(
    tmp_path, catalog, regular, monkeypatch, second, extra, offset
):
    day = stamp(date(2026, 3, 15))
    sent = []

    def capture(client, args, item):
        (file,) = item["artifacts"]
        sent.append((item["native_id"], file["_source"].name))

    monkeypatch.setattr("loaders.__main__.submit", capture)
    for name in ("a.wav", second, "c.wav"):
        (tmp_path / name).write_bytes(name.encode())
    first = ("A", "a.wav", day)
    last = ("A", second, day + offset)
    unrelated = [("C", "c.wav", day + 2)] if extra else []
    catalog(first, last)
    assert regular()["error"] == "range_unavailable"
    catalog(first, *unrelated)
    for _ in range(2):
        status = regular()
        assert status["error"] == "range_unavailable"
        assert status["checked_until"] is None
        assert sent == []

    if extra:
        # Restoring the original group alone must not erase a new discovery.
        catalog(("B", "a.wav", day), last)
        assert regular()["checked_until"] is None
        assert sent == []
        assert b"c.wav" not in (tmp_path / "state.sqlite").read_bytes()

    catalog(("B", "a.wav", day), last, *unrelated)
    assert regular(expected=0)["checked_until"] == "2026-03-31"
    assert sent == [("B", "a.wav"), ("A", second)] + ([("C", "c.wav")] if extra else [])


def test_partial_recovery_detects_new_conflict_with_known_peer(tmp_path, catalog, regular):
    day = stamp(date(2026, 3, 15))
    for name in ("a.wav", "b.wav", "c.wav", "peer.wav"):
        (tmp_path / name).write_bytes(name.encode())
    first = ("A", "a.wav", day)
    last = ("A", "b.wav", day + 1)
    peer = ("D", "peer.wav", day + 2)
    catalog(first, last, peer)
    assert regular()["completed"] == 0
    catalog(first, ("D", "c.wav", day + 3), peer)
    assert regular()["completed"] == 0
    restored = [("B", "a.wav", day), last, peer]
    catalog(*restored)
    assert regular()["completed"] == 0
    catalog(*restored, ("C", "c.wav", day + 3))
    assert regular(expected=0)["completed"] == 4
