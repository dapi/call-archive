import itertools
import json
import random
from collections import Counter
from pathlib import Path

import httpx
import pytest

from archive import search, store
from archive.api import app
from archive.models import Filters, Search
from scripts.benchmark_search import CASES, GOLD, USER, VECTORS, load, quality, vector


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
            if hybrid:
                top = result["results"][0]
                assert top["key"] in case.relevant
                assert case.relevant[top["key"]] in top["passage"], case.query
            for key, marker in case.relevant.items():
                if case.category != "mixed" or hybrid:
                    assert marker in by_key[key]["passage"], case.query
            if case.category == "cross-passage" and hybrid:
                assert by_key["route"]["score"] == pytest.approx(1.0)
                # The route-decoy's best semantic passage is outside the matching lexical
                # window, so it cannot increase the score of the returned lexical passage.
                assert by_key["route-decoy"]["offset_chars"] == 0
                with monkeypatch.context() as patch:
                    patch.delenv("JINA_URL")
                    lexical = search.search(db, USER, req)
                decoy = next(row for row in lexical["results"] if row["key"] == "route-decoy")
                assert by_key["route-decoy"]["score"] == pytest.approx(decoy["score"])


@pytest.mark.parametrize("neighbor,answer", [(0.01, None), (0.21, 0.20)])
def test_neighbor_cannot_borrow_the_answer_lexical_score(corpus, monkeypatch, neighbor, answer):
    monkeypatch.setenv("JINA_URL", "mock")
    monkeypatch.setattr(search, "embed", lambda *_: [VECTORS[2]])
    with app.state.pool.connection() as db:
        db.execute(
            """UPDATE chunks k SET embedding=CASE WHEN k.offset_chars=0
                THEN %s::vector ELSE %s::vector END
               FROM calls c WHERE c.preferred=k.artifact_id AND c.source_key='packing'""",
            (vector(2, neighbor), vector(2, answer) if answer is not None else None),
        )
        req = Search(query="проверка упаковки", project="demo")
        row = search.search(db, USER, req)["results"][0]
        assert row["key"] == "packing"
        assert "проверили упаковку" in row["passage"]
        assert row["score"] == pytest.approx(0.8 + 0.2 * (answer or 0))


def test_prefix_match_is_local_to_the_answer(corpus, monkeypatch):
    # Only the normalized prefix "упако" matches "упаковку".
    with app.state.pool.connection() as db:
        req = Search(query="упаковочный", project="demo")
        for hybrid in (False, True):
            if hybrid:
                monkeypatch.setenv("JINA_URL", "mock")
                monkeypatch.setattr(search, "embed", lambda *_: [VECTORS[2]])
            rows = search.search(db, USER, req)["results"]
            row = next(r for r in rows if r["key"] == "packing")
            assert "проверили упаковку" in row["passage"]
            assert row["score"] > 0.2


@pytest.mark.parametrize("indexed", [False, True])
def test_transliterated_name_locates_second_passage(corpus, indexed):
    with app.state.pool.connection() as db:
        if not indexed:
            db.execute("DELETE FROM term_windows")
        for query in ("Anton Shchukin", "Антона Щукина"):
            req = Search(query=query, project="demo")
            row = search.search(db, USER, req)["results"][0]
            assert row["key"] == "contact"
            assert row["offset_chars"] > 0
            assert "Антон Щукин" in row["passage"]


@pytest.mark.parametrize("hybrid", [False, True])
@pytest.mark.parametrize("name", ["Anton Shchukin", "Anton Schukin"])
def test_cyrillic_query_locates_latin_name(clients, monkeypatch, hybrid, name):
    monkeypatch.setitem(
        GOLD,
        "contact",
        [("Антон Петров отменил запись.", VECTORS[0]), (f"Встречу назначил {name}.", VECTORS[3])],
    )
    if hybrid:
        monkeypatch.setenv("JINA_URL", "mock")
        monkeypatch.setattr(search, "embed", lambda *_: [VECTORS[3]])
    with app.state.pool.connection() as db:
        load(db, 30)
        db.execute(
            "DELETE FROM term_windows WHERE artifact_id=(SELECT preferred FROM calls WHERE source_key='contact')"
        )
        for indexed in (False, True):
            if indexed:
                search.index_terms(db)
            for query in ("Антон Щукин", "Антона Щукина"):
                req = Search(query=query, project="demo")
                hit = search.search(db, USER, req)["results"][0]
                assert hit["key"] == "contact"
                assert name in hit["passage"]
                assert hit["score"] == pytest.approx(1 if hybrid else 0.8)


