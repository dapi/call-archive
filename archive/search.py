import json
import math
import os
import re
import time
from collections import Counter

import httpx
from psycopg.types.json import Jsonb

from .lines import covering_lines, line_ends
from .terms import normalized_terms, passage_terms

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


def backfill_passage_terms(db):
    # Bound lock duration and memory even for long transcripts. Empty arrays
    # are complete, so a passage containing only stop words is processed once.
    batch = db.execute("""SELECT id,passage FROM chunks WHERE match_terms IS NULL
        ORDER BY id LIMIT 128 FOR UPDATE SKIP LOCKED""").fetchall()
    if batch:
        with db.cursor() as cur:
            cur.executemany(
                "UPDATE chunks SET match_terms=%s WHERE id=%s",
                ((passage_terms(row["passage"]), row["id"]) for row in batch),
            )
    return len(batch)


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
  AND (%(project)s::text IS NULL OR c.projects @> ARRAY[%(project)s::text])
  AND (%(source)s::text IS NULL OR c.authority=%(source)s)
  AND (%(since)s::timestamptz IS NULL OR c.recorded_at >= %(since)s)
  AND (%(until)s::timestamptz IS NULL OR c.recorded_at < %(until)s)
"""
)


def exact_pattern(query):
    # A literal phrase ending in Park must not get the exact bonus for Parks.
    start = r"\m" if query[0].isalnum() else ""
    end = r"\M" if query[-1].isalnum() else ""
    return start + re.escape(query.lower()) + end


def search(db, user, req):
    vector = None
    if os.getenv("JINA_URL"):
        try:
            vector = embed([req.query], "query")[0]
        except (ValueError, TypeError, KeyError, httpx.HTTPError):
            pass
    terms = list(dict.fromkeys(normalized_terms(req.query)))[:40]
    params = filters(user, req) | {
        "q": req.query,
        "vector": vector,
        "model": MODEL,
        "all": req.all_versions,
        "terms": terms,
        "local_terms": [t for t in terms if not t.startswith("literal:")],
        "pattern": exact_pattern(req.query),
    }
    rows = db.execute(
        """WITH eligible AS MATERIALIZED (
        SELECT c.id AS call_id,k.id,k.artifact_id AS version,k.offset_chars,
            k.offset_chars+length(k.passage) AS end_chars,
            CASE WHEN strpos(lower(k.passage),lower(%(q)s))>0
                THEN lower(k.passage) ~ %(pattern)s ELSE false END AS exact,
            -- Imported passages already have canonical terms, even if the
            -- window worker is behind. Use existing Russian lexemes during backfill.
            CASE WHEN k.match_terms IS NULL THEN ARRAY(
                SELECT t FROM unnest(%(local_terms)s::text[]) t
                WHERE left(t,5)='stem:' AND substr(t,6)=ANY(tsvector_to_array(k.lexemes)))
              WHEN k.match_terms && %(local_terms)s::text[] THEN ARRAY(
                SELECT t FROM unnest(%(local_terms)s::text[]) t WHERE t=ANY(k.match_terms))
            END AS local_hits,
            -- Cosine distance is NaN for a zero vector. PostgreSQL sorts NaN
            -- above finite scores, so treat it like a missing embedding.
            CASE WHEN %(vector)s::vector IS NOT NULL AND k.model=%(model)s
              THEN greatest(0,1-nullif(k.embedding <=> %(vector)s::vector,'NaN'::float))
              ELSE 0 END AS similarity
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
        SELECT w.artifact_id,w.offset_chars,w.length_chars,w.length_terms,w.frequencies AS freq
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
    ), hits AS (
        -- Count each canonical spelling once per passage, including when a
        -- speaker is named in both alphabets. No English stemming of names.
        SELECT e.id,term,count(*) OVER (PARTITION BY term) AS frequency
        FROM eligible e CROSS JOIN LATERAL unnest(e.local_hits) term
    ), partial AS (
        SELECT id,sum((CASE WHEN left(term,7)='prefix:' THEN .35 ELSE 1 END) *
            ln(1+(SELECT count(*) FROM eligible)::float/frequency)) AS relevance
        FROM hits GROUP BY id
    ), signals AS MATERIALIZED (
        SELECT e.call_id,e.id,w.artifact_id,w.relevance AS window_relevance,
            p.relevance AS partial_relevance,e.exact,
            w.artifact_id IS NOT NULL OR (p.id IS NOT NULL AND NOT EXISTS (
              SELECT 1 FROM term_windows tw WHERE tw.artifact_id=e.version)) AS matched,
            e.similarity
        FROM eligible e LEFT JOIN partial p ON p.id=e.id
        LEFT JOIN windows_best w ON e.version=w.artifact_id AND
          e.offset_chars < w.offset_chars+w.length_chars AND
          e.end_chars>w.offset_chars
    ), candidates AS (
        SELECT *,max(partial_relevance) OVER (PARTITION BY artifact_id) AS peak
        FROM signals WHERE matched OR exact OR similarity>0
    ), weighted AS (
        -- Only the strongest local match earns the full BM25 window score.
        -- Keep window-only matches when the two tokenizers disagree.
        SELECT *,CASE
          WHEN window_relevance IS NOT NULL AND peak > 0
            THEN window_relevance * (coalesce(partial_relevance,0) / peak)
          WHEN matched OR exact THEN coalesce(window_relevance,partial_relevance)
        END AS lexical FROM candidates
    ), best AS (
        -- Combine signals only for the same chunk, then pick a single result per call.
        SELECT DISTINCT ON (call_id) call_id,id,
          (CASE WHEN exact THEN 1 ELSE 0 END)
            +coalesce(0.8*lexical/nullif(max(lexical) OVER (),0),0)+0.2*similarity AS score
        FROM weighted ORDER BY call_id,exact DESC,score DESC,partial_relevance DESC NULLS LAST,id
    ), page AS MATERIALIZED (
        SELECT * FROM best ORDER BY score DESC,call_id LIMIT %(limit)s OFFSET %(skip)s
    )
    SELECT c.id AS call_id,c.source_key AS key,
      coalesce(c.edits->>'title',c.original->>'title') AS title,c.recorded_at,
      k.artifact_id AS version,a.name,a.sha256,k.start_line,k.end_line,k.offset_chars,k.passage,p.score,
      k.citation_v2,CASE WHEN NOT k.citation_v2 THEN a.content END AS legacy_content
    FROM page p JOIN calls c ON c.id=p.call_id JOIN chunks k ON k.id=p.id
    JOIN artifacts a ON a.id=k.artifact_id ORDER BY p.score DESC,p.call_id""",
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
