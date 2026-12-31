"""Date checkpoints for sources that can exhaustively enumerate a bounded window."""

import hashlib
import json
import sqlite3
from contextlib import ExitStack, closing
from dataclasses import astuple, dataclass, replace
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


# Existing checkpoints have three-column pending_submissions rows. Reuse their
# empty-name meeting marker as the key without needing to rewrite those rows.
COUNTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_file_counts (
    source TEXT NOT NULL,
    scope TEXT NOT NULL,
    meeting_hash BLOB NOT NULL,
    expected INTEGER NOT NULL,
    PRIMARY KEY (source, scope, meeting_hash)
)
"""


WINDOWS_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_windows (
    source TEXT NOT NULL,
    scope TEXT NOT NULL,
    since TEXT NOT NULL,
    until TEXT NOT NULL,
    expected INTEGER NOT NULL,
    PRIMARY KEY (source, scope, since, until)
)
"""


DAYS_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_days (
    source TEXT NOT NULL,
    scope TEXT NOT NULL,
    meeting_hash BLOB NOT NULL,
    day_hash BLOB NOT NULL,
    PRIMARY KEY (source, scope, meeting_hash)
)
"""


# A row without a source UUID may still have a timestamp and several file IDs.
# Keep them together so two unrelated meetings cannot jointly acknowledge it.
GROUPS_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_groups (
    source TEXT NOT NULL,
    scope TEXT NOT NULL,
    since TEXT NOT NULL,
    until TEXT NOT NULL,
    evidence TEXT NOT NULL,
    expected INTEGER NOT NULL,
    PRIMARY KEY (source, scope, since, until, evidence)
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


def _file_hash(native_id, name):
    # Source names include Zoom's stable file ID and type, never the download URL.
    # A length prefix separates the two fields even for arbitrary Unicode IDs.
    key = native_id.encode()
    return hashlib.sha256(len(key).to_bytes(8) + key + name.encode()).digest()


def _item_keys(item):
    native = item["native_id"]
    # Older checkpoints may contain the original meeting-only hash.
    yield hashlib.sha256(native.encode()).digest()
    for f in item.get("artifacts", ()):
        yield _file_hash(native, f["name"])


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _group(stamp, identifiers, count):
    return (_digest(stamp) if stamp else None, sorted(map(_digest, identifiers)), count)


def _candidate(window, native, stamp, ids, size):
    return (
        _digest(native),
        window,
        _digest(stamp) if stamp else None,
        set(map(_digest, ids)),
        size,
    )


def _covered(window, snapshot, candidates):
    # Each row needs its own meeting. Reassign a flexible match if a later
    # row has only one possible UUID. A timestamp also pins a misplaced row
    # to its actual day, even when it was discovered in another window.
    excluded = set(snapshot["known"])
    choices = [
        [
            native
            for native, bounds, when, files, size in candidates
            if native not in excluded
            and (stamp == when if stamp else window == bounds)
            and count <= size
            and files.issuperset(ids)
        ]
        for stamp, ids, count in snapshot["rows"]
    ]
    assigned = {}

    def match(index, visited):
        for native in choices[index]:
            if native in visited:
                continue
            visited.add(native)
            if native not in assigned or match(assigned[native], visited):
                assigned[native] = index
                return True
        return False

    return all(match(index, set()) for index in range(len(choices)))


class Pending:
    """Durable obligations scoped to one source/account, with no raw provider data."""

    def __init__(self, db, source, scope):
        self.db = db
        self.key = (source, scope)

        self.windows = {
            (date.fromisoformat(start), date.fromisoformat(end)): count
            for start, end, count in db.execute(
                "SELECT since, until, expected FROM pending_windows WHERE source=? AND scope=?",
                self.key,
            )
        }
        self.days = dict(
            db.execute(
                "SELECT meeting_hash, day_hash FROM pending_days WHERE source=? AND scope=?",
                self.key,
            )
        )
        self.groups = []
        self.candidates = []
        legacy = {}
        for left, right, evidence, count in db.execute(
            "SELECT since, until, evidence, expected FROM pending_groups WHERE source=? AND scope=?",
            self.key,
        ):
            snapshot = json.loads(evidence)
            bounds = date.fromisoformat(left), date.fromisoformat(right)
            if isinstance(snapshot, list):
                # Older groups lack page boundaries. Treat distinct rows in
                # a multi-meeting window as peers to avoid double counting.
                legacy.setdefault(bounds, []).append([*snapshot, count])
            else:
                self.groups.append((bounds, snapshot))
        for bounds, rows in legacy.items():
            if self.windows.get(bounds) == 1:
                # A single promised row may have changed across attempts.
                self.groups.extend((bounds, {"rows": [row], "known": []}) for row in rows)
            else:
                self.groups.append((bounds, {"rows": rows, "known": []}))
        if legacy:
            # Freeze the interpretation before any retry can increase the
            # window minimum. A failed migration must leave old rows intact.
            with db:
                db.execute("DELETE FROM pending_groups WHERE source=? AND scope=?", self.key)
                for bounds, snapshot in self.groups:
                    self._save_group(bounds, snapshot)
        self.expected = dict(
            db.execute(
                "SELECT meeting_hash, expected FROM pending_file_counts WHERE source=? AND scope=?",
                self.key,
            )
        )
        # Older versions stored names derived from a possibly conflicting type.
        self.outstanding = {
            row[0]
            for row in db.execute(
                "SELECT record_hash FROM pending_submissions WHERE source=? AND scope=?", self.key
            )
        }
        self.resolved = set()

    def _save_group(self, bounds, snapshot):
        start, end = bounds
        self.db.execute(
            "INSERT OR IGNORE INTO pending_groups VALUES (?, ?, ?, ?, ?, ?)",
            (*self.key, str(start), str(end), json.dumps(snapshot), len(snapshot["rows"])),
        )

    def _remember_partial_snapshot(self, window, rows):
        # A partial retry can reveal new recordings. Preserve their evidence
        # without trusting a provisional ID. A filename already claimed by an
        # earlier group may be temporarily reused; retain the original claim
        # and require a distinct row for each observed timestamp in this scan.
        claimed = {
            name
            for bounds, group in self.groups
            if bounds == window
            for _, names, _ in group["rows"]
            for name in names
        }
        # Previously identified peers already have durable submission markers.
        # Keep them out of the matching graph for a large catalog.
        known = {
            peer for bounds, group in self.groups if bounds == window for peer in group["known"]
        }
        evidence = []
        for native, stamp, names, count in rows:
            if isinstance(native, str) and _digest(native) in known:
                continue
            when, hashes, size = _group(stamp, names, count)
            evidence.append((when, [h for h in hashes if h not in claimed], size))
        if evidence:
            with self.db:
                self._save_group(window, {"rows": evidence, "known": sorted(known)})

    def replay(self, enumerate_inventory, start, end):
        # Recheck the exact bounds that produced a total. A new meeting on
        # another day must not make up for a missing row on a failed page.
        self.bounds = start, end
        for left, right in sorted(self.windows):
            if not start <= left <= right <= end:
                raise RangeUnavailable
            if start < left:
                yield from enumerate_inventory(start, left - timedelta(days=1), self)
            yield from enumerate_inventory(left, right, self)
            if right == end:
                return
            start = right + timedelta(days=1)
        yield from enumerate_inventory(start, end, self)

    def __call__(
        self,
        files,
        *,
        complete=(),
        incomplete=(),
        resolved_files=(),
        window=None,
        minimum=0,
        reported=None,
        anonymous=(),
        peers=(),
        days=(),
        candidates=(),
        snapshot_rows=None,
    ):
        snapshot_candidates = (
            [_candidate(window, *row) for row in candidates] if self.groups else []
        )
        if snapshot_rows is not None:
            # A local catalog is a complete snapshot of this exact replay window.
            # Until every ambiguous row is accounted for, even a now-unique ID
            # could belong to the missing sibling. Do not persist its bindings.
            for bounds, snapshot in self.groups:
                if bounds == window and (
                    reported < self.windows.get(window, 0)
                    or not _covered(window, snapshot, snapshot_candidates)
                ):
                    self._remember_partial_snapshot(window, snapshot_rows)
                    raise RangeUnavailable

        # Discovery is durable even if the continuation token or a later page
        # fails validation. Only stage removal of a marker until the run finishes.
        changed_day = False
        with self.db:
            # A UUID belongs to one UTC day across all pages and retries.
            # Preserve the first observation and any other files on a bad page.
            for native, day in days:
                marker = _file_hash(native, "")
                observed = _file_hash(native, day)
                if marker not in self.days:
                    self.days[marker] = observed
                    self.db.execute(
                        "INSERT INTO pending_days VALUES (?, ?, ?, ?)",
                        (*self.key, marker, observed),
                    )
                elif self.days[marker] != observed:
                    changed_day = True
            if window is not None:
                start, end = window
                expected = max(minimum, self.windows.get(window, 0))
                if expected:
                    self.windows[window] = expected
                    self.db.execute(
                        "INSERT OR REPLACE INTO pending_windows VALUES (?, ?, ?, ?, ?)",
                        (*self.key, str(start), str(end), expected),
                    )
                if anonymous:
                    # Preserve multiplicity and prior pages' identified peers.
                    # Separate attempts may describe the same missing meetings.
                    snapshot = {
                        "rows": [_group(*row) for row in anonymous],
                        "known": sorted(map(_digest, peers)),
                    }
                    self._save_group(window, snapshot)
            self._add(_file_hash(native, name) for native, name in files)
            # Even an apparently complete row may belong to a rejected page.
            # Keep its identity until the entire scan commits successfully.
            self._add(_file_hash(native, "") for native, _ in complete)
            for native, count in incomplete:
                marker = _file_hash(native, "")
                self._add([marker])
                self.expected[marker] = max(count, self.expected.get(marker, 0))
                self.db.execute(
                    "INSERT OR REPLACE INTO pending_file_counts VALUES (?, ?, ?, ?)",
                    (*self.key, marker, self.expected[marker]),
                )
        if changed_day or (window is not None and reported is not None and reported < expected):
            raise RangeUnavailable
        self.candidates.extend(snapshot_candidates)
        for native, size in complete:
            marker = _file_hash(native, "")
            if size < self.expected.get(marker, 0):
                raise RangeUnavailable
            self.resolved.add(marker)
        for native, name in resolved_files:
            key = _file_hash(native, name)
            if key in self.outstanding:
                self.resolved.add(key)

    def finish(self):
        # No rejected page, failed download or interrupted run can erase an
        # outstanding list. Legacy markers without saved counts work here too.
        self._forget(self.resolved)
        if self.remaining() or not all(
            _covered(window, snapshot, self.candidates) for window, snapshot in self.groups
        ):
            raise RangeUnavailable
        self.db.execute("DELETE FROM pending_days WHERE source=? AND scope=?", self.key)
        self.db.execute("DELETE FROM pending_groups WHERE source=? AND scope=?", self.key)
        self.db.execute("DELETE FROM pending_file_counts WHERE source=? AND scope=?", self.key)
        self.db.execute("DELETE FROM pending_windows WHERE source=? AND scope=?", self.key)

    def remember_item(self, item):
        with self.db:
            self._add(_item_keys(item))

    def _add(self, keys):
        self.db.executemany(
            "INSERT OR IGNORE INTO pending_submissions VALUES (?, ?, ?)",
            ((*self.key, key) for key in keys),
        )

    def _forget(self, keys):
        self.db.executemany(
            "DELETE FROM pending_submissions WHERE source=? AND scope=? AND record_hash=?",
            ((*self.key, key) for key in keys),
        )

    def verified(self, item):
        with self.db:
            self._forget(_item_keys(item))

    def remaining(self):
        return (
            self.db.execute(
                "SELECT 1 FROM pending_submissions WHERE source=? AND scope=? LIMIT 1", self.key
            ).fetchone()
            is not None
        )


def _save(db, status, *, verified=None):
    with db:
        # Clearing list markers and advancing the checkpoint are one commit.
        if verified is not None:
            verified.finish()
        db.execute(
            "INSERT OR REPLACE INTO collection VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            astuple(status),
        )


def collect(
    path,
    *,
    source,
    scope,
    since,
    until,
    overlap_days,
    submit_record,
    enumerate_records=None,
    enumerate_inventory=None,
):
    """Exhaust inclusive dates and verify every discovered attachment before advancing.

    Paged sources call remember((native_id, artifact_name) pairs) as each page
    arrives. Simple iterators register their artifacts as each item arrives.
    submit_record must verify the entire submitted item and be safe to replay.
    """
    if not source or not scope or overlap_days < 1 or since > until:
        raise ValueError("Invalid collection bounds or identity")
    if (enumerate_records is None) == (enumerate_inventory is None):
        raise ValueError("Supply exactly one enumerator")
    # A separate SQLite reservation serializes collectors across short, durable
    # commits. No state lives in the lock file. Process exit releases the lock.
    lock_path = str(path.resolve()) + ".lock"
    with (
        closing(sqlite3.connect(lock_path, timeout=0)) as lock,
        closing(sqlite3.connect(path, timeout=0)) as db,
    ):
        lock.execute("BEGIN IMMEDIATE")
        db.execute(SCHEMA)
        db.execute(PENDING_SCHEMA)
        db.execute(COUNTS_SCHEMA)
        db.execute(WINDOWS_SCHEMA)
        db.execute(DAYS_SCHEMA)
        db.execute(GROUPS_SCHEMA)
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
            start = min(start, date.fromisoformat(previous.attempted_since))

        # Keep the last checked bounds, but retain this attempt's full replay
        # window even if the process exits without running any cleanup.
        attempt = Status(
            source,
            scope,
            str(since),
            checked_since,
            checked_until,
            str(start),
            str(until),
            0,
            "incomplete",
        )
        _save(db, attempt)
        pending = Pending(db, source, scope)
        completed, phase = 0, "enumeration"
        try:
            with ExitStack() as stack:
                if enumerate_inventory is not None:
                    records = pending.replay(enumerate_inventory, start, until)
                else:
                    records = iter(enumerate_records(start, until))
                if hasattr(records, "close"):
                    stack.callback(records.close)
                for item in records:
                    if enumerate_inventory is None:
                        pending.remember_item(item)
                    phase = "submission"
                    submit_record(item)
                    pending.verified(item)
                    completed += 1
                    phase = "enumeration"
            status = replace(
                attempt,
                checked_since=str(start),
                checked_until=str(until),
                completed=completed,
                error=None,
            )
            _save(db, status, verified=pending)
            return status
        except RangeUnavailable as exc:
            error = (
                "range_unavailable" if phase == "enumeration" else f"{phase}:{type(exc).__name__}"
            )
        except Exception as exc:  # noqa: BLE001 - persist only a sanitized error category
            error = f"{phase}:{type(exc).__name__}"

        status = replace(attempt, completed=completed, error=error)
        _save(db, status)
        return status