@pytest.mark.parametrize("hybrid", [False, True])
@pytest.mark.parametrize(
    "query,answer,decoy",
    [
        (
            "ветеринара",
            "Кота отвезли в ветеринарную клинику.",
            "Поднялся ветер. Сильный ветер повалил дерево.",
        ),
        (
            "парадоксу",
            "Вывод оказался парадоксальным.",
            "Парад перенесли. Следующий парад будет в мае.",
        ),
    ],
)
def test_five_letter_stem_is_not_a_prefix(clients, monkeypatch, hybrid, query, answer, decoy):
    monkeypatch.setitem(GOLD, "packing", [(answer, vector(2, 0.20)), (decoy, vector(2, 0.19))])
    monkeypatch.setitem(GOLD, "seal", [(decoy, VECTORS[0])])
    if hybrid:
        monkeypatch.setenv("JINA_URL", "mock")
        monkeypatch.setattr(search, "embed", lambda *_: [VECTORS[2]])
    with app.state.pool.connection() as db:
        load(db, 30)
        req = Search(query=query, project="demo")
        for indexed in (False, True):
            if indexed:
                search.index_terms(db)
            rows = search.search(db, USER, req)["results"]
            assert [r["key"] for r in rows] == ["packing"]
            assert answer in rows[0]["passage"]


def test_prefix_preserves_a_longer_match_in_the_same_passage(clients, monkeypatch):
    text = "Несмотря на ветер, кота отвезли в ветеринарную клинику."
    monkeypatch.setitem(GOLD, "seal", [(text, VECTORS[0])])
    with app.state.pool.connection() as db:
        load(db, 30)
        for indexed in (False, True):
            if indexed:
                search.index_terms(db)
            req = Search(query="ветеринара", project="demo")
            (hit,) = search.search(db, USER, req)["results"]
            assert text in hit["passage"]


@pytest.mark.parametrize("hybrid", [False, True])
@pytest.mark.parametrize(
    "query,decoy,answer",
    [
        (
            "Антона Щукина",
            "Антон Петров (Anton Petrov) отменил запись.",
            "Встречу назначил Антон Щукин.",
        ),
        (
            "Антона Щукина",
            "Сергей Щукин (Sergey Shchukin, Sergei Schukin) вышел.",
            "Встречу назначил Антон Щукин.",
        ),
        ("Роберта Парка", "Выступил Robert Parks. Robert Parks вышел.", "Пришёл Robert Park."),
        ("Robert Park", "Выступил Robert Parks.", "Пришёл Robert Park."),
    ],
    ids=["first-name", "surname", "park-cyrillic", "park-latin"],
)
def test_spelling_variants_cannot_outvote_the_full_name(
    clients, monkeypatch, query, decoy, answer, hybrid
):
    monkeypatch.setitem(GOLD, "seal", [(decoy, vector(3, 0.21)), (answer, vector(3, 0.20))])
    monkeypatch.setitem(GOLD, "contact", [("Назначили встречу.", VECTORS[0])])
    if hybrid:
        monkeypatch.setenv("JINA_URL", "mock")
        monkeypatch.setattr(search, "embed", lambda *_: [VECTORS[3]])
    with app.state.pool.connection() as db:
        load(db, 30)
        for indexed in (False, True):
            if indexed:
                search.index_terms(db)
            hit = search.search(db, USER, Search(query=query, project="demo"))["results"][0]
            assert hit["key"] == "seal"
            assert answer in hit["passage"]


@pytest.mark.parametrize("query", ["Парк", "Park"])
def test_park_does_not_match_parks_in_a_different_call(clients, monkeypatch, query):
    monkeypatch.setitem(GOLD, "seal", [("Гость — Joseph Parks.", VECTORS[0])])
    monkeypatch.setitem(GOLD, "copies", [("Гость — Joseph Park.", VECTORS[0])])
    with app.state.pool.connection() as db:
        load(db, 30)
        for indexed in (False, True):
            if indexed:
                search.index_terms(db)
            rows = search.search(db, USER, Search(query=query, project="demo"))["results"]
            assert [r["key"] for r in rows] == ["copies"]


@pytest.mark.parametrize("legacy", [False, True])
def test_transliterated_hits_use_only_visible_versions(clients, monkeypatch, legacy):
    monkeypatch.setitem(GOLD, "contact", [("Anton Shchukin", VECTORS[3])])
    monkeypatch.setitem(GOLD, "seal", [("Anton Schukin", VECTORS[3])])
    with app.state.pool.connection() as db:
        load(db, 30)

        if legacy:
            db.execute("UPDATE chunks SET match_terms=NULL,match_span=NULL")

        def visible(all_versions=False):
            req = Search(query="Щукин", project="demo", all_versions=all_versions)
            return {hit["key"] for hit in search.search(db, USER, req)["results"]}

        assert visible() == {"contact", "seal"}
        db.execute("UPDATE calls SET projects='{demo,private}' WHERE source_key='contact'")
        db.execute("UPDATE calls SET projects='{other}' WHERE source_key='seal'")
        assert visible() == set()
        db.execute("UPDATE calls SET projects='{demo}',preferred=NULL WHERE source_key='seal'")
        assert visible() == set()
        assert visible(all_versions=True) == {"seal"}


