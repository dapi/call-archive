CREATE TABLE IF NOT EXISTS meetings (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid()
);
CREATE TABLE IF NOT EXISTS calls (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    meeting_id uuid NOT NULL REFERENCES meetings,
    authority text NOT NULL,
    scope text NOT NULL,
    native_id text NOT NULL,
    source_key text NOT NULL UNIQUE,
    recorded_at timestamptz,
    original jsonb NOT NULL,
    projects text[] NOT NULL DEFAULT '{}',
    edits jsonb NOT NULL DEFAULT '{}',
    revision integer NOT NULL DEFAULT 1,
    preferred uuid,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(authority, scope, native_id)
);
CREATE INDEX IF NOT EXISTS calls_by_date ON calls(recorded_at DESC NULLS LAST, id);
ALTER TABLE calls ADD COLUMN IF NOT EXISTS derived jsonb NOT NULL DEFAULT '{}';
CREATE INDEX IF NOT EXISTS calls_by_project ON calls USING gin(projects);

CREATE TABLE IF NOT EXISTS media_uploads (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    actor text NOT NULL,
    sha256 text NOT NULL,
    size bigint NOT NULL CHECK (size > 0),
    locator jsonb NOT NULL,
    UNIQUE(actor,sha256,size)
);
CREATE TABLE IF NOT EXISTS artifacts (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    call_id uuid NOT NULL REFERENCES calls,
    role text NOT NULL,
    name text NOT NULL,
    sha256 text NOT NULL,
    size bigint NOT NULL CHECK (size >= 0),
    mime text NOT NULL,
    body bytea,
    content text,
    locator jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((body IS NULL) <> (locator IS NULL)),
    CHECK (body IS NULL OR (octet_length(body)=size AND encode(sha256(body),'hex')=sha256)),
    UNIQUE(call_id,role,name,sha256)
);
CREATE TABLE IF NOT EXISTS chunks (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    artifact_id uuid NOT NULL REFERENCES artifacts,
    offset_chars integer NOT NULL,
    start_line integer NOT NULL,
    end_line integer NOT NULL,
    passage text NOT NULL,
    lexemes tsvector GENERATED ALWAYS AS (to_tsvector('russian', passage)) STORED,
    embedding vector(1024),
    model text,
    indexed_at timestamptz,
    UNIQUE(artifact_id,offset_chars)
);
-- Existing chunks can have LF-only coordinates; only new writes opt in.
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS citation_v2 boolean NOT NULL DEFAULT false;
-- NULL marks chunks written before per-passage normalization was introduced.
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS match_terms text[];
-- Zero-based portion containing complete words. Older term arrays can include cut words.
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS match_span int4range;
CREATE INDEX IF NOT EXISTS chunks_fts ON chunks USING gin(lexemes);
CREATE INDEX IF NOT EXISTS chunks_unindexed ON chunks(id) WHERE embedding IS NULL;
CREATE TABLE IF NOT EXISTS term_windows (
    artifact_id uuid NOT NULL REFERENCES artifacts,
    offset_chars integer NOT NULL,
    length_chars integer NOT NULL,
    length_terms integer NOT NULL,
    frequencies jsonb NOT NULL,
    PRIMARY KEY (artifact_id,offset_chars)
);
CREATE INDEX IF NOT EXISTS term_windows_lookup ON term_windows USING gin(frequencies);
-- v2 keeps literal spellings and treats decimal numbers as single tokens.
-- Existing passages remain readable while the bounded worker refreshes them.
-- Old windows may have moved the cut *after* the decimal point, even at
-- lengths below 6000. Invalidate the derived windows of such versions once.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_attribute
                   WHERE attrelid='chunks'::regclass AND attname='match_version' AND NOT attisdropped) THEN
        ALTER TABLE chunks ADD COLUMN match_version smallint NOT NULL DEFAULT 1;
        DELETE FROM term_windows WHERE artifact_id IN (
            SELECT w.artifact_id FROM term_windows w JOIN artifacts a ON a.id=w.artifact_id
            WHERE w.offset_chars>0
              AND substr(a.content,w.offset_chars-1,4) ~ '[[:digit:]][.,，．][[:digit:]]'
        );
    END IF;
END $$;
-- v3 repairs continuous numeric runs already migrated with truncated context.
UPDATE chunks k SET match_version=1 FROM artifacts a
WHERE a.id=k.artifact_id AND k.match_version=2 AND k.offset_chars>=200
  AND substr(a.content,k.offset_chars-199,200) !~ '[[:space:]]';
CREATE INDEX IF NOT EXISTS chunks_pending_tokens ON chunks(id)
    WHERE match_version<2 OR match_span IS NULL OR match_terms IS NULL;
-- Older BM25 windows could cut words at 6000 characters. Invalidate only
-- affected derived indexes as a unit so search uses passage terms until the
-- worker rebuilds them. Whole-word windows never satisfy this condition.
DELETE FROM term_windows WHERE artifact_id IN (
    SELECT w.artifact_id FROM term_windows w JOIN artifacts a ON a.id=w.artifact_id
    WHERE w.length_chars=6000
      AND substr(a.content,w.offset_chars+w.length_chars,2) ~ '^([[:alpha:]]{2}|[[:digit:]]{2})$'
);
CREATE TABLE IF NOT EXISTS snapshots (
    digest text PRIMARY KEY,
    profile text NOT NULL,
    projects jsonb NOT NULL,
    manifest jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE IF NOT EXISTS legacy_paths (
    path text NOT NULL,
    artifact_id uuid NOT NULL REFERENCES artifacts,
    snapshot text NOT NULL REFERENCES snapshots,
    PRIMARY KEY (path,artifact_id,snapshot)
);
CREATE TABLE IF NOT EXISTS changes (
    call_id uuid NOT NULL REFERENCES calls,
    revision integer NOT NULL,
    actor text NOT NULL,
    change jsonb NOT NULL,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (call_id,revision)
);
CREATE TABLE IF NOT EXISTS operations (
    actor text NOT NULL,
    operation_id text NOT NULL,
    fingerprint text NOT NULL,
    call_id uuid REFERENCES calls,
    result jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(actor,operation_id)
);
CREATE TABLE IF NOT EXISTS asr_jobs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    media_id uuid NOT NULL REFERENCES artifacts,
    actor text NOT NULL,
    state text NOT NULL DEFAULT 'pending',
    attempts integer NOT NULL DEFAULT 0,
    retry_at timestamptz NOT NULL DEFAULT now(),
    lease uuid,
    created_at timestamptz NOT NULL DEFAULT now()
);
