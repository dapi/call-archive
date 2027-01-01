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
from .terms import SOURCE_TOKEN, crossing_token, normalized_terms, passage_terms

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


def passage_index(text, start, end, first):
    """Index complete tokens only. Span coordinates are relative to the passage."""
    left = start
    if first and first.start() < start < first.end():
        left = min(end, first.end())
    right = crossing_token(text, left, end)
    stop = right.start() if right else end
    # PostgreSQL word boundaries also join adjacent letters, digits and
    # underscores. A raw cut at Park|2 must not turn Park into an exact hit.
    if (
        left == start
        and start
        and first
        and first.start() == start
        and re.match(r"\w", text[start - 1])
    ):
        left = min(end, first.end())
    if stop == end and end < len(text) and re.match(r"\w", text[end]):
        last = SOURCE_TOKEN.match(text[start:end][::-1])
        if last:
            stop -= last.end()
    stop = max(left, stop)
    return passage_terms(text[left:stop]), Range(left - start, stop - start)


def old_passage_index(row):
    text = row["before"] + row["passage"] + row["after"]
    start = len(row["before"])
    first = next((t for t in SOURCE_TOKEN.finditer(text) if t.end() > start), None)
    return passage_index(text, start, start + len(row["passage"]), first)


def needs_full_context(row):
    return len(row["before"]) == 200 and not any(c.isspace() for c in row["before"])


def indexed_segments(text):
    # Advance once over the source. Looking back from every left edge can
    # mis-pair decimals in 1,2,3,4 and is quadratic for long runs of digits.
    tokens = SOURCE_TOKEN.finditer(text)
    first = next(tokens, None)
    for part in segments(text):
        start, _, _, passage = part
        while first and first.end() <= start:
            first = next(tokens, None)
        yield *part, *passage_index(text, start, start + len(passage), first)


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
            elif token := crossing_token(text, start, end):
                if token.start() > start:
                    end = token.start()
                else:
                    # Do not index fragments of a single oversized token.
                    end = SOURCE_TOKEN.match(text, start).end()
                    yield start, end - start, 0, Jsonb({})
                    start = end
                    continue
        terms = Counter(normalized_terms(text[start:end]))
        yield start, end - start, sum(terms.values()), Jsonb(terms)
        start = end


# substr() is one-based. Continuous numeric runs may require the full source
# to preserve token pairing; ordinary prose stays within the overlap. Two
# following characters cover ".5".
MISSING_TERMS = """SELECT k.id,k.artifact_id,k.offset_chars,k.passage,
    substr(a.content,k.offset_chars-199,200) AS before,
    substr(a.content,k.offset_chars+length(k.passage)+1,2) AS after
    FROM chunks k JOIN artifacts a ON a.id=k.artifact_id
    JOIN calls c ON c.id=a.call_id
    WHERE (k.match_version<2 OR k.match_span IS NULL OR k.match_terms IS NULL)"""