def test_import_normalizes_names_once_without_waiting_for_windows(clients, monkeypatch):
    text = "Антон Петров (Anton Petrov) отменил запись. Выступил Robert Parks."
    clients(
        0,
        "import_call",
        authority="synthetic",
        native_id="spelling",
        operation_id="spelling",
        projects=["a"],
        preferred="raw.txt",
        artifacts=[{"role": "transcript", "name": "raw.txt", "text": text}],
    ).raise_for_status()
    with app.state.pool.connection() as db:
        terms = db.execute("SELECT match_terms FROM chunks").fetchone()["match_terms"]
        assert terms.count("stem:антон") == 1
        assert "stem:паркс" in terms and "stem:парк" not in terms
        db.execute("DELETE FROM term_windows")

        def unavailable(*args):
            pytest.fail("search must not re-tokenize passages")

        monkeypatch.setattr(search, "passage_terms", unavailable)
        user = USER.model_copy(update={"projects": ["a"]})
        assert search.search(db, user, Search(query="Парк"))["results"] == []
        assert search.search(db, user, Search(query="Паркс"))["results"]


def test_legacy_terms_backfill_is_bounded_and_preserves_citations(clients, monkeypatch):
    monkeypatch.setitem(
        GOLD, "contact", [("Антон Петров.", VECTORS[0]), ("Anton Shchukin выступил.", VECTORS[3])]
    )
    with app.state.pool.connection() as db:
        load(db, 50)
        db.execute("UPDATE chunks SET match_terms=NULL")
        count = db.execute("SELECT count(*) AS n FROM chunks").fetchone()["n"]
        assert 128 < count < 256
        req = Search(query="зелёный коридор открыт", project="demo")
        before = search.search(db, USER, req)["results"]
        assert before[0]["key"] == "gate"
        assert search.backfill_passage_terms(db) == 128
        assert search.backfill_passage_terms(db) == count - 128
        assert search.backfill_passage_terms(db) == 0
        assert search.search(db, USER, req)["results"] == before
        name = Search(query="Антона Щукина", project="demo")
        assert "Anton Shchukin" in search.search(db, USER, name)["results"][0]["passage"]


def import_text(clients, key, text):
    clients(
        0,
        "import_call",
        authority="synthetic",
        native_id=key,
        operation_id=key,
        projects=["demo"],
        preferred="raw.txt",
        artifacts=[{"role": "transcript", "name": "raw.txt", "text": text}],
    ).raise_for_status()


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize(
    "text,word",
    [
        ("слово " * 431 + "он Robert Parks приехал.", "Parks"),
        ("слово " * 399 + "был: Spark приехал. " + "слово " * 39, "Spark"),
    ],
)
def test_artificial_edges_are_not_word_boundaries(clients, text, word, legacy):
    import_text(clients, "edge", text)
    with app.state.pool.connection() as db:
        db.execute("DELETE FROM term_windows")
        if legacy:
            # Previous imports had terms from clipped words and no search span.
            db.execute(
                "UPDATE chunks SET match_span=NULL, match_terms=match_terms || ARRAY['stem:парк']"
            )
        for stage in ("initial", "indexed", "backfilled"):
            if stage == "indexed":
                search.index_terms(db)
            if stage == "backfilled":
                search.backfill_passage_terms(db)
            for query in ("Park", "Парк"):
                assert search.search(db, USER, Search(query=query))["results"] == []
            if word == "Parks":
                (hit,) = search.search(db, USER, Search(query="Robert Park"))["results"]
                assert hit["score"] < 1  # Only Robert matches.
                assert "Robert Parks" in hit["passage"]
            (hit,) = search.search(db, USER, Search(query=word))["results"]
            assert hit["score"] > 1
            assert word in hit["passage"]
            start = hit["offset_chars"]
            assert hit["passage"] == text[start : start + len(hit["passage"])]


@pytest.mark.parametrize(
    "query,decoy,answer",
    [
        ("договор 123", "Договор 456 согласован.", "Подписали договор номер 123."),
        ("123 456", "Номера 789 и 999.", "Номера 123 и 456."),
        ("Project Delta", "Project Beta confirmed.", "Project phase Delta confirmed."),
        ("Антона Ромашкина", "Антон Петров.", "Anton Romashkin выступил."),
    ],
)
def test_legacy_lookup_during_backfill(clients, monkeypatch, query, decoy, answer):
    for key in ("contact", "seal"):
        monkeypatch.setitem(GOLD, key, [(decoy, VECTORS[0]), (answer, VECTORS[0])])
    with app.state.pool.connection() as db:
        load(db, 30)
        for state in ("missing", "partial", "complete"):
            if state == "missing":
                db.execute("UPDATE chunks SET match_terms=NULL,match_span=NULL")
            elif state == "partial":
                search.backfill_passage_terms(db)
                db.execute(
                    "UPDATE chunks SET match_terms=NULL,match_span=NULL WHERE offset_chars>0"
                )
            else:
                search.backfill_passage_terms(db)
            rows = search.search(db, USER, Search(query=query, project="demo"))["results"]
            by_key = {row["key"]: row["passage"] for row in rows}
            for key in ("contact", "seal"):
                assert answer in by_key[key]


