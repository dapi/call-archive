import json
import math
import os
import time
from collections import Counter

import httpx
from psycopg.types.json import Jsonb

from .lines import covering_lines, line_ends
from .terms import normalized_terms

MODEL = "jina-embeddings-v5-text-small-retrieval-mlx"


def segments(text):
    ends = line_ends(text)
    start = 0
    while start < len(text):
        end = min(start + 2600, len(text))
        if end < len(text):
            boundary = text.rfind("\n", start + 1500, end)
            if boundary != -1:
                end = boundary + 1
        part = text[start:end]
        if part.strip():
            yield start, *covering_lines(ends, start, end), part
        if end == len(text):
            break
        start = end - 200


def embed(texts, task):
    endpoint = os.environ["JINA_URL"]
    transport = httpx.HTTPTransport(uds=os.environ.get("JINA_SOCKET"))
    budget = 5 if task == "query" else 30
    deadline = time.monotonic() + budget
    with httpx.Client(transport=transport, timeout=budget, trust_env=False) as client:
        while True:
            response = client.post(
                endpoint,
                timeout=max(0.1, deadline - time.monotonic()),
                json={
                    "input": texts,
                    "model": MODEL,
                    "dimensions": 1024,
                    "input_type": "retrieval." + task,
                },
            )
            if (
                response.status_code != 503
                or response.headers.get("Retry-After") != "1"
                or time.monotonic() + 1.1 >= deadline
            ):
                break
            time.sleep(1)
    response.raise_for_status()
    data = sorted(response.json()["data"], key=lambda row: row["index"])
    if [r["index"] for r in data] != list(range(len(texts))):
        raise ValueError("Invalid embedding batch")
    for item in data:
        if len(item["embedding"]) != 1024 or not all(math.isfinite(x) for x in item["embedding"]):
            raise ValueError("Invalid embedding")
    return [json.dumps(r["embedding"], allow_nan=False) for r in data]


def windows(text):
    start = 0
    while start < len(text):
        end = min(start + 6000, len(text))
        if end < len(text):
            boundary = text.rfind("\n", start + 3000, end)
            if boundary < 0:
                boundary = text.rfind(" ", start + 3000, end)
            if boundary >= 0:
                end = boundary + 1
        terms = Counter(normalized_terms(text[start:end]))
        yield start, end - start, sum(terms.values()), Jsonb(terms)
        start = end


