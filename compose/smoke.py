"""Write one idempotent synthetic fixture to the local development stack."""

import base64
import json
import os
import urllib.request

base = "http://127.0.0.1:" + os.getenv("ARCHIVE_PORT", "8080") + "/v1/"
auth = {"Authorization": "Bearer " + os.environ["CALL_ARCHIVE_TOKEN"]}


def call(op, **payload):
    request = urllib.request.Request(
        base + op, json.dumps(payload).encode(), {**auth, "Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


text = "Переносим запуск на четверг."
data = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
key = call(
    "import_call",
    authority="demo",
    operation_id="demo-1",
    native_id="example",
    title="Проверка архива",
    artifacts=[
        {"name": "note.txt", "role": "transcript", "text": text},
        {
            "name": "sample.png",
            "role": "preview",
            "mime": "image/png",
            "base64_data": base64.b64encode(data).decode(),
        },
    ],
)["call_id"]
assert call("read_transcript", key=key)["text"] == text
assert any(r["passage"] == text for r in call("search_calls", query="четверг")["results"])
media = next(a for a in call("get_call", key=key)["artifacts"] if a["role"] == "preview")
request = urllib.request.Request(base + f"media/{key}/{media['id']}", headers=auth)
with urllib.request.urlopen(request, timeout=15) as response:
    assert response.read() == data
print("OK: import, transcript, search, versioned storage")