@pytest.mark.parametrize("pending", ["Щукин", "Петров"])
@pytest.mark.parametrize("hybrid", [False, True])
def test_mixed_queue_ranks_full_name_first(clients, monkeypatch, pending, hybrid):
    for i in range(12):
        import_text(
            clients, f"short-{i}", "Обсудили перенос встречи на завтра. Получили все документы."
        )
    for name in ("Щукин", "Петров"):
        import_text(
            clients,
            name,
            f"Пришёл Антон {name}. "
            + "Секретарь зафиксировал ход заседания, присутствующие сверили протокол. " * 6,
        )
    with app.state.pool.connection() as db:
        if hybrid:
            monkeypatch.setenv("JINA_URL", "mock")
            monkeypatch.setattr(search, "embed", lambda *_: [VECTORS[3]])
            db.execute(
                """UPDATE chunks k SET embedding=CASE WHEN c.native_id='Петров'
                   THEN %s::vector ELSE %s::vector END, model=%s FROM calls c
                   WHERE k.artifact_id=c.preferred AND c.native_id IN ('Щукин','Петров')""",
                (vector(3, 0.21), vector(3, 0.20), search.MODEL),
            )
        while search.index_terms(db):
            pass
        db.execute(
            "DELETE FROM term_windows WHERE artifact_id=(SELECT preferred FROM calls WHERE native_id=%s)",
            (pending,),
        )
        for indexed in (False, True):
            if indexed:
                assert search.index_terms(db) == 1
            rows = search.search(db, USER, Search(query="Антона Щукина"))["results"]
            assert len(rows) == 2
            assert "Антон Щукин" in rows[0]["passage"]
            assert rows[0]["score"] > rows[1]["score"]


@pytest.mark.parametrize("hybrid", [False, True])
def test_pending_surname_preserves_indexed_spelling_rank(clients, monkeypatch, hybrid):
    # Both spellings have the same canonical stem. The literal token distinguishes them.
    monkeypatch.setitem(GOLD, "gate", [("На связи Marc Hudson.", vector(3, 0.21))])
    monkeypatch.setitem(GOLD, "contact", [("На связи Mark J. Hudson.", vector(3, 0.20))])
    monkeypatch.setitem(GOLD, "seal", [("Выступил Hudson.", VECTORS[0])])
    if hybrid:
        monkeypatch.setenv("JINA_URL", "mock")
        monkeypatch.setattr(search, "embed", lambda *_: [VECTORS[3]])
    with app.state.pool.connection() as db:
        load(db, 30)
        req = Search(query="Mark Hudson", project="demo")
        for stage in ("hidden", "pending", "ready"):
            if stage == "hidden":
                db.execute("UPDATE calls SET projects='{other}' WHERE source_key='seal'")
            elif stage == "pending":
                db.execute("UPDATE calls SET projects='{demo}' WHERE source_key='seal'")
            else:
                assert search.index_terms(db) == 1
            rows = search.search(db, USER, req)["results"]
            assert [r["key"] for r in rows[:2]] == ["contact", "gate"]
            assert rows[0]["score"] > rows[1]["score"]
            if stage != "hidden":
                assert rows[2]["key"] == "seal"


@pytest.mark.parametrize("padding", ["код,", "Да.\r", "раз\u00a0"])
def test_bm25_boundary_keeps_whole_name(clients, padding):
    text = padding * 1499 + "Parks приехал."
    assert text[:6000].endswith("Park")
    import_text(clients, "edge-window", text)
    with app.state.pool.connection() as db:
        db.execute("DELETE FROM term_windows")
        for indexed in (False, True):
            if indexed:
                assert search.index_terms(db) == 1
            for query in ("Park", "Парк"):
                assert search.search(db, USER, Search(query=query))["results"] == []
            for query in ("Parks", "Паркс"):
                (hit,) = search.search(db, USER, Search(query=query))["results"]
                assert "Parks" in hit["passage"]


@pytest.mark.parametrize("legacy", [False, True])
def test_hybrid_prefers_complete_spelling_over_cut_phrase(clients, monkeypatch, legacy):
    text = "слово " * 431 + "он Robert Parks приехал."
    import_text(clients, "cut-hybrid", text)
    with app.state.pool.connection() as db:
        db.execute("DELETE FROM term_windows")
        if legacy:
            db.execute("UPDATE chunks SET match_terms=NULL,match_span=NULL")
        db.execute(
            """UPDATE chunks SET embedding=CASE WHEN offset_chars=0
                THEN %s::vector ELSE %s::vector END, model=%s""",
            (vector(3, 0.21), vector(3, 0.20), search.MODEL),
        )
        monkeypatch.setenv("JINA_URL", "mock")
        monkeypatch.setattr(search, "embed", lambda *_: [VECTORS[3]])
        for indexed in (False, True):
            if indexed:
                assert search.index_terms(db) == 1
            for query, score in (("Robert Park", 0.84), ("Park", 0.04)):
                (hit,) = search.search(db, USER, Search(query=query))["results"]
                assert "Robert Parks" in hit["passage"]
                assert hit["score"] == pytest.approx(score)