def index_terms(db):
    # Keep lexical indexing independent of the ML runtime and its backlog.
    batch = db.execute("""SELECT a.id,a.content FROM artifacts a JOIN calls c ON a.call_id=c.id
        WHERE a.role IN ('transcript','subtitles') AND a.size>0 AND octet_length(a.content)>0
        AND NOT EXISTS (SELECT 1 FROM term_windows w WHERE w.artifact_id=a.id)
        ORDER BY (c.preferred=a.id) DESC NULLS LAST,a.created_at DESC
        LIMIT 5 FOR UPDATE OF a SKIP LOCKED""").fetchall()
    if batch:
        with db.cursor() as cur:
            cur.executemany(
                """INSERT INTO term_windows(artifact_id,offset_chars,length_chars,
               length_terms,frequencies) VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                ((row["id"], *part) for row in batch for part in windows(row["content"])),
            )
    return len(batch)


def index_batch(db):
    batch = db.execute("""SELECT k.id,k.passage FROM chunks k
        JOIN artifacts a ON a.id=k.artifact_id JOIN calls c ON c.id=a.call_id
        WHERE k.embedding IS NULL
        ORDER BY (c.preferred=a.id) DESC NULLS LAST, k.id DESC LIMIT 4 FOR UPDATE OF k SKIP LOCKED""").fetchall()
    if not batch:
        return 0
    vectors = embed([r["passage"] for r in batch], "passage")
    with db.cursor() as cur:
        cur.executemany(
            """UPDATE chunks SET embedding=%s::vector, model=%s,indexed_at=now()
          WHERE id=%s""",
            [(vector, MODEL, r["id"]) for vector, r in zip(vectors, batch, strict=True)],
        )
    return len(batch)


def filters(user, req):
    return {
        "personal": user.personal,
        "projects": user.projects,
        "project": req.project,
        "source": req.source,
        "since": req.since,
        "until": req.until,
        "limit": req.limit,
        "skip": req.offset,
    }


ACCESS = "(%(personal)s OR (cardinality(c.projects)>0 AND c.projects <@ %(projects)s::text[]))"
FILTERS = (
    ACCESS
    + """
  AND (%(project)s::text IS NULL OR %(project)s=ANY(c.projects))
  AND (%(source)s::text IS NULL OR c.authority=%(source)s)
  AND (%(since)s::timestamptz IS NULL OR c.recorded_at >= %(since)s)
  AND (%(until)s::timestamptz IS NULL OR c.recorded_at < %(until)s)
"""
)


def search(db, user, req):
    vector = None
    if os.getenv("JINA_URL"):
        try:
            vector = embed([req.query], "query")[0]
        except (ValueError, TypeError, KeyError, httpx.HTTPError):
            pass
    params = filters(user, req) | {
        "q": req.query,
        "vector": vector,
        "model": MODEL,
        "all": req.all_versions,
        "terms": list(dict.fromkeys(normalized_terms(req.query)))[:40],
    }
    rows = db.execute(
        """WITH eligible AS MATERIALIZED (
        SELECT c.id AS call_id,c.source_key AS key, c.recorded_at,
            coalesce(c.edits->>'title',c.original->>'title') AS title,
            a.name, a.sha256, k.id,k.artifact_id AS version,k.offset_chars,k.passage,
            k.start_line,k.end_line,k.citation_v2,k.lexemes,k.embedding,k.model
        FROM calls c JOIN artifacts a ON c.id=a.call_id
        JOIN chunks k ON a.id=k.artifact_id
        WHERE """
        + FILTERS
        + """ AND (%(all)s OR c.preferred=a.id)
    ), corpus AS MATERIALIZED (
        SELECT DISTINCT version FROM eligible
    ), lengths AS MATERIALIZED (
        SELECT count(*) AS n, greatest(avg(length_terms),1) AS average
        FROM term_windows w JOIN corpus t ON t.version=w.artifact_id
    ), matches AS MATERIALIZED (
        SELECT w.artifact_id,w.offset_chars,w.length_chars,w.length_terms,
          w.frequencies || '{}'::jsonb AS freq
        FROM term_windows w JOIN corpus t ON t.version=w.artifact_id
        WHERE w.frequencies ?| %(terms)s::text[]
    ), occurrences AS MATERIALIZED (
        SELECT m.artifact_id,m.offset_chars,m.length_chars,m.length_terms,t.term,
           (m.freq->>t.term)::float AS tf
        FROM matches m CROSS JOIN LATERAL (
          SELECT term FROM unnest(%(terms)s::text[]) u(term) WHERE m.freq ? term OFFSET 0
        ) t
    ), counts AS (
        SELECT *, count(*) OVER (PARTITION BY term) AS df FROM occurrences
    ), scores AS (
        SELECT artifact_id,offset_chars,length_chars,
          sum((CASE WHEN left(term,7)='prefix:' THEN .35 ELSE 1 END) *
            ln(1+(n-df+.5)/(df+.5))*tf*2.2/(tf+1.2*(.25+.75*length_terms/average))) AS relevance
        FROM counts CROSS JOIN lengths GROUP BY artifact_id,offset_chars,length_chars
    ), windows_best AS (
        SELECT DISTINCT ON (artifact_id) * FROM scores
        ORDER BY artifact_id,relevance DESC,offset_chars
    ), terms AS (
        SELECT plainto_tsquery('simple',term) AS term
        FROM unnest(tsvector_to_array(to_tsvector('russian',%(q)s))) term LIMIT 32
    ), hits AS (
        SELECT e.id, ts_rank(e.lexemes,t.term) AS weight,
            count(*) OVER (PARTITION BY t.term::text) AS frequency
        FROM eligible e JOIN terms t ON e.lexemes @@ t.term
    ), partial AS (
        SELECT id, sum(ln(1+(SELECT count(*) FROM eligible)::float/frequency)*
            weight/(0.08+weight)) AS relevance FROM hits GROUP BY id
    ), lexical_best AS (
        SELECT DISTINCT ON (e.call_id) e.call_id,e.id,coalesce(w.relevance,p.relevance) AS relevance,
            strpos(lower(e.passage),lower(%(q)s))>0 AS exact
        FROM eligible e LEFT JOIN partial p USING(id)
        LEFT JOIN windows_best w ON e.version=w.artifact_id AND
          e.offset_chars < w.offset_chars+w.length_chars AND
          e.offset_chars+length(e.passage)>w.offset_chars
        WHERE w.artifact_id IS NOT NULL OR (p.id IS NOT NULL AND NOT EXISTS (
          SELECT 1 FROM term_windows tw WHERE tw.artifact_id=e.version))
          OR strpos(lower(e.passage),lower(%(q)s))>0
        ORDER BY e.call_id,exact DESC,coalesce(w.relevance,p.relevance) DESC NULLS LAST,p.relevance DESC NULLS LAST,e.id
    ), fulltext AS (
        SELECT *,relevance/nullif(max(relevance) OVER (),0) AS scaled
        FROM lexical_best
    ), vector_best AS (
        SELECT DISTINCT ON (call_id) call_id,id,embedding <=> %(vector)s::vector AS distance
        FROM eligible WHERE %(vector)s::vector IS NOT NULL AND embedding IS NOT NULL AND model=%(model)s
        ORDER BY call_id,distance,id
    ), ranked AS (
        SELECT e.call_id,e.key,e.title,e.recorded_at,e.version,e.name,e.sha256,e.offset_chars,e.passage,
         e.start_line,e.end_line,e.citation_v2,
         (CASE WHEN f.exact THEN 1 ELSE 0 END)+
         -- Equal passages deserve equal semantic weight, independent of insertion order.
         coalesce(0.8*f.scaled,0)+0.2*greatest(0,1-s.distance) AS score
        FROM fulltext f FULL JOIN vector_best s USING(call_id)
        JOIN eligible e ON e.id=CASE WHEN f.exact OR s.id IS NULL OR f.scaled IS NOT NULL
              THEN f.id ELSE s.id END
    )
    SELECT page.*, CASE WHEN NOT page.citation_v2 THEN a.content END AS legacy_content FROM (
        SELECT * FROM ranked ORDER BY score DESC,call_id LIMIT %(limit)s OFFSET %(skip)s
    ) page LEFT JOIN artifacts a ON NOT page.citation_v2 AND a.id=page.version
    ORDER BY page.score DESC,page.call_id""",
        params,
    ).fetchall()
    for row in rows:
        content = row.pop("legacy_content")
        if not row.pop("citation_v2"):
            # Legacy chunks are resolved lazily without rebuilding any index.
            start = row["offset_chars"]
            row["start_line"], row["end_line"] = covering_lines(
                line_ends(content), start, start + len(row["passage"])
            )
        first, last = row["start_line"], row["end_line"]
        row["uri"] = f"archive://{row['call_id']}/{row['version']}#v2:L{first}-L{last}"
    return {"results": rows, "mode": "hybrid" if vector else "lexical"}
