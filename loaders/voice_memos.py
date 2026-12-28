import sqlite3
from contextlib import closing
from pathlib import Path

from .common import media, read, record


def load(args, client):
    folder = args.folder.resolve(strict=True)
    db = folder / "CloudRecordings.db"
    if db.is_symlink():
        raise ValueError("Unexpected database link")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        rows = conn.execute("""SELECT ZUNIQUEID,ZPATH,ZDATE FROM ZCLOUDRECORDING
            WHERE ZUNIQUEID IS NOT NULL AND ZPATH IS NOT NULL ORDER BY ZDATE DESC""")
        for key, stored, stamp in rows:
            path = folder / Path(stored).name
            if path.suffix.lower() not in {".m4a", ".wav", ".mp3", ".caf"} or not path.is_file():
                continue
            yield record(
                key,
                "Voice Memos",
                float(stamp) + 978307200,
                [media(read(path), "memo" + path.suffix.lower())],
            )
