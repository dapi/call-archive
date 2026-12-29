import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from .common import file_media, record


def recordings(folder, *, suffixes=(".m4a", ".wav", ".mp3", ".caf"), newest_first=True):
    folder = folder.resolve(strict=True)
    db = folder / "CloudRecordings.db"
    if db.is_symlink():
        raise ValueError("Unexpected database link")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        columns = {row[1].upper() for row in conn.execute("PRAGMA table_info(ZCLOUDRECORDING)")}
        duration = "ZDURATION" if "ZDURATION" in columns else "NULL"
        order = "DESC" if newest_first else "ASC"
        rows = conn.execute(f"""SELECT ZUNIQUEID,ZPATH,ZDATE,{duration} FROM ZCLOUDRECORDING
            WHERE ZUNIQUEID IS NOT NULL AND ZPATH IS NOT NULL ORDER BY ZDATE {order}""")
        for key, stored, stamp, length in rows:
            path = folder / Path(stored).name
            if path.suffix.lower() not in suffixes or path.is_symlink() or not path.is_file():
                continue
            yield {
                "id": str(key),
                "audio": path,
                "filename": path.name,
                "recorded_at": datetime.fromtimestamp(float(stamp) + 978307200, UTC),
                "duration_seconds": float(length or 0),
            }


def load(args, client):
    for row in recordings(args.folder):
        path = row["audio"]
        yield record(
            row["id"],
            "Voice Memos",
            row["recorded_at"].isoformat(),
            [file_media(path, "memo" + path.suffix.lower(), args)],
        )