def test_schema_invalidates_only_windows_with_split_words(clients):
    text = "код," * 1499 + "Parks приехал."
    import_text(clients, "split", text)
    import_text(clients, "safe", "строка " * 1000)
    schema = Path("archive/schema.sql").read_text()
    with app.state.pool.connection() as db:
        while search.index_terms(db):
            pass
        version = db.execute("SELECT preferred FROM calls WHERE native_id='split'").fetchone()[
            "preferred"
        ]
        db.execute("DELETE FROM term_windows WHERE artifact_id=%s", (version,))
        # Simulate the two pre-upgrade windows, each containing half a word.
        for offset, part in [(0, text[:6000]), (6000, text[6000:])]:
            ((_, length, count, freq),) = search.windows(part)
            db.execute(
                "INSERT INTO term_windows VALUES (%s,%s,%s,%s,%s)",
                (version, offset, length, count, freq),
            )
        before = db.execute("SELECT id,offset_chars,passage FROM chunks ORDER BY id").fetchall()
        db.execute(schema)
        assert (
            db.execute(
                "SELECT count(*) AS n FROM term_windows WHERE artifact_id=%s", (version,)
            ).fetchone()["n"]
            == 0
        )
        assert not search.search(db, USER, Search(query="Park"))["results"]
        assert "Parks" in search.search(db, USER, Search(query="Паркс"))["results"][0]["passage"]
        assert search.index_terms(db) == 1
        db.execute(schema)
        assert search.index_terms(db) == 0
        assert (
            db.execute("SELECT id,offset_chars,passage FROM chunks ORDER BY id").fetchall()
            == before
        )
        assert not search.search(db, USER, Search(query="Park"))["results"]
        assert "Parks" in search.search(db, USER, Search(query="Паркс"))["results"][0]["passage"]


def test_oversized_word_does_not_create_partial_terms_or_hide_following_words():
    text = "а" * 12001 + ",Parks"
    first, second = search.windows(text)
    assert first[:3] == (0, 12001, 0)
    assert second[:2] == (12001, 6)
    assert "literal:parks" in second[3].obj


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize(
    "answer,query,suffix,cut",
    [
        ("Код заказа 123.", "код 123", "код 1234 подтверждён.", 7),
        ("Открыли Парк.", "Park", "Parks приехал.", 4),
    ],
)
def test_cut_does_not_erase_real_hits(clients, legacy, answer, query, suffix, cut):
    prefix = answer + " "
    text = prefix + ("слово " * 440)[: 2599 - cut - len(prefix)] + " " + suffix
    assert text[:2600].endswith(query)
    import_text(clients, "independent", text)
    with app.state.pool.connection() as db:
        db.execute("DELETE FROM term_windows")
        if legacy:
            db.execute("UPDATE chunks SET match_terms=NULL,match_span=NULL")
        for indexed in (False, True):
            if indexed:
                search.index_terms(db)
            (hit,) = search.search(db, USER, Search(query=query))["results"]
            assert answer in hit["passage"]
            assert not hit["passage"].endswith(query)
            start = hit["offset_chars"]
            assert hit["passage"] == text[start : start + len(hit["passage"])]
            assert hit["score"] == pytest.approx(0.8)


@pytest.mark.parametrize("hybrid", [False, True])
def test_spelling_survives_every_queue_order(clients, monkeypatch, hybrid):
    for key, text, score in [
        ("gate", "Marc Hudson.", 0.21),
        ("contact", "Mark J. Hudson.", 0.20),
        ("seal", "Выступил Hudson.", 0.19),
    ]:
        monkeypatch.setitem(GOLD, key, [(text, vector(3, score))])
    if hybrid:
        monkeypatch.setenv("JINA_URL", "mock")
        monkeypatch.setattr(search, "embed", lambda *_: [VECTORS[3]])
    with app.state.pool.connection() as db:
        load(db, 30)
        search.index_terms(db)
        for legacy in (False, True):
            if legacy:
                db.execute("UPDATE chunks SET match_terms=NULL,match_span=NULL")
            for flags in itertools.product((False, True), repeat=3):
                pending = [
                    k for k, flag in zip(("gate", "contact", "seal"), flags, strict=True) if flag
                ]
                db.execute(
                    "DELETE FROM term_windows WHERE artifact_id IN (SELECT preferred FROM calls WHERE source_key=ANY(%s))",
                    (pending,),
                )
                rows = search.search(db, USER, Search(query="Mark Hudson", project="demo"))[
                    "results"
                ]
                assert rows[0]["key"] == "contact", (pending, legacy)
                assert rows[0]["score"] > rows[1]["score"]
                assert search.index_terms(db) == len(pending)


@pytest.mark.parametrize("separator", [".", ",", "．", "，"])
def test_decimal_retrieval_before_and_after_indexing(clients, separator):
    text = "код," * 1498 + "и," + f"123{separator}4567 руб."
    import_text(clients, "fraction", text)
    with app.state.pool.connection() as db:
        db.execute("DELETE FROM term_windows")
        for indexed in (False, True):
            if indexed:
                search.index_terms(db)
            for q in ("номер 123", "номер 4567", "123", "4567"):
                assert not search.search(db, USER, Search(query=q))["results"], q
            for q in ("123,4567", "123.4567"):
                (row,) = search.search(db, USER, Search(query=q))["results"]
                assert f"123{separator}4567" in row["passage"]


