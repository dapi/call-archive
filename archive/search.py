import json
import math
import os
import time
from collections import Counter

import httpx
from psycopg.types.json import Jsonb

from .lines import covering_lines, line_ends
from .terms import normalized_terms, transliterate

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
  AND (%(project)s::text IS NULL OR c.projects @> ARRAY[%(project)s::text])
  AND (%(source)s::text IS NULL OR c.authority=%(source)s)
  AND (%(since)s::timestamptz IS NULL OR c.recorded_at >= %(since)s)
  AND (%(until)s::timestamptz IS NULL OR c.recorded_at < %(until)s)
"""
)


def latin_aliases(db, params):
    # Transliteration is many-to-one. Use the actual spellings of matching
    # words in accessible transcripts instead of guessing a reverse mapping.
    wanted = {t for t in params["terms"] if t.startswith(("stem:", "prefix:"))}
    if not wanted:
        return {}
    rows = db.execute(
        """WITH versions AS MATERIALIZED (
            SELECT a.id FROM calls c JOIN artifacts a ON a.call_id=c.id
            WHERE """
        + FILTERS
        + """ AND (%(all)s OR c.preferred=a.id)
            AND a.role IN ('transcript','subtitles')
        ), matching AS MATERIALIZED (
            SELECT w.frequencies FROM versions v JOIN term_windows w ON w.artifact_id=v.id
            WHERE w.frequencies ?| %(terms)s::text[]
        ), pending AS MATERIALIZED (
            SELECT v.id FROM versions v WHERE NOT EXISTS (
                SELECT 1 FROM term_windows w WHERE w.artifact_id=v.id)
        )
        SELECT substr(t,9) AS word FROM matching m, jsonb_object_keys(m.frequencies) t
            WHERE left(t,8)='literal:'
        UNION
        SELECT token[1] FROM pending v JOIN chunks k ON k.artifact_id=v.id
            CROSS JOIN LATERAL regexp_matches(lower(k.passage),'[a-z]+','g') token""",
        params,
    ).fetchall()
    aliases = {}
    for row in rows:
        word = row["word"]
        matches = wanted.intersection(normalized_terms(word))
        if matches:
            aliases[word] = 1 if any(t.startswith("stem:") for t in matches) else 0.35
    return aliases


def search(db, user, req):
    vector = None
    if os.getenv("JINA_URL"):
        try:
            vector = embed([req.query], "query")[0]
        except (ValueError, TypeError, KeyError, httpx.HTTPError):
            pass
    terms = list(dict.fromkeys(normalized_terms(req.query)))[:40]
    # Keep Latin spellings and use the same Cyrillic expansion as the BM25 index
    # when locating the matching passage inside a window.
    aliases = [transliterate(t.removeprefix("literal:")) for t in terms if t.startswith("literal:")]
    params = filters(user, req) | {
        "q": req.query,
        "vector": vector,
        "model": MODEL,
        "all": req.all_versions,
        "terms": terms,
        "local_query": " ".join([req.query, *aliases]),
    }
    params["latin"] = Jsonb(latin_aliases(db, params))
    rows = db.execute(
        """WITH eligible AS MATERIALIZED (
        SELECT c.id AS call_id,k.id,k.artifact_id AS version,k.offset_chars,
            k.offset_chars+length(k.passage) AS end_chars,
            strpos(lower(k.passage),lower(%(q)s))>0 AS exact,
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
    ), spellings AS (
        (SELECT plainto_tsquery('simple',term) AS term, 1.0::float AS factor
         FROM unnest(tsvector_to_array(to_tsvector('russian',%(local_query)s))) term LIMIT 32)
        UNION ALL
        SELECT plainto_tsquery('russian',key), value::float FROM jsonb_each_text(%(latin)s)
    ), terms AS (
        SELECT term,max(factor) AS factor,NULL::text AS prefix FROM spellings GROUP BY term
        UNION ALL
        SELECT to_tsquery('simple',quote_literal(substr(t,8)) || ':*'), .35, substr(t,8)
        FROM unnest(%(terms)s::text[]) t WHERE left(t,7)='prefix:'
    ), hits AS (
        -- :* also matches the bare five-letter stem. Remove only that lexeme,
        -- keeping longer matches even when both occur in the same passage.
        SELECT e.id, t.factor,
            ts_rank(local.words,t.term) AS weight,
            count(*) OVER (PARTITION BY t.term::text) AS frequency
        FROM terms t JOIN chunks k ON k.lexemes @@ t.term JOIN eligible e ON e.id=k.id
        CROSS JOIN LATERAL (SELECT CASE WHEN t.prefix IS NULL THEN k.lexemes
            ELSE ts_delete(k.lexemes,t.prefix) END AS words) local
        WHERE t.prefix IS NULL OR local.words @@ t.term
    ), partial AS (
        SELECT id, sum(factor*ln(1+(SELECT count(*) FROM eligible)::float/frequency)*
            weight/(0.08+weight)) AS relevance FROM hits GROUP BY id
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
