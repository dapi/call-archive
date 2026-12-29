import httpx
import pytest

from archive import search
from archive.api import app
from archive.models import Search
from scripts.benchmark_search import CASES, USER, VECTORS, load


@pytest.fixture()
def corpus(clients):
    # The shared fixture truncates actual test data on entry; never use a non-test database.
    # load() uses deterministic IDs so tests can check the selected passage separately.
    with app.state.pool.connection() as db:
        load(db, 30)
    return clients


@pytest.mark.parametrize("mode", ["lexical", "hybrid", "unavailable", "empty"])
def test_synthetic_retrieval(corpus, monkeypatch, mode):
    if mode != "lexical":
        monkeypatch.setenv("JINA_URL", "mock")
    if mode == "unavailable":

        def unavailable(*args):
            raise httpx.ConnectError("synthetic embedding service down")

        monkeypatch.setattr(search, "embed", unavailable)
    with app.state.pool.connection() as db:
        if mode == "empty":
            db.execute("UPDATE chunks SET embedding=NULL")
        for case in CASES:
            if mode in {"hybrid", "empty"}:
                monkeypatch.setattr(search, "embed", lambda *_, axis=case.axis: [VECTORS[axis]])
            req = Search(query=case.query, project="demo", limit=5)
            result = search.search(db, USER, req)
            hybrid = mode == "hybrid"
            assert result["mode"] == ("hybrid" if hybrid or mode == "empty" else "lexical")
            by_key = {row["key"]: row for row in result["results"]}
            assert not {"wrong-project", "wrong-access"} & by_key.keys()
            assert len(by_key) == len(result["results"])
            if case.category == "paraphrase" and not hybrid:
                assert not by_key
                continue
            assert case.relevant.keys() <= by_key.keys()
            for key, marker in case.relevant.items():
                if case.category != "mixed" or hybrid:
                    assert marker in by_key[key]["passage"], case.query
            if case.category == "cross-passage" and hybrid:
                assert by_key["route"]["score"] == pytest.approx(1.0 if hybrid else 0.8)
                # The route-decoy's best semantic passage is outside the matching lexical
                # window, so it cannot increase the score of the returned lexical passage.
                assert by_key["route-decoy"]["offset_chars"] == 0
                with monkeypatch.context() as patch:
                    patch.delenv("JINA_URL")
                    lexical = search.search(db, USER, req)
                decoy = next(row for row in lexical["results"] if row["key"] == "route-decoy")
                assert by_key["route-decoy"]["score"] == pytest.approx(decoy["score"])