def test_upgrade_repairs_old_decimal_windows_and_latin_terms(clients):
    text = "код," * 1498 + "и," + "123.4567 Mark J. Hudson."
    import_text(clients, "upgrade", text)
    schema = Path("archive/schema.sql").read_text()
    with app.state.pool.connection() as db, db.transaction(force_rollback=True):
        version = db.execute("SELECT preferred FROM calls").fetchone()["preferred"]
        # Simulate the previous schema and its split just after the decimal point.
        db.execute("ALTER TABLE chunks DROP COLUMN match_version")
        db.execute("UPDATE chunks SET match_terms=ARRAY['stem:марк']")
        db.execute("DELETE FROM term_windows")
        for offset, part in ((0, text[:5998]), (5998, text[5998:])):
            ((_, length, count, freq),) = search.windows(part)
            db.execute(
                "INSERT INTO term_windows VALUES (%s,%s,%s,%s,%s)",
                (version, offset, length, count, freq),
            )
        db.execute(schema)
        assert db.execute("SELECT count(*) AS n FROM term_windows").fetchone()["n"] == 0
        for state in ("old", "windows", "complete"):
            if state == "windows":
                assert search.index_terms(db) == 1
            if state == "complete":
                assert search.backfill_passage_terms(db) == 3
                db.execute(schema)
                assert search.index_terms(db) == search.backfill_passage_terms(db) == 0
                assert db.execute(
                    "SELECT 1 FROM chunks WHERE 'literal:mark'=ANY(match_terms)"
                ).fetchone()
            for q in ("123,4567", "Mark Hudson"):
                (hit,) = search.search(db, USER, Search(query=q))["results"]
                assert "123.4567 Mark J. Hudson" in hit["passage"]
            assert not search.search(db, USER, Search(query="номер 123"))["results"]


@pytest.mark.parametrize("legacy", [False, True])
def test_independent_answer_survives_same_terms_in_neighbour(clients, legacy):
    text = "Код заказа 123.".ljust(2593) + "код 1234 подтверждён. Завтра 123 дня."
    import_text(clients, "same-terms", text)
    with app.state.pool.connection() as db:
        db.execute("DELETE FROM term_windows")
        if legacy:
            db.execute("UPDATE chunks SET match_version=1")
        for indexed in (False, True):
            if indexed:
                search.index_terms(db)
            (hit,) = search.search(db, USER, Search(query="код 123"))["results"]
            assert "Код заказа 123." in hit["passage"]
            assert not hit["passage"].endswith("код 123")


def test_successive_cuts_do_not_hide_full_name(clients, monkeypatch):
    text = (" " * 2589 + "Robert Parks").ljust(4989) + "Robert Parks приехал."
    import_text(clients, "two-cuts", text)
    with app.state.pool.connection() as db:
        db.execute("DELETE FROM term_windows")
        db.execute(
            """UPDATE chunks SET embedding=CASE WHEN offset_chars=0 THEN %s::vector ELSE %s::vector END, model=%s""",
            (vector(3, 0.21), vector(3, 0.20), search.MODEL),
        )
        monkeypatch.setenv("JINA_URL", "mock")
        monkeypatch.setattr(search, "embed", lambda *_: [VECTORS[3]])
        for indexed in (False, True):
            if indexed:
                search.index_terms(db)
            (hit,) = search.search(db, USER, Search(query="Robert Park"))["results"]
            assert "Robert Parks" in hit["passage"]
            assert hit["score"] == pytest.approx(0.84)


@pytest.mark.parametrize("suffix", ["2", "_backup"])
def test_exact_bonus_requires_real_boundary(clients, suffix):
    import_text(clients, "identifier", " " * 2589 + "Robert Park" + suffix)
    with app.state.pool.connection() as db:
        db.execute("DELETE FROM term_windows")
        for indexed in (False, True):
            if indexed:
                search.index_terms(db)
            (hit,) = search.search(db, USER, Search(query="Robert Park"))["results"]
            assert "Robert Park" + suffix in hit["passage"]
            assert hit["score"] < 1


@pytest.mark.parametrize("hybrid", [False, True])
@pytest.mark.parametrize("decoy", ["Выступил Shchukin.", "Выступил Anton Petrov."])
def test_literal_spelling_does_not_outvote_transliterated_name(clients, monkeypatch, decoy, hybrid):
    answer = "Выступил Антон Щукин."
    monkeypatch.setitem(GOLD, "seal", [(decoy, vector(3, 0.21)), (answer, vector(3, 0.20))])
    monkeypatch.setitem(GOLD, "contact", [("Назначили встречу.", VECTORS[0])])
    if hybrid:
        monkeypatch.setenv("JINA_URL", "mock")
        monkeypatch.setattr(search, "embed", lambda *_: [VECTORS[3]])
    with app.state.pool.connection() as db:
        load(db, 30)
        for indexed in (False, True):
            if indexed:
                search.index_terms(db)
            for legacy in (False, True):
                if legacy:
                    db.execute("UPDATE chunks SET match_version=1")
                hit = search.search(db, USER, Search(query="Anton Shchukin", project="demo"))["results"][0]
                assert hit["key"] == "seal"
                assert answer in hit["passage"]
                if legacy:
                    search.backfill_passage_terms(db)


