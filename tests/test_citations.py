import pytest

from archive import search
from archive.api import app


def ingest(clients, text, operation_id="citation"):
    return (
        clients(
            0,
            "import_call",
            authority="synthetic",
            native_id="citation",
            operation_id=operation_id,
            projects=["a"],
            preferred="raw.txt",
            artifacts=[{"role": "transcript", "name": "raw.txt", "text": text}],
        )
        .raise_for_status()
        .json()["call_id"]
    )


def hit_for(clients, query):
    (hit,) = clients(1, "search_calls", query=query).raise_for_status().json()["results"]
    return hit


def read(clients, key, **kwargs):
    return clients(1, "read_transcript", key=key, **kwargs).raise_for_status().json()


@pytest.mark.parametrize("sep", ["\n", "\r\n", "\r", "\x85", "\u2028", "\u2029"])
def test_search_citation_and_preexisting_urls(clients, monkeypatch, sep):
    text = f"First{sep}Citation marker{sep}Last"
    call = ingest(clients, text)
    hit = hit_for(clients, "Citation marker")
    version = hit["version"]
    original = f"original/{call}/{version}"
    assert clients(1, original).content == text.encode()
    assert hit["passage"] == text
    assert (hit["start_line"], hit["end_line"]) == (1, 3)
    assert hit["uri"] == f"archive://{call}/{version}#v2:L1-L3"
    # Exact URL that the original search implementation would have issued.
    last = 3 if "\n" in sep else 1
    issued = f"archive://{call}/{version}#L1-L{last}"
    for uri in (hit["uri"], issued):
        assert read(clients, uri)["text"] == text
        assert clients(2, "read_transcript", key=uri).status_code == 404
    assert read(clients, call, version=version, start_line=2, end_line=2)["text"] == (
        "Citation marker" + sep
    )
    monkeypatch.setenv("LEGACY_SOURCE_PREFIX", "repo://example/sources/")
    for prefix in ("legacy://sources/", "repo://example/sources/"):
        assert read(clients, f"{prefix}synthetic/citation/raw.txt#L2")["text"] == (
            "Citation marker" + sep
        )


@pytest.mark.parametrize("tail", ["\n\n", "\r\n\n", "\n\n\n"])
def test_preexisting_search_url_keeps_trailing_lf(clients, tail):
    text = "marker" + tail + "next line"
    call = ingest(clients, text)
    hit = hit_for(clients, "marker")
    uri = f"archive://{call}/{hit['version']}#L1-L1"
    assert read(clients, uri, length=6)["next_offset"] == 6
    assert read(clients, uri, offset=6)["text"] == tail
    assert read(clients, call, end_line=1)["text"] == "marker" + tail.split("\n")[0] + "\n"


def test_search_uses_stored_coordinates_for_new_chunks(clients, monkeypatch):
    ingest(clients, "Start\r\nStored marker\u2028End")

    def unexpected_parse(_):
        pytest.fail("search parsed the full text of a chunk with stored v2 coordinates")

    monkeypatch.setattr(search, "line_ends", unexpected_parse)
    hit = hit_for(clients, "Stored marker")
    assert (hit["start_line"], hit["end_line"]) == (1, 3)
    assert "legacy_content" not in hit and "citation_v2" not in hit
    assert read(clients, hit["uri"])["text"] == hit["passage"]


