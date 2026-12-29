"""Offline examples of the regular collection contract."""

import hashlib
import sqlite3
import subprocess
import sys
from datetime import date, timedelta

import httpx
import pytest

from loaders.__main__ import parse
from loaders.collection import RangeUnavailable, collect, read_status
from loaders.common import record, submit, text_file


def day(number):
    return date(2026, 3, 1) + timedelta(days=number - 1)


class Inventory:
    """Stable date bounds; page tokens are local to each enumeration."""

    def __init__(self):
        self.rows = [(1, "first")]
        self.windows = []
        self.oldest = day(1)

    def __call__(self, start, end):
        self.windows.append((start, end))
        if start < self.oldest:
            raise RangeUnavailable("private provider details")
        rows = [(d, key) for d, key in sorted(self.rows) if start <= day(d) <= end]
        for offset in range(0, len(rows), 2):
            for d, key in rows[offset : offset + 2]:
                yield record(key, "Synthetic", f"{day(d)}T12:00:00Z", [text_file("Synthetic")])


def test_outage_partial_page_retry_and_late_record(tmp_path):
    inventory = Inventory()
    state = tmp_path / "collection.sqlite"
    args = parse(["zoom", "--scope", "demo", "--apply"])
    cards, operations, deliveries = {}, {}, []
    fail_verification = False

    def archive(request):
        import hashlib
        import json

        data = json.loads(request.content)
        if request.url.path == "/import_call":
            key = "/".join(data[field] for field in ("authority", "scope", "native_id"))
            deliveries.append(data["native_id"])
            if data["operation_id"] not in operations:
                assert key not in cards
                operations[data["operation_id"]] = key
                (file,) = data["artifacts"]
                cards[key] = {
                    "artifacts": [
                        {
                            "name": file["name"],
                            "role": file["role"],
                            "id": key,
                            "sha256": hashlib.sha256(file["text"].encode()).hexdigest(),
                        }
                    ]
                }
            assert operations[data["operation_id"]] == key
            return httpx.Response(200, json={"call_id": key})
        assert request.url.path == "/get_call"
        if data["key"] == "zoom/demo/in-gap" and fail_verification:
            return httpx.Response(503, text="private archive details")
        return httpx.Response(200, json=cards[data["key"]])

    with httpx.Client(
        base_url="https://archive.example", transport=httpx.MockTransport(archive)
    ) as api:

        def run(end):
            return collect(
                state,
                source="zoom",
                scope="demo",
                since=day(1),
                until=end,
                overlap_days=2,
                enumerate_records=inventory,
                submit_record=lambda item: submit(api, args, item),
            )

        assert run(day(3)).checked_until == str(day(3))
        inventory.rows += [(10, "in-gap"), (24, "after-gap")]
        fail_verification = True
        failed = run(day(25))
        assert failed.checked_until == str(day(3))
        assert failed.attempted_since == str(day(2)) and failed.attempted_until == str(day(25))
        assert failed.lag_days == 22 and failed.error == "submission:HTTPStatusError"
        assert deliveries == ["first", "in-gap"]  # wrote the record, but did not verify it
        assert read_status(state, source="zoom", scope="demo") == failed

        fail_verification = False
        assert run(day(26)).checked_since == str(day(2))
        # Appears after the previous successful run, inside its overlap.
        inventory.rows.append((25, "late"))
        status = run(day(27))
        assert status.checked_since == str(day(25)) and status.checked_until == str(day(27))
        assert status.lag_days == 0 and status.error is None
        assert inventory.windows == [
            (day(1), day(3)),
            (day(2), day(25)),
            (day(2), day(26)),
            (day(25), day(27)),
        ]
        assert deliveries == ["first", "in-gap", "in-gap", "after-gap", "late"]
        assert set(cards) == {
            f"zoom/demo/{key}" for key in ("first", "in-gap", "after-gap", "late")
        }


