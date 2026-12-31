import json
import math
import os
import re
import time
from collections import Counter

import httpx
from psycopg.types.json import Jsonb
from psycopg.types.range import Range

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


def passage_index(passage, before, after):
    """Exclude incomplete edge words without changing the cited text or its offset."""
    start, end = 0, len(passage)
    if re.match(r"\w", before) and (left := re.match(r"\w+", passage)):
        start = left.end()
    if re.match(r"\w", after) and (right := re.match(r"\w+", passage[::-1])):
        end = max(start, end - right.end())
    return passage_terms(passage[start:end]), Range(start, end)


def indexed_segments(text):
    for part in segments(text):
        start, _, _, passage = part
        end = start + len(passage)
        yield *part, *passage_index(passage, text[max(0, start - 1) : start], text[end : end + 1])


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


WINDOW_SIZE = 6000
# The term tokenizer treats underscores and changes between letters and
# digits as separators, even inside a long technical identifier.
WORD_RUN = re.compile(r"[^\W\d_]+|\d+")


def windows(text):
    start = 0
    while start < len(text):
        end = min(start + WINDOW_SIZE, len(text))
        if end < len(text):
            boundary = text.rfind("\n", start + WINDOW_SIZE // 2, end)
            if boundary < 0:
                boundary = text.rfind(" ", start + WINDOW_SIZE // 2, end)
            if boundary >= 0:
                end = boundary + 1
            elif WORD_RUN.fullmatch(text, end - 1, end + 1):
                # Dense text (e.g. CR-only lines or comma-separated names) can
                # have no spaces. Move the entire last word to the next window.
                tail = WORD_RUN.match(text[start:end][::-1])
                if tail.end() < WINDOW_SIZE:
                    end -= tail.end()
                else:
                    # A single oversized token has no safe split. Skip its
                    # features without inventing partial words or losing offsets.
                    end = WORD_RUN.match(text, start).end()
                    yield start, end - start, 0, Jsonb({})
                    start = end
                    continue
        terms = Counter(normalized_terms(text[start:end]))
        yield start, end - start, sum(terms.values()), Jsonb(terms)
        start = end


# substr() uses one-based positions. Read only the two neighbours, never send
# the whole recording over the wire for every chunk of a long transcript.
MISSING_TERMS = """SELECT k.id,k.passage,
    substr(a.content,k.offset_chars,1) AS before,
    substr(a.content,k.offset_chars+length(k.passage)+1,1) AS after
    FROM chunks k JOIN artifacts a ON a.id=k.artifact_id
    JOIN calls c ON c.id=a.call_id
    WHERE (k.match_span IS NULL OR k.match_terms IS NULL)"""


def backfill_passage_terms(db):
    batch = db.execute(
        MISSING_TERMS + " ORDER BY k.id LIMIT 128 FOR UPDATE OF k SKIP LOCKED"
    ).fetchall()
    if batch:
        with db.cursor() as cur:
            cur.executemany(
                "UPDATE chunks SET match_terms=%s,match_span=%s WHERE id=%s",
                (
                    (*passage_index(row["passage"], row["before"], row["after"]), row["id"])
                    for row in batch
                ),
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


def legacy_matches(db, params):
    """Use the import normalizer until the background worker reaches these rows."""
    # Skip the server-side cursor and its joins once the migration is complete.
    if not db.execute(
        "SELECT 1 FROM chunks WHERE match_span IS NULL OR match_terms IS NULL LIMIT 1", {}
    ).fetchone():
        return Jsonb({})
    wanted = set(params["local_terms"])
    literal = params["q"].lower()
    matches = {}
    # Old arrays may contain extra edge tokens, so use them only as a prefilter.
    # Without an array, matching windows can rule out unrelated recordings.
    # Exact phrases (including stop words) and pending windows need a separate path.
    with db.cursor(name="legacy_matches") as cur:
        cur.execute(
            MISSING_TERMS
            + " AND "
            + FILTERS
            + """
            AND (%(all)s OR c.preferred=a.id)
            AND (k.match_terms && %(local_terms)s::text[]
                OR strpos(lower(k.passage),lower(%(q)s))>0
                OR (k.match_terms IS NULL AND (
                    NOT EXISTS (SELECT 1 FROM term_windows w WHERE w.artifact_id=k.artifact_id)
                    OR EXISTS (SELECT 1 FROM term_windows w WHERE w.artifact_id=k.artifact_id
                               AND w.frequencies ?| %(local_terms)s::text[]))))""",
            params,
        )
        for row in cur:
            passage = row["passage"]
            terms, span = passage_index(passage, row["before"], row["after"])
            hits = wanted.intersection(terms)
            if hits or literal in passage[span.lower : span.upper].lower():
                matches[row["id"]] = [span.lower, span.upper, sorted(hits)]
    return Jsonb(matches)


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
    params["legacy"] = legacy_matches(db, params)
    rows = db.execute(
        """WITH eligible AS MATERIALIZED (
        SELECT c.id AS call_id,k.id,k.artifact_id AS version,k.offset_chars,
            k.offset_chars+length(k.passage) AS end_chars,
            -- A phrase that only looks complete at a cut must lose ties to
            -- an overlapping passage showing the actual word.
            CASE WHEN strpos(lower(k.passage),lower(%(q)s))>0 THEN
                CASE WHEN lower(substr(k.passage,1+lower(bounds.span),upper(bounds.span)-lower(bounds.span)))
                          ~ %(pattern)s THEN 1
                     WHEN lower(k.passage) ~ %(pattern)s THEN -1
                     ELSE 0 END
                ELSE 0 END AS phrase,
            CASE WHEN k.match_terms IS NULL OR k.match_span IS NULL THEN ARRAY(
                SELECT jsonb_array_elements_text(legacy.hit->2))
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
        CROSS JOIN LATERAL (SELECT %(legacy)s::jsonb->(k.id::text) AS hit) legacy
        CROSS JOIN LATERAL (SELECT CASE WHEN k.match_span IS NOT NULL THEN k.match_span
            WHEN legacy.hit IS NOT NULL THEN int4range((legacy.hit->>0)::int,(legacy.hit->>1)::int)
            ELSE 'empty'::int4range END AS span) bounds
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
            p.relevance AS partial_relevance,e.phrase=1 AS exact,e.phrase<0 AS cut_phrase,
            w.artifact_id IS NOT NULL OR (p.id IS NOT NULL AND NOT EXISTS (
              SELECT 1 FROM term_windows tw WHERE tw.artifact_id=e.version)) AS matched,
            e.similarity
        FROM eligible e LEFT JOIN partial p ON p.id=e.id
        LEFT JOIN windows_best w ON e.version=w.artifact_id AND
          e.offset_chars < w.offset_chars+w.length_chars AND
          e.end_chars>w.offset_chars
    ), candidates AS (
        -- Never present a truncated phrase as a quote, even when its
        -- embedding beats the overlapping chunk containing the whole word.
        SELECT *,max(partial_relevance) OVER (PARTITION BY artifact_id) AS peak,
          max(window_relevance) OVER () AS best_window,
          max(partial_relevance) FILTER (WHERE window_relevance IS NOT NULL) OVER () AS best_local
        FROM signals WHERE NOT cut_phrase AND (matched OR exact OR similarity>0)
    ), weighted AS (
        -- Only the strongest local match earns the full BM25 window score.
        -- Keep window-only matches when the two tokenizers disagree.
        SELECT *,CASE
          WHEN window_relevance IS NOT NULL AND peak > 0
            THEN window_relevance * (coalesce(partial_relevance,0) / peak)
          WHEN window_relevance IS NOT NULL THEN window_relevance
          -- Map pending evidence onto the indexed scale. A pending result
          -- with twice the strongest indexed local evidence gets twice the
          -- top window score. Indexed matches retain their BM25 ordering.
          WHEN matched OR exact THEN partial_relevance * coalesce(best_window / nullif(best_local,0),1)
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
