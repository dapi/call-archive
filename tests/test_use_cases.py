"""Public HTTP contracts. No external providers or private recordings."""


def recording(number=1, text="Поставка во вторник."):
    return {
        "authority": "demo",
        "native_id": str(number),
        "operation_id": f"upload-{number}",
        "projects": ["a"],
        "title": "План поставки",
        "recorded_at": "2026-01-10T09:00:00Z",
        "artifacts": [{"role": "transcript", "name": "note.txt", "text": text}],
    }


def test_uc_001_import(clients):
    data = recording()
    saved = clients(1, "import_call", **data).json()
    assert clients(1, "get_import_status", operation_id=data["operation_id"]).json() == saved
    assert clients(1, "import_call", **data).json() == saved
    assert clients(1, "import_call", **(data | {"title": "Изменено"})).status_code == 409
    assert clients(1, "list_calls").json()["total"] == 1
    assert clients(1, "get_call", key=saved["call_id"]).json()["title"] == data["title"]


def test_uc_002_search(clients):
    key = clients(1, "import_call", **recording()).json()["call_id"]
    clients(1, "import_call", **(recording(2) | {"authority": "other"})).raise_for_status()
    params = {"query": "поставка", "source": "demo", "project": "a"}
    (hit,) = clients(1, "search_calls", **params).json()["results"]
    assert hit["call_id"] == key
    quote = clients(1, "read_transcript", key=hit["uri"]).json()
    assert quote["version"] == hit["version"]
    assert quote["text"] == hit["passage"] == "Поставка во вторник."
    assert (
        clients(1, "search_calls", **params, since="2026-01-11T00:00:00Z").json()["results"] == []
    )
    assert clients(1, "search_calls", query=" ").status_code == 422


def test_uc_003_versions(clients):
    key = clients(1, "import_call", **recording()).json()["call_id"]
    old = clients(1, "search_calls", query="вторник").json()["results"][0]
    change = recording(text="Поставка в пятницу.")
    change.update(operation_id="correction", preferred="note.txt")
    assert clients(1, "import_call", **change).json()["call_id"] == key
    assert clients(1, "read_transcript", key=key).json()["text"] == "Поставка в пятницу."
    assert clients(1, "read_transcript", key=old["uri"]).json()["text"] == "Поставка во вторник."
    other = clients(1, "import_call", **recording(2)).json()["call_id"]
    assert clients(1, "read_transcript", key=other, version=old["version"]).status_code == 404


def test_uc_004_access(clients):
    key = clients(0, "import_call", **recording()).json()["call_id"]
    assert clients(1, "get_call", key=key).status_code == 200
    assert clients(2, "list_calls").json()["total"] == 0
    assert clients(2, "search_calls", query="поставка").json()["results"] == []
    for op in ("get_call", "read_transcript", "call_history"):
        assert clients(2, op, key=key).status_code == 404
    assert clients(1, "update_call", key=key, revision=1, projects=["b"]).status_code == 403
    clients(0, "update_call", key=key, revision=1, projects=["b"]).raise_for_status()
    assert clients(2, "get_call", key=key).status_code == 200
    assert clients(1, "get_call", key=key).status_code == 404


def test_uc_005_edit(clients):
    key = clients(1, "import_call", **recording()).json()["call_id"]
    first = clients(1, "get_call", key=key).json()
    edit = {"key": key, "revision": first["revision"]}
    saved = clients(1, "update_call", **edit, summary="Согласовали дату").json()
    assert saved["revision"] == first["revision"] + 1
    assert clients(1, "update_call", **edit, summary="Другая дата").status_code == 409
    assert clients(1, "get_call", key=key).json()["summary"] == "Согласовали дату"
    assert len(clients(1, "call_history", key=key).json()["changes"]) == 2


def test_uc_006_merge(clients):
    keys = [
        clients(1, "import_call", **(recording(i) | {"authority": f"provider-{i}"})).json()[
            "call_id"
        ]
        for i in range(3)
    ]
    a, b, c = keys
    assert clients(1, "merge_meetings", calls={a: 1, b: 1}).json()["records"] == 2
    assert clients(1, "merge_meetings", calls={a: 2, c: 1}).status_code == 409
    assert clients(1, "merge_meetings", calls={a: 1, b: 2, c: 1}).status_code == 409
    assert set(clients(1, "get_call", key=a).json()["members"]) == {a, b}
    assert clients(1, "get_call", key=c).json()["members"] == [c]
    assert clients(1, "merge_meetings", calls={a: 2, b: 2, c: 1}).json()["records"] == 3
    for key in keys:
        assert set(clients(1, "get_call", key=key).json()["members"]) == set(keys)
        assert clients(1, "read_transcript", key=key).json()["text"] == "Поставка во вторник."
