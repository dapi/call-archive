"""Synthetic PostgreSQL retrieval benchmark for #2; see docs/search-benchmark.md."""

import argparse
import json
import math
import os
import random
import statistics
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from archive import search
from archive.models import Identity, Search


@dataclass(frozen=True)
class Case:
    query: str
    category: str
    axis: int
    # Call key -> unique passage marker; passages of the same call are graded separately.
    relevant: dict[str, str]


CASES = [
    Case("зелёный коридор открыт", "exact", 1, {"gate": "зелёный коридор открыт"}),
    Case("проверка упаковки", "morphology", 2, {"packing": "проверили упаковку"}),
    Case("Антона Щукина", "name", 3, {"contact": "Антон Щукин"}),
    Case("Anton Shchukin", "transliteration", 3, {"contact": "Антон Щукин"}),
    Case("Почему посылка запоздала?", "paraphrase", 4, {"delay": "мост перекрыли"}),
    Case("Где останутся дубликаты?", "paraphrase", 5, {"copies": "Запасные копии"}),
    Case("резервный маршрут", "cross-passage", 6, {"route": "резервного маршрута"}),
    Case("компенсация за опоздание", "mixed", 7, {"refund": "частичный возврат"}),
    Case("пломбировка тары", "unindexed-lexical", 8, {"seal": "пломбировке тары"}),
    Case(
        "комиссия по отгрузке",
        "multiple-calls",
        9,
        {"board": "комиссии по отгрузке", "board-notes": "комиссией по отгрузке"},
    ),
]

FILLER = "Секретарь зафиксировал ход заседания, присутствующие сверили протокол. "


def transcript(*lines):
    # Each entry fits into its own production chunk. Overlap contains only filler.
    padding = (FILLER * 23).strip() + "\n"
    return "".join(FILLER * 8 + line + "\n" + padding for line in lines)


def vector(axis, similarity=1.0):
    # Queries use unit vectors on axes 1..9. Axis 0 is orthogonal to every query.
    values = [0.0] * 1024
    values[0] = math.sqrt(1 - similarity**2)
    values[axis] = similarity
    return json.dumps(values)


VECTORS = [vector(i) for i in range(10)]

# (passage text, embedding). The label passage has a slight semantic advantage
# over the packing answer. Both share a BM25 window.
GOLD = {
    "gate": [
        ("Обсудили контроль доступа.", VECTORS[0]),
        ("Для бригад зелёный коридор открыт.", VECTORS[1]),
    ],
    "packing": [
        ("На стенде проверили этикетки.", vector(2, 0.21)),
        ("На складе проверили упаковку.", vector(2, 0.20)),
    ],
    "contact": [
        ("В графике освободилось окно.", VECTORS[0]),
        ("Встречу назначил Антон Щукин.", VECTORS[3]),
    ],
    "delay": [
        ("Назначили дежурного в смену.", VECTORS[0]),
        ("Ночью мост перекрыли; фура ждала объезда.", VECTORS[4]),
    ],
    "copies": [("Запасные копии сохранят в кассе.", VECTORS[5]), ("Опись закрыта.", VECTORS[0])],
    "route": [("Согласовали схему резервного маршрута через северный мост.", VECTORS[6])],
    "route-decoy": [
        ("Листы резервного маршрута перечислены в описи.", VECTORS[0]),
        ("Пересчитали накладные.", VECTORS[0]),
        ("Проверили график смен.", VECTORS[0]),
        ("Возвращаясь к другой теме, объедем сложный участок по дамбе.", VECTORS[6]),
    ],
    "refund": [
        ("Компенсация обсуждалась после перерыва.", VECTORS[0]),
        (
            "Та же компенсация: покупателю полагается частичный возврат из-за задержки курьера.",
            VECTORS[7],
        ),
    ],
    "seal": [("Акт о пломбировке тары подписан.", VECTORS[8])],
    "board": [("Кандидатов в состав комиссии по отгрузке утвердили.", VECTORS[9])],
    "board-notes": [("Ведомость согласована комиссией по отгрузке.", VECTORS[9])],
}

BACKGROUND = (
    "Смету ремонта пересмотрели из-за цен на материалы.",
    "Бухгалтер отправил накладную; ожидаем сверку платежей.",
    "Договор аренды подписан, ключи переданы дежурному.",
    "График уборки зависит от отпусков сотрудников.",
    "Диспетчер сверил адреса доставки и составил новый маршрут.",
    "Лаборатория проверила датчики влажности.",
    "Мастер заменил ограждение на западном въезде.",
    "Поставщик изменил упаковку, оставив прежние этикетки.",
)


