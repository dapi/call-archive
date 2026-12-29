"""Date checkpoints for sources that can exhaustively enumerate a bounded window."""

import hashlib
import sqlite3
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import date, timedelta


class RangeUnavailable(Exception):
    """The source cannot confirm coverage for the requested dates."""


@dataclass(frozen=True)
class Status:
    source: str
    scope: str
    initial_since: str
    checked_since: str | None
    checked_until: str | None
    attempted_since: str
    attempted_until: str
    completed: int
    error: str | None

    @property
    def lag_days(self):
        return self.lag_at(date.fromisoformat(self.attempted_until))

    def lag_at(self, target):
        if self.checked_until is None:
            return max(0, (target - date.fromisoformat(self.initial_since)).days + 1)
        return max(0, (target - date.fromisoformat(self.checked_until)).days)


SCHEMA = """
CREATE TABLE IF NOT EXISTS collection (
    source TEXT NOT NULL,
    scope TEXT NOT NULL,
    initial_since TEXT NOT NULL,
    checked_since TEXT,
    checked_until TEXT,
    attempted_since TEXT NOT NULL,
    attempted_until TEXT NOT NULL,
    completed INTEGER NOT NULL,
    error TEXT,
    PRIMARY KEY (source, scope)
)
"""


PENDING_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_submissions (
    source TEXT NOT NULL,
    scope TEXT NOT NULL,
    record_hash BLOB NOT NULL,
    PRIMARY KEY (source, scope, record_hash)
)
"""


def _read(db, source, scope):
    row = db.execute(
        "SELECT * FROM collection WHERE source = ? AND scope = ?", (source, scope)
    ).fetchone()
    return Status(*row) if row else None


def read_status(path, *, source, scope):
    if not path.exists():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='collection'"
        ).fetchone():
            return None
        return _read(db, source, scope)


def collect(path, *, source, scope, since, until, overlap_days, enumerate_records, submit_record):
    """Inclusive dates. Exhaust the iterator and verify every write before advancing.

    enumerate_records must raise rather than return incomplete coverage; it may
    yield before raising. submit_record must be verified and idempotent on replay.
    The SQLite writer lock serializes runs sharing a file; readers see the last
    committed attempt. An interrupted process leaves the preceding state intact.
    """
    if not source or not scope or overlap_days < 1 or since > until:
        raise ValueError("Invalid collection bounds or identity")
    with closing(sqlite3.connect(path, timeout=0)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(SCHEMA)
        db.execute(PENDING_SCHEMA)
        previous = _read(db, source, scope)
        checked_since = previous.checked_since if previous else None
        checked_until = previous.checked_until if previous else None
        if previous and (
            str(since) != previous.initial_since or str(until) < previous.attempted_until
        ):
            raise ValueError("Cannot change initial date or move target backwards")
        start = since
        if checked_until is not None:
            last = date.fromisoformat(checked_until)
            start = last - timedelta(days=min(overlap_days - 1, (last - since).days))
        if previous and previous.error:
            # Reducing overlap must not drop any part of a known failed window.
            start = min(start, date.fromisoformat(previous.attempted_since))

        # A complete page count on retry cannot prove that an earlier failed
        # submission is still present. Keep only opaque identities, scoped like
        # the checkpoint, and clear each one only after a verified submission.
        pending = {
            row[0]
            for row in db.execute(
                "SELECT record_hash FROM pending_submissions WHERE source=? AND scope=?",
                (source, scope),
            )
        }
        previous_pending = pending.copy()
        completed, error, phase = 0, None, "enumeration"
        try:
            # Close suspended generators on a failed write (e.g. source files).
            with ExitStack() as stack:
                records = iter(enumerate_records(start, until))
                if hasattr(records, "close"):
                    stack.callback(records.close)
                for item in records:
                    phase = "submission"
                    identity = hashlib.sha256(item["native_id"].encode()).digest()
                    pending.add(identity)
                    submit_record(item)
                    pending.remove(identity)
                    completed += 1
                    phase = "enumeration"
            if pending:
                raise RangeUnavailable
        except RangeUnavailable as exc:
            error = (
                "range_unavailable" if phase == "enumeration" else f"{phase}:{type(exc).__name__}"
            )
        except Exception as exc:  # noqa: BLE001 - persist only a sanitized error category
            error = f"{phase}:{type(exc).__name__}"
        else:
            checked_since, checked_until = str(start), str(until)

        if pending != previous_pending:
            db.execute(
                "DELETE FROM pending_submissions WHERE source=? AND scope=?", (source, scope)
            )
            db.executemany(
                "INSERT INTO pending_submissions VALUES (?, ?, ?)",
                ((source, scope, key) for key in pending),
            )
        status = Status(
            source,
            scope,
            str(since),
            checked_since,
            checked_until,
            str(start),
            str(until),
            completed,
            error,
        )
        db.execute(
            "INSERT OR REPLACE INTO collection VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                status.source,
                status.scope,
                status.initial_since,
                status.checked_since,
                status.checked_until,
                status.attempted_since,
                status.attempted_until,
                status.completed,
                status.error,
            ),
        )
        return status
