import sqlite3
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from .collection import RangeUnavailable
from .common import file_media, record

SUFFIXES = (".m4a", ".wav", ".mp3", ".caf")


def _rows(folder, newest_first):
    db = folder / "CloudRecordings.db"
    if db.is_symlink():
        raise ValueError("Unexpected database link")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        columns = {row[1].upper() for row in conn.execute("PRAGMA table_info(ZCLOUDRECORDING)")}
        duration = "ZDURATION" if "ZDURATION" in columns else "NULL"
        order = "DESC" if newest_first else "ASC"
        yield from conn.execute(f"""SELECT ZUNIQUEID,ZPATH,ZDATE,{duration} FROM ZCLOUDRECORDING
            ORDER BY ZDATE {order}""")


def _recorded_at(stamp):
    return datetime.fromtimestamp(float(stamp) + 978307200, UTC)


def recordings(folder, *, suffixes=SUFFIXES, newest_first=True):
    folder = folder.resolve(strict=True)
    for key, stored, stamp, length in _rows(folder, newest_first):
        if key is None or stored is None:
            continue
        path = folder / Path(stored).name
        if path.suffix.lower() not in suffixes or path.is_symlink() or not path.is_file():
            continue
        yield {
            "id": str(key),
            "audio": path,
            "filename": path.name,
            "recorded_at": _recorded_at(stamp),
            "duration_seconds": float(length or 0),
        }


def _selected_rows(folder, since, until):
    for key, stored, stamp, _ in _rows(folder, newest_first=False):
        try:
            when = _recorded_at(stamp)
        except (ValueError, TypeError, OverflowError, OSError):
            when = None
        if when and not since <= when.date() <= until:
            continue
        filename = Path(stored).name if isinstance(stored, str) and "\0" not in stored else ""
        yield key, filename, when


def _snapshot(args, remember):
    # Finish the read-only SQLite snapshot and persist the entire selection
    # before opening the first media file or contacting the archive.
    folder = args.folder.resolve(strict=True)
    rows, files, days, anonymous, incomplete = [], [], [], [], []
    ids, paths = set(), set()
    duplicate = False
    selected = list(_selected_rows(folder, args.since, args.until))
    counts = Counter(key for key, _, _ in selected)
    for key, filename, when in selected:
        # A repeated ID cannot identify even the first row. Match each row by
        # its own evidence on retry, without binding a file or day to that ID.
        if not isinstance(key, str) or not key.strip() or key != key.strip() or counts[key] > 1:
            names = [filename] if filename.strip() else []
            anonymous.append((when.isoformat() if when else None, names, 1))
            continue
        ids.add(key)
        if when:
            days.append((key, when.date().isoformat()))
        path = folder / filename
        if not when or not filename or path.suffix.lower() not in SUFFIXES:
            incomplete.append((key, 1))
            continue
        if path in paths:
            duplicate = True
        paths.add(path)
        files.append((key, "memo" + path.suffix.lower()))
        rows.append({"id": key, "audio": path, "recorded_at": when})

    remember(
        files,
        complete=[(row["id"], 1) for row in rows],
        incomplete=incomplete,
        days=days,
        window=(args.since, args.until),
        minimum=len(selected),
        reported=len(selected),
        anonymous=anonymous,
        peers=ids,
        snapshot_rows=(
            (
                native,
                when.isoformat() if when else None,
                [name] if Path(name).suffix.lower() in SUFFIXES else [],
                1,
            )
            for native, name, when in selected
        ),
        candidates=(
            (row["id"], row["recorded_at"].isoformat(), [row["audio"].name], 1) for row in rows
        ),
    )
    if duplicate or anonymous or incomplete:
        raise RangeUnavailable
    return rows


def load(args, client, *, require_complete=False, remember=None):
    rows = _snapshot(args, remember) if require_complete else recordings(args.folder)
    for row in rows:
        path = row["audio"]
        if require_complete and (
            path.is_symlink() or not path.is_file() or not path.stat().st_size
        ):
            raise RangeUnavailable
        yield record(
            row["id"],
            "Voice Memos",
            row["recorded_at"].isoformat(),
            [file_media(path, "memo" + path.suffix.lower(), args)],
        )