def backfill_passage_terms(db):
    batch = db.execute(
        MISSING_TERMS + " ORDER BY k.id LIMIT 128 FOR UPDATE OF k SKIP LOCKED"
    ).fetchall()
    if batch:
        artifact_ids = list({row["artifact_id"] for row in batch if needs_full_context(row)})
        indexes = {}
        if artifact_ids:
            rows = db.execute(
                "SELECT id,content FROM artifacts WHERE id=ANY(%s)", (artifact_ids,)
            ).fetchall()
            indexes = {
                row["id"]: {part[0]: part[4:] for part in indexed_segments(row["content"])}
                for row in rows
            }
        updates = []
        for row in batch:
            index = indexes.get(row["artifact_id"], {}).get(row["offset_chars"])
            terms, span = index if index is not None else old_passage_index(row)
            updates.append((terms, span, row["id"]))
        with db.cursor() as cur:
            cur.executemany(
                "UPDATE chunks SET match_terms=%s,match_span=%s,match_version=3 WHERE id=%s",
                updates,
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


def quoted_phrase(query):
    value = query.strip()
    if len(value) < 3 or (value[0], value[-1]) not in {('"', '"'), ('«', '»'), ('“', '”')}:
        return None
    phrase = value[1:-1].strip()
    # Only a single quoted phrase opts in, not e.g. two quoted operands.
    return phrase if phrase and not any(ch in phrase for ch in '"«»“”') else None


def exact_pattern(query, *, flexible_space=False):
    # A literal phrase ending in Park must not get the exact bonus for Parks.
    start = r"\m" if query[0].isalnum() else ""
    end = r"\M" if query[-1].isalnum() else ""
    if query[0].isdigit():
        start += r"(?<![[:digit:]][.,，．])"
    if query[-1].isdigit():
        end += r"(?![.,，．][[:digit:]])"
    literal = (
        '[[:space:]]+'.join(map(re.escape, query.lower().split()))
        if flexible_space else re.escape(query.lower())
    )
    return start + literal + end


def legacy_matches(db, params):
    """Use the import normalizer until the background worker reaches these rows."""
    # Skip the server-side cursor and its joins once the migration is complete.
    if not db.execute(
        "SELECT 1 FROM chunks WHERE match_version<2 OR match_span IS NULL OR match_terms IS NULL LIMIT 1",
        {},
    ).fetchone():
        return Jsonb({})
    wanted = set(params["terms"])
    literal = params["q"].lower()
    matches = {}
    # Old arrays may contain extra edge tokens, so use them only as a prefilter.
    # Without an array, matching windows can rule out unrelated recordings.
    # Exact phrases (including stop words) and pending windows need a separate path.
    indexes = {}
    with db.cursor(name="legacy_matches") as cur:
        cur.execute(
            MISSING_TERMS.replace(
                "SELECT k.id,k.passage,",
                "SELECT k.id,k.passage,CASE WHEN %(quoted)s AND "
                "strpos(lower(k.passage),lower(%(anchor)s))>0 "
                "THEN lower(k.passage) ~ %(pattern)s ELSE false END AS quoted_hit,",
                1,
            )
            + " AND "
            + FILTERS
            + """
            AND (%(all)s OR c.preferred=a.id)
            AND (k.match_terms && %(terms)s::text[]
                OR CASE WHEN strpos(lower(k.passage),lower(%(anchor)s))=0 THEN false
                        WHEN %(quoted)s THEN lower(k.passage) ~ %(pattern)s ELSE true END
                OR ((k.match_version<2 OR k.match_terms IS NULL) AND (
                    NOT EXISTS (SELECT 1 FROM term_windows w WHERE w.artifact_id=k.artifact_id)
                    OR EXISTS (SELECT 1 FROM term_windows w WHERE w.artifact_id=k.artifact_id
                               AND w.frequencies ?| %(terms)s::text[]))))""",
            params,
        )
        for row in cur:
            passage = row["passage"]
            index = None
            if needs_full_context(row):
                artifact_id = row["artifact_id"]
                if artifact_id not in indexes:
                    content = db.execute(
                        "SELECT content FROM artifacts WHERE id=%s", (artifact_id,)
                    ).fetchone()["content"]
                    indexes[artifact_id] = {
                        part[0]: part[4:] for part in indexed_segments(content)
                    }
                index = indexes[artifact_id].get(row["offset_chars"])
            terms, span = index if index is not None else old_passage_index(row)
            hits = wanted.intersection(terms)
            if hits or row["quoted_hit"] or literal in passage[span.lower : span.upper].lower():
                matches[row["id"]] = [span.lower, span.upper, sorted(hits)]
    return Jsonb(matches)


def search(db, user, req):
    phrase = quoted_phrase(req.query)
    query = phrase if phrase is not None else req.query
    vector = None
    if os.getenv("JINA_URL"):
        try:
            vector = embed([query], "query")[0]
        except (ValueError, TypeError, KeyError, httpx.HTTPError):
            pass
    terms = list(dict.fromkeys(normalized_terms(query)))[:40]
    words = SOURCE_TOKEN.findall(query)
    params = filters(user, req) | {
        "q": query,
        # Every whitespace-flexible match contains each literal operand.
        # Reject the bulk of passages with a cheap substring check before regex.
        "anchor": max(query.split(), key=len) if phrase is not None else query,
        "quoted": phrase is not None,
        "vector": vector,
        "model": MODEL,
        "all": req.all_versions,
        "terms": terms,
        "pattern": exact_pattern(query, flexible_space=phrase is not None),
        "first_terms": normalized_terms(words[0]) if words else [],
        "last_terms": normalized_terms(words[-1]) if words else [],
    }
    params["legacy"] = legacy_matches(db, params)
    rows = db.execute(
        """WITH eligible AS MATERIALIZED (
        SELECT c.id AS call_id,k.id,k.artifact_id AS version,k.offset_chars,
            k.offset_chars+length(k.passage) AS end_chars,bounds.span,
            -- A phrase that only looks complete at a cut must lose ties to
            -- an overlapping passage showing the actual word.
            CASE WHEN %(quoted)s THEN CASE
                     WHEN strpos(lower(k.passage),lower(%(anchor)s))=0 THEN 0
                     WHEN lower(substr(k.passage,1+lower(bounds.span),upper(bounds.span)-lower(bounds.span)))
                          ~ %(pattern)s THEN 1
                     WHEN lower(k.passage) ~ %(pattern)s THEN
                         CASE WHEN lower(bounds.span)>0 AND starts_with(lower(k.passage),lower(%(q)s))
                              THEN -1 ELSE -2 END
                     ELSE 0 END
                 WHEN strpos(lower(k.passage),lower(%(q)s))>0 THEN
                CASE WHEN strpos(lower(substr(k.passage,1+lower(bounds.span),upper(bounds.span)-lower(bounds.span))),lower(%(q)s))>0
                          AND lower(substr(k.passage,greatest(lower(bounds.span)-1,1),
                              upper(bounds.span)-lower(bounds.span)
                              + least(lower(bounds.span),2)
                              + least(length(k.passage)-upper(bounds.span),2)))
                          ~ %(pattern)s THEN 1
                     WHEN upper(bounds.span)<length(k.passage)
                          AND right(lower(substr(k.passage,1+lower(bounds.span),upper(bounds.span)-lower(bounds.span))),length(%(q)s))=lower(%(q)s)
                         THEN -3
                     WHEN lower(k.passage) ~ %(pattern)s THEN
                         CASE WHEN lower(bounds.span)>0 AND starts_with(lower(k.passage),lower(%(q)s))
                              THEN -1 ELSE -2 END
                     ELSE 0 END
                ELSE 0 END AS phrase,
            CASE WHEN k.match_version<2 OR k.match_terms IS NULL OR k.match_span IS NULL THEN ARRAY(
                SELECT jsonb_array_elements_text(legacy.hit->2))
              ELSE ARRAY(
                SELECT t FROM unnest(%(terms)s::text[]) t
                WHERE strpos(packed.terms,chr(1)||t||chr(1))>0)
            END AS local_hits,
            -- Cosine distance is NaN for a zero vector. PostgreSQL sorts NaN
            -- above finite scores, so treat it like a missing embedding.
            CASE WHEN %(vector)s::vector IS NOT NULL AND k.model=%(model)s
              THEN greatest(0,1-nullif(k.embedding <=> %(vector)s::vector,'NaN'::float))
              ELSE 0 END AS similarity
        FROM calls c JOIN artifacts a ON c.id=a.call_id
        JOIN chunks k ON a.id=k.artifact_id
        -- Normalized terms never contain U+0001. Delimit both ends to compare
        -- whole terms without repeatedly unpacking or walking a TOASTed array.
        CROSS JOIN LATERAL (SELECT chr(1)||array_to_string(k.match_terms,chr(1))||chr(1)
            AS terms OFFSET 0) packed
        CROSS JOIN LATERAL (SELECT %(legacy)s::jsonb->(k.id::text) AS hit) legacy
        CROSS JOIN LATERAL (SELECT CASE WHEN k.match_version>=2 AND k.match_span IS NOT NULL THEN k.match_span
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
        -- Unpack JSONB once per matching window, before the per-term lookups.
        SELECT w.artifact_id,w.offset_chars,w.length_chars,w.length_terms,
           w.frequencies || '{}'::jsonb AS freq
        FROM term_windows w JOIN corpus t ON t.version=w.artifact_id
        WHERE w.frequencies ?| %(terms)s::text[]
    ), occurrences AS MATERIALIZED (
        SELECT m.artifact_id,m.offset_chars,m.length_chars,m.length_terms,t.term,
           t.tf::float AS tf
        FROM matches m CROSS JOIN LATERAL (
          SELECT term, f.tf FROM unnest(%(terms)s::text[]) u(term)
          CROSS JOIN LATERAL (SELECT m.freq->>term AS tf OFFSET 0) f
          WHERE f.tf IS NOT NULL OFFSET 0
        ) t
    ), counts AS (
        SELECT *, count(*) OVER (PARTITION BY term) AS df FROM occurrences
    ), scores AS (
        SELECT artifact_id,offset_chars,length_chars,
          sum((CASE WHEN left(term,8)='literal:' THEN .2 WHEN left(term,7)='prefix:' THEN .35 ELSE 1 END) *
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
        SELECT id,sum((CASE WHEN left(term,8)='literal:' THEN .2 WHEN left(term,7)='prefix:' THEN .35 ELSE 1 END) *
            ln(1+(SELECT count(*) FROM eligible)::float/frequency)) AS relevance
        FROM hits GROUP BY id
    ), signals AS MATERIALIZED (
        SELECT e.call_id,e.id,e.span,w.artifact_id,w.relevance AS window_relevance,
            p.relevance AS partial_relevance,e.phrase=1 AS exact,e.phrase<0 AS cut_phrase,
            e.phrase=-3 AS identifier_cut,
            w.artifact_id IS NOT NULL OR (p.id IS NOT NULL AND NOT EXISTS (
              SELECT 1 FROM term_windows tw WHERE tw.artifact_id=e.version)) AS matched,
            e.similarity
        FROM eligible e LEFT JOIN partial p ON p.id=e.id
        LEFT JOIN windows_best w ON e.version=w.artifact_id AND
          e.offset_chars < w.offset_chars+w.length_chars AND
          e.end_chars>w.offset_chars
        -- The incomplete token is absent from local_hits. A hit for that
        -- token therefore comes from another occurrence in this passage.
        WHERE e.phrase>=0 OR e.local_hits && CASE WHEN e.phrase=-1
            THEN %(first_terms)s::text[] ELSE %(last_terms)s::text[] END
    ), candidates AS (
        SELECT *,max(partial_relevance) OVER (PARTITION BY artifact_id) AS peak,
          max(window_relevance) OVER () AS best_window,
          max(partial_relevance) FILTER (WHERE window_relevance IS NOT NULL) OVER () AS best_local
        FROM signals WHERE matched OR exact OR similarity>0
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
        SELECT DISTINCT ON (call_id) call_id,id,CASE WHEN cut_phrase THEN span END AS trim_span,
          (%(quoted)s AND exact) AS quoted_hit,
          (CASE WHEN exact THEN 1 ELSE 0 END)
            +coalesce(0.8*lexical/nullif(max(lexical) OVER (),0),0)+0.2*similarity AS score
        FROM weighted ORDER BY call_id,exact DESC,score DESC,identifier_cut,partial_relevance DESC NULLS LAST,id
    ), page AS MATERIALIZED (
        SELECT * FROM best ORDER BY quoted_hit DESC,score DESC,call_id LIMIT %(limit)s OFFSET %(skip)s
    )
    SELECT c.id AS call_id,c.source_key AS key,
      coalesce(c.edits->>'title',c.original->>'title') AS title,c.recorded_at,
      k.artifact_id AS version,a.name,a.sha256,k.start_line,k.end_line,k.offset_chars,k.passage,p.score,
      k.citation_v2,p.trim_span,
      CASE WHEN NOT k.citation_v2 THEN a.content END AS legacy_content
    FROM page p JOIN calls c ON c.id=p.call_id JOIN chunks k ON k.id=p.id
    JOIN artifacts a ON a.id=k.artifact_id ORDER BY p.quoted_hit DESC,p.score DESC,p.call_id""",
        params,
    ).fetchall()
    for row in rows:
        content = row.pop("legacy_content")
        if span := row.pop("trim_span"):
            # Keep the real match, but do not display the misleading clipped
            # token. Trimmed characters contain no line breaks.
            row["offset_chars"] += span.lower
            passage = row["passage"]
            row["passage"] = passage[span.lower : span.upper]
            row["end_line"] -= len(passage.splitlines()) - len(row["passage"].splitlines())
        if not row.pop("citation_v2"):
            # Legacy chunks are resolved lazily without rebuilding any index.
            start = row["offset_chars"]
            row["start_line"], row["end_line"] = covering_lines(
                line_ends(content), start, start + len(row["passage"])
            )
        first, last = row["start_line"], row["end_line"]
        row["uri"] = f"archive://{row['call_id']}/{row['version']}#v2:L{first}-L{last}"
    return {"results": rows, "mode": "hybrid" if vector else "lexical"}