@pytest.mark.parametrize("offset,identifier", [(2588, "Robert Park23"), (2399, "23Robert Park")])
def test_clipped_identifier_never_creates_exact_phrase(clients, offset, identifier):
    text = " " * offset + identifier + " приехал." + " " * 220
    import_text(clients, "identifier", text)
    with app.state.pool.connection() as db:
        db.execute("DELETE FROM term_windows")
        for stage in ("fresh", "old", "indexed", "backfilled"):
            if stage == "old":
                db.execute("UPDATE chunks SET match_version=1")
            if stage == "indexed":
                search.index_terms(db)
            if stage == "backfilled":
                search.backfill_passage_terms(db)
            (hit,) = search.search(db, USER, Search(query="Robert Park"))["results"]
            assert hit["score"] < 1, stage
            assert identifier in hit["passage"], stage


@pytest.mark.parametrize("unit,count", [("10,", 80), ("1234,", 81), ("10，", 80)])
def test_legacy_numeric_chain_matches_import(clients, unit, count):
    text = (unit * count).rjust(2400) + "123,4567 Премия оплачена." + " " * 220
    import_text(clients, "chain", text)
    with app.state.pool.connection() as db:
        snapshot = "SELECT offset_chars,match_terms,match_span FROM chunks ORDER BY offset_chars"
        expected = db.execute(snapshot).fetchall()
        db.execute("DELETE FROM term_windows")
        for stage in ("fresh", "broken", "old", "indexed", "backfilled", "reapplied"):
            if stage == "broken":
                db.execute(
                    """UPDATE chunks SET match_version=2,match_terms=ARRAY['number:4567'],
                       match_span=int4range(3,length(passage)) WHERE offset_chars>0"""
                )
                db.execute(Path("archive/schema.sql").read_text())
                assert db.execute(
                    "SELECT count(*) AS n FROM chunks WHERE match_version<2"
                ).fetchone()["n"] == 1
            if stage == "old":
                db.execute("UPDATE chunks SET match_version=1")
            if stage == "indexed":
                search.index_terms(db)
            if stage == "backfilled":
                assert search.backfill_passage_terms(db) == 2
            if stage == "reapplied":
                db.execute(Path("archive/schema.sql").read_text())
                assert search.backfill_passage_terms(db) == 0
            if count % 2 == 0:
                assert not search.search(db, USER, Search(query="4567"))["results"], stage
                assert search.search(db, USER, Search(query="123.4567"))["results"], stage
            if stage in ("backfilled", "reapplied"):
                assert db.execute(snapshot).fetchall() == expected
@pytest.mark.parametrize('query', ['"агентная разработка"', '«агентная разработка»', ' “агентная разработка” '])
@pytest.mark.parametrize('legacy', [False, True])
def test_quoted_phrase_prioritizes_exact_matches_across_pages(clients, query, legacy):
    import_text(clients, "related", "Агентная и программная разработка.")
    import_text(clients, "exact", "Доклад: Агентная\n  разработка.")
    import_text(clients, "also-exact", "Тема — агентная разработка.")
    with app.state.pool.connection() as db:
        if legacy:
            db.execute("UPDATE chunks SET match_terms=NULL,match_span=NULL,match_version=1")
        rows = [search.search(db, USER, Search(query=query, limit=1, offset=i))["results"][0]
                for i in range(3)]
    assert {row["key"].rsplit("/", 1)[-1] for row in rows[:2]} == {"exact", "also-exact"}
    assert rows[-1]["key"].endswith("/related")
    assert all("агентная разработка" in " ".join(row["passage"].casefold().split())
               for row in rows[:2])


def test_quoted_phrase_parser_keeps_ordinary_queries_unchanged():
    assert search.quoted_phrase('"one" "two"') is None
    assert search.quoted_phrase('prefix "one"') is None
    assert search.quoted_phrase('«one”') is None
    assert search.quoted_phrase('" "') is None


def test_generated_token_boundaries():
    rng = random.Random(27)
    for _ in range(100):
        token = rng.choice(
            [
                "Parks",
                "Марина",
                "123.4567",
                "123,4567",
                "12345",
                "1,2,3,4,5",
                "Ｐａｒｋｓ",
                "２０２５.１２",
                "Straße",
            ]
        )
        cut = rng.randrange(1, len(token))
        padding = rng.choice(["код,", "да\r", "abc_", "да\u00a0"])
        for boundary in (2400, 2600, 6000):
            prefix = (padding * 2100)[: boundary - cut - 1] + ";"
            text = prefix + token + "; " + "после " * 50
            terms = Counter(search.normalized_terms(text))
            actual = Counter()
            pos = 0
            for offset, length, count, freq in search.windows(text):
                assert offset == pos and length > 0
                assert sum(freq.obj.values()) == count
                actual.update(freq.obj)
                pos += length
            assert pos == len(text)
            assert actual == terms, (token, cut, boundary)
            passages = set()
            for *_, local, span in search.indexed_segments(text):
                passages.update(local)
            assert passages == set(search.passage_terms(text)), (token, cut, boundary)


