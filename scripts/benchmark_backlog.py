"""Compare search with different numbers of transcripts awaiting BM25 windows."""

import argparse
import json
import os
import statistics
from pathlib import Path
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from archive import search
from archive.models import Search
from scripts import benchmark_search as bench


def measure(db):
    # Same English background as the regression case, with the same chunk boundaries.
    filler = "The secretary wrote the minutes and confirmed the schedule for Monday. "
    with patch.object(bench, "FILLER", filler):
        bench.load(db, 1000)
    request = Search(query="Антона Щукина", limit=5)
    for pending in (1, 101, 501):
        # Only remove windows in this disposable schema. The seal fixture has none.
        db.execute(
            """DELETE FROM term_windows WHERE artifact_id IN (
               SELECT preferred FROM calls WHERE source_key LIKE 'noise-%%' ORDER BY id LIMIT %s)""",
            (pending - 1,),
        )
        db.execute("ANALYZE term_windows")
        missing = db.execute(
            """SELECT count(*) AS n FROM calls c WHERE NOT EXISTS
               (SELECT 1 FROM term_windows w WHERE w.artifact_id=c.preferred)"""
        ).fetchone()["n"]
        assert missing == pending
        times = []
        for _ in range(4):
            start = perf_counter()
            top = search.search(db, bench.USER, request)["results"][0]
            times.append((perf_counter() - start) * 1000)
            assert top["key"] == "contact" and "Антон Щукин" in top["passage"]
        print(json.dumps({"pending": pending, "p50_ms": round(statistics.median(times[1:]), 2)}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--port", required=True, type=int, help="disposable archive_test on loopback"
    )
    args = parser.parse_args()
    with (
        patch.dict(os.environ, JINA_URL=""),
        psycopg.connect(
            host="127.0.0.1",
            port=args.port,
            dbname="archive_test",
            user="postgres",
            row_factory=dict_row,
        ) as db,
    ):
        try:
            db.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
            schema = sql.Identifier("backlog_" + uuid4().hex)
            db.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
            db.execute(sql.SQL("SET LOCAL search_path TO {},public").format(schema))
            db.execute(Path("archive/schema.sql").read_text())
            measure(db)
        finally:
            db.rollback()


if __name__ == "__main__":
    main()