def test_unavailable_range_is_not_skipped_and_state_is_scoped(tmp_path):
    inventory = Inventory()
    state = tmp_path / "collection.sqlite"

    def run(end, source="sample", scope="one", since=None, overlap=2):
        return collect(
            state,
            source=source,
            scope=scope,
            since=since or day(1),
            until=end,
            overlap_days=overlap,
            enumerate_records=inventory,
            submit_record=lambda _: None,
        )

    assert read_status(state, source="sample", scope="one") is None
    assert not state.exists()
    assert run(day(4)).error is None
    inventory.oldest = day(8)
    blocked = run(day(20))
    assert blocked.error == "range_unavailable"
    assert blocked.checked_since == str(day(1)) and blocked.checked_until == str(day(4))
    assert blocked.attempted_since == str(day(3)) and blocked.attempted_until == str(day(20))
    assert blocked.lag_days == 16
    with pytest.raises(ValueError):
        run(day(21), since=day(8))
    with pytest.raises(ValueError):
        run(day(19))
    assert read_status(state, source="sample", scope="one") == blocked
    assert run(day(21), scope="two", since=day(8)).error is None
    assert run(day(21), source="other", since=day(8)).error is None
    assert read_status(state, source="sample", scope="one") == blocked
    inventory.oldest = day(1)
    assert run(day(21), overlap=1).checked_since == str(day(3))


def test_pagination_failure_after_yield_leaves_initial_range_unchecked(tmp_path):
    state = tmp_path / "collection.sqlite"
    inventory = Inventory()
    delivered = []

    def broken(start, end):
        yield from inventory(start, end)
        raise ConnectionError("private URL")

    def run(end, enumerate_records):
        return collect(
            state,
            source="sample",
            scope="one",
            since=day(1),
            until=end,
            overlap_days=1,
            enumerate_records=enumerate_records,
            submit_record=lambda item: delivered.append(item["native_id"]),
        )

    failed = run(day(16), broken)
    assert failed.checked_since is None and failed.checked_until is None
    assert failed.lag_days == 16 and failed.error == "enumeration:ConnectionError"
    assert run(day(17), inventory).checked_since == str(day(1))
    assert delivered == ["first", "first"]


def test_interrupt_preserves_previous_checkpoint(tmp_path):
    state = tmp_path / "collection.sqlite"
    inventory = Inventory()

    def interrupted(_):
        raise KeyboardInterrupt

    def run(end, write):
        return collect(
            state,
            source="sample",
            scope="one",
            since=day(1),
            until=end,
            overlap_days=1,
            enumerate_records=inventory,
            submit_record=write,
        )

    before = run(day(3), lambda _: None)
    inventory.rows.append((20, "after-outage"))
    with pytest.raises(KeyboardInterrupt):
        run(day(21), interrupted)
    after = read_status(state, source="sample", scope="one")
    assert (after.checked_since, after.checked_until) == (
        before.checked_since,
        before.checked_until,
    )
    assert after.error == "incomplete"
    assert (after.attempted_since, after.attempted_until) == (str(day(3)), str(day(21)))
    delivered = []
    assert run(day(22), lambda item: delivered.append(item["native_id"])).checked_until == str(
        day(22)
    )
    assert inventory.windows[-2:] == [(day(3), day(21)), (day(3), day(22))]
    assert delivered == ["after-outage"]


def test_failed_submissions_must_reappear_and_verify_before_advancing(tmp_path):
    state = tmp_path / "checkpoint.sqlite"
    inventory = Inventory()
    failing = set()

    def submit_item(item):
        if item["native_id"] in failing:
            raise ConnectionError("private response")

    def run(end, scope="demo"):
        return collect(
            state,
            source="zoom",
            scope=scope,
            since=day(1),
            until=day(end),
            overlap_days=2,
            enumerate_records=inventory,
            submit_record=submit_item,
        )

    assert run(3).checked_until == str(day(3))
    failing.update(["missing-one", "missing-two"])
    inventory.rows = [(5, "missing-one")]
    assert run(20).error == "submission:ConnectionError"
    inventory.rows = [(6, "missing-two")]
    assert run(21).error == "submission:ConnectionError"
    inventory.rows = []
    missing = run(22)
    assert missing.error == "range_unavailable"
    assert missing.checked_until == str(day(3))
    assert read_status(state, source="zoom", scope="demo") == missing
    assert run(22, scope="other").error is None
    failing.clear()
    inventory.rows = [(6, "missing-two")]
    assert run(23).error == "range_unavailable"
    inventory.rows = [(5, "missing-one")]
    restored = run(24)
    assert restored.error is None and restored.checked_until == str(day(24))
    assert b"missing-one" not in state.read_bytes()
    assert b"missing-two" not in state.read_bytes()