def test_quality_distinguishes_calls_from_passages():
    case = next(c for c in CASES if c.category == "multiple-calls")
    rows = [
        {"key": "board", "passage": "не тот фрагмент"},
        {"key": "board-notes", "passage": case.relevant["board-notes"]},
    ]
    assert quality([case], [rows], 1) == {
        "call_recall@1": 0.5,
        "passage_recall@1": 0,
        "passage_hit@1": 0,
    }
    assert quality([case], [rows], 5) == {
        "call_recall@5": 1,
        "passage_recall@5": 0.5,
        "passage_hit@5": 1,
    }


@pytest.mark.parametrize("hybrid", [False, True])
def test_filters_and_paging_are_applied_before_ranking(corpus, monkeypatch, hybrid):
    if hybrid:
        monkeypatch.setenv("JINA_URL", "mock")
        monkeypatch.setattr(search, "embed", lambda *_: [VECTORS[1]])
    with app.state.pool.connection() as db:

        def keys(user=USER, **filters):
            req = Search(query="зелёный коридор открыт", **filters)
            return [r["key"] for r in search.search(db, user, req)["results"]]

        assert keys() == ["gate", "wrong-project"]
        assert keys(limit=1, offset=1) == ["wrong-project"]
        assert keys(project="other") == ["wrong-project"]
        assert keys(project="demo") == ["gate"]
        assert keys(project="private") == []
        assert keys(USER.model_copy(update={"projects": []})) == []
        assert keys(USER.model_copy(update={"personal": True}), project="demo") == [
            "gate",
            "wrong-access",
        ]
        db.execute("UPDATE calls SET recorded_at='2026-02-01T00:00:00Z' WHERE source_key='gate'")
        assert keys(project="demo", source="other") == []
        assert keys(project="demo", source="synthetic", since="2026-02-01T00:00:00Z") == ["gate"]
        assert keys(project="demo", until="2026-02-01T00:00:00Z") == []


def test_list_and_search_share_project_access_rules(corpus):
    with app.state.pool.connection() as db:
        # Listing also needs a card title, which is optional in the search fixture.
        db.execute("UPDATE calls SET original=jsonb_build_object('title', source_key)")
        for project in ("demo", "other", "private", None):
            listed = store.list_calls(db, USER, Filters(project=project, limit=100))
            rows = search.search(db, USER, Search(project=project, query="Секретарь", limit=100))
            assert {r["key"] for r in rows["results"]} == {c["key"] for c in listed["calls"]}
            assert listed["total"] == len(rows["results"])


@pytest.mark.parametrize("kind", ["zero", "zero-query", "missing", "other-model", "unavailable"])
def test_embedding_fallback_preserves_lexical_results(corpus, monkeypatch, kind):
    with app.state.pool.connection() as db:
        request = Search(query="резервный маршрут", project="demo")
        expected = search.search(db, USER, request)["results"]
        if kind == "zero":
            db.execute("UPDATE chunks SET embedding=array_fill(0,ARRAY[1024])::vector")
        elif kind == "missing":
            db.execute("UPDATE chunks SET embedding=NULL")
        elif kind == "other-model":
            db.execute("UPDATE chunks SET model='unrelated'")
        monkeypatch.setenv("JINA_URL", "mock")

        def embed(*args):
            if kind == "unavailable":
                raise httpx.ReadTimeout("synthetic timeout")
            if kind == "zero-query":
                return [json.dumps([0] * 1024)]
            return [VECTORS[6]]

        monkeypatch.setattr(search, "embed", embed)
        assert search.search(db, USER, request)["results"] == expected


def test_exact_hit_does_not_borrow_a_different_versions_embedding(clients, monkeypatch):
    query = "ламповый индикатор"

    def ingest(operation, text):
        clients(
            0,
            "import_call",
            authority="synthetic",
            native_id="versions",
            operation_id=operation,
            projects=["a"],
            preferred="raw.txt",
            artifacts=[{"role": "transcript", "name": "raw.txt", "text": text}],
        ).raise_for_status()

    ingest("old", "В запасе ламповый индикатор.")
    ingest("current", "Другая редакция.")
    with app.state.pool.connection() as db:
        assert search.index_terms(db) == 2
        db.execute(
            """UPDATE chunks SET model=%s, embedding=%s::vector
               WHERE passage='Другая редакция.'""",
            (search.MODEL, VECTORS[1]),
        )

    def hits(all_versions):
        return (
            clients(1, "search_calls", query=query, all_versions=all_versions)
            .raise_for_status()
            .json()["results"]
        )

    assert hits(False) == []
    (exact,) = hits(True)
    monkeypatch.setenv("JINA_URL", "mock")
    monkeypatch.setattr(search, "embed", lambda *_: [VECTORS[1]])
    (preferred,) = hits(False)
    assert preferred["score"] == pytest.approx(0.2)
    assert preferred["version"] != exact["version"]
    assert hits(True) == [exact]
    quote = clients(1, "read_transcript", key=exact["uri"]).raise_for_status().json()
    assert quote["text"] == exact["passage"] and query in quote["text"]