def test_citations_at_chunk_boundaries_and_after_reindex(clients):
    # First chunk ends at the last LF within its budget, on a blank line.
    # The overlapping second chunk starts inside a line and ends inside another.
    text = "Вступление 🎙\r\n" + "earlymarker " + "a" * 2360 + "\r\n\n" + "b" * 1100
    text += " latemarker\u2028" + "c" * 1700 + "\r\nFinal"
    call = ingest(clients, text)
    version = hit_for(clients, "earlymarker")["version"]
    original = f"original/{call}/{version}"

    def check():
        hits = [hit_for(clients, query) for query in ("earlymarker", "latemarker")]
        early, late = hits
        assert (early["start_line"], early["end_line"]) == (1, 3)
        assert early["passage"].endswith("\r\n\n")
        assert 0 < late["offset_chars"] < len(early["passage"])
        # End falls strictly inside the last long line, before its terminator.
        assert late["passage"].endswith("c")
        assert (late["start_line"], late["end_line"]) == (2, 5)
        for hit in hits:
            start = hit["offset_chars"]
            assert text[start : start + len(hit["passage"])] == hit["passage"]
            quote = read(clients, hit["uri"])
            assert quote["version"] == version
            assert hit["passage"] in quote["text"]
            assert (
                quote["text"]
                == read(
                    clients,
                    call,
                    version=version,
                    start_line=hit["start_line"],
                    end_line=hit["end_line"],
                )["text"]
            )
        return [hit["uri"] for hit in hits]

    # Simulate line metadata left by the former splitter on an existing index.
    with app.state.pool.connection() as db:
        db.execute(
            "UPDATE chunks SET start_line=CASE WHEN offset_chars=0 THEN 1 ELSE 2 END, "
            "end_line=CASE WHEN offset_chars=0 THEN 2 ELSE 4 END, citation_v2=false "
            "WHERE artifact_id=%s",
            (version,),
        )
    issued = check()
    old_early = f"archive://{call}/{version}#L1-L2"
    old_late = f"archive://{call}/{version}#L2-L4"
    assert read(clients, old_early)["text"] == hit_for(clients, "earlymarker")["passage"]
    old_quote = read(clients, old_late)
    assert hit_for(clients, "latemarker")["passage"] in old_quote["text"]
    with app.state.pool.connection() as db:
        db.execute("DELETE FROM chunks WHERE artifact_id=%s", (version,))
        with db.cursor() as cur:
            cur.executemany(
                "INSERT INTO chunks(artifact_id,offset_chars,start_line,end_line,passage,citation_v2) "
                "VALUES (%s,%s,%s,%s,%s,true)",
                [(version, *part) for part in search.segments(text)],
            )
        db.execute("DELETE FROM term_windows WHERE artifact_id=%s", (version,))
        assert search.index_terms(db) == 1
    assert check() == issued
    assert read(clients, old_early)["text"] == hit_for(clients, "earlymarker")["passage"]
    assert read(clients, old_late) == old_quote
    assert clients(1, original).content == text.encode()


def test_chunk_ending_between_cr_and_lf(clients):
    text = "boundarymarker " + "x" * (2599 - len("boundarymarker ")) + "\r\nLast"
    ingest(clients, text)
    hit = hit_for(clients, "boundarymarker")
    assert hit["passage"] == text[:2600]
    assert hit["passage"].endswith("\r")
    assert (hit["start_line"], hit["end_line"]) == (1, 1)
    assert read(clients, hit["uri"])["text"] == text[:2601]


def test_citation_stays_on_original_version_after_preferred_changes(clients):
    # With no LF, both URI formats number the matching passage differently.
    # Force the matched line range to be read in pages as well.
    text = "Start\r" + "x " * 33_000 + "versionmarker\u2028Last"
    call = ingest(clients, text)
    hit = hit_for(clients, "versionmarker")
    version = hit["version"]
    assert hit["start_line"] > 1

    replacement = "Replacement with versionmarker"
    assert ingest(clients, replacement, operation_id="citation-v2") == call
    assert hit_for(clients, "versionmarker")["version"] != version
    assert read(clients, call)["text"] == replacement

    legacy = f"archive://{call}/{version}#L1-L1"
    for uri in (hit["uri"], legacy):
        first = read(clients, uri)
        assert first["next_offset"] == 64_000
        second = read(clients, uri, offset=first["next_offset"])
        assert first["version"] == second["version"] == version
        assert second["next_offset"] is None
        assert hit["passage"] in first["text"] + second["text"]
    assert clients(1, f"original/{call}/{version}").content == text.encode()