def test_discovery_survives_process_exit_and_excludes_other_writers(tmp_path):
    state = tmp_path / "collection.sqlite"
    # Exit in the middle of enumeration without running finally or context managers.
    child = """
import os, sys
from datetime import date
from pathlib import Path
from loaders.collection import collect

def inventory(start, end, remember):
    remember([("a", "one.m4a"), ("a", "two.m4a")])
    os._exit(17)

collect(Path(sys.argv[1]), source="zoom", scope="demo", since=date(2026, 3, 1),
        until=date(2026, 3, 21), overlap_days=14, enumerate_inventory=inventory,
        submit_record=lambda item: None)
"""
    result = subprocess.run([sys.executable, "-c", child, str(state)], check=False, timeout=20)
    assert result.returncode == 17
    assert read_status(state, source="zoom", scope="demo").error == "incomplete"

    def run(inventory):
        return collect(
            state,
            source="zoom",
            scope="demo",
            since=day(1),
            until=day(22),
            overlap_days=1,
            enumerate_inventory=inventory,
            submit_record=lambda item: None,
        )

    def recovery(start, end, remember):
        assert start == day(1)
        remember([("a", "one.m4a")])
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            run(lambda *_: [])
        assert read_status(state, source="zoom", scope="demo").checked_until is None
        yield {"native_id": "a", "artifacts": [{"name": "one.m4a"}]}

    assert run(recovery).error == "range_unavailable"
    # The first file was verified in the previous run. Only the second is outstanding.
    restored = run(lambda *_: [{"native_id": "a", "artifacts": [{"name": "two.m4a"}]}])
    assert restored.error is None and restored.checked_until == str(day(22))


def test_previous_meeting_only_hash_stays_pending_until_verified(tmp_path):
    state = tmp_path / "old.sqlite"
    inventory = Inventory()

    def run(end):
        return collect(
            state,
            source="zoom",
            scope="demo",
            since=day(1),
            until=day(end),
            overlap_days=2,
            enumerate_records=inventory,
            submit_record=lambda item: None,
        )

    run(3)
    with sqlite3.connect(state) as db:
        db.execute(
            "INSERT INTO pending_submissions VALUES ('zoom','demo',?)",
            (hashlib.sha256(b"unverified").digest(),),
        )
    assert run(4).error == "range_unavailable"
    inventory.rows.append((4, "unverified"))
    assert run(5).checked_until == str(day(5))


def test_expected_file_count_is_scoped_and_cleared_with_checkpoint(tmp_path):
    state = tmp_path / "files.sqlite"

    def run(count, *, complete=False, scope="one"):
        def inventory(start, end, remember):
            if count is not None:
                if complete:
                    remember([], complete=[("meeting", count)])
                else:
                    remember([], incomplete=[("meeting", count)])
            return []

        return collect(
            state,
            source="zoom",
            scope=scope,
            since=day(1),
            until=day(2),
            overlap_days=1,
            enumerate_inventory=inventory,
            submit_record=lambda _: None,
        )

    # Each attempt reopens SQLite. A later contradiction cannot lower the floor.
    for count in (2, 4, 1):
        assert run(count).error == "range_unavailable"
    assert run(1, complete=True, scope="other").error is None
    assert run(3, complete=True).error == "range_unavailable"
    # Fail the final status write after marker deletion. Both must roll back.
    with sqlite3.connect(state) as db:
        db.execute("""CREATE TRIGGER reject_success BEFORE INSERT ON collection
            WHEN NEW.error IS NULL BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
    assert run(4, complete=True).error == "enumeration:IntegrityError"
    with sqlite3.connect(state) as db:
        db.execute("DROP TRIGGER reject_success")
    assert run(None).error == "range_unavailable"
    assert run(3, complete=True).error == "range_unavailable"
    assert run(4, complete=True).checked_until == str(day(2))
    assert run(1, complete=True).error is None
    with sqlite3.connect(state) as db:
        assert db.execute("SELECT count(*) FROM pending_file_counts").fetchone() == (0,)