USER = Identity(actor="benchmark", token="x" * 32, projects=["demo", "other"])


def copy_rows(db, table, rows):
    with db.cursor().copy("COPY " + table + " FROM STDIN") as copy:
        for row in rows:
            copy.write_row(row)


def load(db, size):
    db.execute("INSERT INTO meetings DEFAULT VALUES")
    db.execute(
        "CREATE TEMP TABLE fixture (n int, key text, projects text[], content text) ON COMMIT DROP"
    )
    calls, chunks, windows = [], [], []
    rng = random.Random(2)
    specs = [(key, ["demo"], parts) for key, parts in GOLD.items()]
    # Perfect matches that must be excluded by project or by permissions even with a filter.
    specs += [
        ("wrong-project", ["other"], GOLD["gate"]),
        ("wrong-access", ["demo", "private"], GOLD["gate"]),
    ]
    for n in range(size - len(specs)):
        lines = [(text, VECTORS[0]) for text in rng.sample(BACKGROUND, 4)]
        specs.append((f"noise-{n}", ["demo" if n % 10 == 0 else "other"], lines))
    for n, (key, projects, parts) in enumerate(specs, 1):
        content = transcript(*(text for text, _ in parts))
        calls.append((n, key, projects, content))
        passages = list(search.indexed_segments(content))
        assert len(passages) == len(parts)
        for i, (part, (text, embedding)) in enumerate(zip(passages, parts, strict=True)):
            assert [j for j, candidate in enumerate(passages) if text in candidate[3]] == [i]
            chunks.append((n, *part[:4], embedding, *part[4:]))
        if key != "seal":  # Simulate a text whose lexical index has not caught up yet.
            windows.extend((n, *window) for window in search.windows(content))
    copy_rows(db, "fixture", calls)
    db.execute("""INSERT INTO calls(id,meeting_id,authority,scope,native_id,source_key,original,
              projects,preferred) SELECT lpad(n::text,32,'0')::uuid,(SELECT id FROM meetings),
              'synthetic','',key,key,'{}',projects,('1'||lpad(n::text,31,'0'))::uuid FROM fixture""")
    db.execute("""INSERT INTO artifacts(id,call_id,role,name,sha256,size,mime,body,content)
              SELECT ('1'||lpad(n::text,31,'0'))::uuid,lpad(n::text,32,'0')::uuid,'transcript',
              'fixture.txt',encode(sha256(convert_to(content,'UTF8')),'hex'),
              octet_length(content),'text/plain',convert_to(content,'UTF8'),content FROM fixture""")
    db.execute("""CREATE TEMP TABLE fixture_chunks (n int, offset_chars int, start_line int,
               end_line int, passage text, embedding vector(1024), match_terms text[],match_span int4range) ON COMMIT DROP""")
    copy_rows(db, "fixture_chunks", chunks)
    db.execute(
        """INSERT INTO chunks(artifact_id,offset_chars,start_line,end_line,passage,
               embedding,model,citation_v2,match_terms,match_span,match_version) SELECT ('1'||lpad(n::text,31,'0'))::uuid,offset_chars,start_line,end_line,
               passage,embedding,%s,true,match_terms,match_span,3 FROM fixture_chunks ORDER BY n,offset_chars""",
        (search.MODEL,),
    )
    db.execute(
        "CREATE TEMP TABLE fixture_windows (n int, offset_chars int, length_chars int, "
        "length_terms int, frequencies jsonb) ON COMMIT DROP"
    )
    copy_rows(db, "fixture_windows", windows)
    db.execute("""INSERT INTO term_windows SELECT ('1'||lpad(n::text,31,'0'))::uuid,offset_chars,
               length_chars,length_terms,frequencies FROM fixture_windows""")
    for table in ("calls", "artifacts", "chunks", "term_windows"):
        db.execute(sql.SQL("ANALYZE {}").format(sql.Identifier(table)))


class Explain:
    """Explain the actual search SQL without modifying the production function."""

    def __init__(self, db):
        self.db = db
        self.plan = []

    def cursor(self, **kwargs):
        return self.db.cursor(**kwargs)

    def execute(self, statement, params):
        plan = self.db.execute("EXPLAIN (ANALYZE, BUFFERS) " + statement, params).fetchall()
        self.plan.extend(plan)
        # Later statements may need the actual results of earlier lookups.
        return self.db.execute(statement, params)


def quality(cases, results, k):
    calls, passages = [], []
    for case, rows in zip(cases, results, strict=True):
        expected = case.relevant
        found = {row["key"] for row in rows[:k]} & expected.keys()
        located = {
            row["key"]
            for row in rows[:k]
            if row["key"] in expected and expected[row["key"]] in row["passage"]
        }
        calls.append(len(found) / len(expected))
        passages.append(len(located) / len(expected))
    return {
        f"call_recall@{k}": round(statistics.mean(calls), 3),
        f"passage_recall@{k}": round(statistics.mean(passages), 3),
        f"passage_hit@{k}": round(statistics.mean(value > 0 for value in passages), 3),
    }


def measure(db, mode, repeats, explain):
    requests = [Search(query=c.query, project="demo", limit=5) for c in CASES]
    results = []
    for c, req in zip(CASES, requests, strict=True):
        with patch.object(search, "embed", return_value=[VECTORS[c.axis]]):
            result = search.search(db, USER, req)  # Warm-up + quality sample.
        assert result["mode"] == ("lexical" if mode == "lexical" else "hybrid")
        assert not {"wrong-project", "wrong-access"}.intersection(
            r["key"] for r in result["results"]
        )
        results.append(result["results"])
    order = list(range(len(CASES))) * repeats
    random.Random(2).shuffle(order)
    samples = []
    for i in order:
        with patch.object(search, "embed", return_value=[VECTORS[CASES[i].axis]]):
            start = perf_counter()
            search.search(db, USER, requests[i])
            samples.append((perf_counter() - start) * 1000)
    metrics = quality(CASES, results, 1) | quality(CASES, results, 5)
    metrics["samples"] = len(samples)
    sorted_ms = sorted(samples)
    metrics |= {
        "p50_ms": round(statistics.median(samples), 2),
        "p95_ms": round(sorted_ms[(95 * len(samples) + 99) // 100 - 1], 2),
    }
    metrics["cases"] = {
        c.query: {
            "category": c.category,
            "top5": [
                [
                    r["key"],
                    r["offset_chars"],
                    round(r["score"], 4),
                    r["key"] in c.relevant and c.relevant[r["key"]] in r["passage"],
                ]
                for r in rows
            ],
        }
        for c, rows in zip(CASES, results, strict=True)
    }
    if explain:
        connection = Explain(db)
        with patch.object(search, "embed", return_value=[VECTORS[3]]):
            search.search(connection, USER, requests[3])
        metrics["plan"] = [row["QUERY PLAN"] for row in connection.plan]
    return metrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--port", required=True, type=int, help="disposable archive_test on loopback"
    )
    parser.add_argument("--sizes", nargs="+", type=int, default=[100, 1000, 10000])
    parser.add_argument("--repeats", type=int, default=12)
    parser.add_argument("--explain", action="store_true")
    args = parser.parse_args()
    if min(args.sizes) < len(GOLD) + 2 or args.repeats < 1:
        parser.error("sizes must fit the golden set and repeats must be positive")
    for size in args.sizes:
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
                schema = sql.Identifier("benchmark_" + uuid4().hex)
                db.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
                db.execute(sql.SQL("SET LOCAL search_path TO {},public").format(schema))
                db.execute(Path("archive/schema.sql").read_text())
                load(db, size)
                result = {
                    "size": size,
                    "postgres": db.info.server_version,
                    "pgvector": db.execute(
                        "SELECT extversion FROM pg_extension WHERE extname='vector'"
                    ).fetchone()["extversion"],
                    "lexical": measure(db, "lexical", args.repeats, args.explain),
                }
                with patch.dict(os.environ, JINA_URL="mock"):
                    result["hybrid"] = measure(db, "hybrid", args.repeats, args.explain)
                    db.execute("UPDATE chunks SET embedding=NULL")
                    db.execute("ANALYZE chunks")
                    result["hybrid_empty"] = measure(db, "hybrid_empty", args.repeats, False)
                assert result["lexical"]["cases"] == result["hybrid_empty"]["cases"]
                print(json.dumps(result, ensure_ascii=False), flush=True)
            finally:
                db.rollback()


if __name__ == "__main__":
    main()
