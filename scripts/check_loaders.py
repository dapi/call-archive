"""Exercise the CLI against an isolated, freshly started Compose stack."""

import json
import os
import subprocess
import tempfile
import wave
from pathlib import Path

import httpx

with (
    tempfile.TemporaryDirectory() as folder,
    httpx.Client(
        base_url="http://127.0.0.1:" + os.getenv("ARCHIVE_PORT", "8080") + "/v1/",
        headers={"Authorization": "Bearer " + os.environ["CALL_ARCHIVE_TOKEN"]},
        trust_env=False,
    ) as api,
):

    def call(method, **params):
        return api.post(method, json=params).raise_for_status().json()

    wav = Path(folder) / "sample.wav"
    with wave.open(str(wav), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", ""))
        stream.writeframes(bytes(3200))
    note = wav.with_suffix(".txt")
    note.write_text("Репетиция в субботу.")
    command = [
        "call-archive",
        "import",
        "local",
        "--scope",
        "demo",
        "--id",
        "42",
        "--title",
        "Test",
        "--recorded-at",
        "2026-03-04T10:00:00Z",
        "--file",
        str(wav),
        "--transcript",
        str(note),
    ]
    subprocess.run(command, check=True, timeout=30)
    assert call("list_calls", source="local")["total"] == 0
    for flags in ([], ["--stream"], ["--base64"]):
        subprocess.run([*command, *flags, "--apply"], check=True, timeout=30)
    assert call("list_calls", source="local")["total"] == 1
    (hit,) = call("search_calls", source="local", query="репетиция")["results"]
    assert call("read_transcript", key=hit["uri"])["text"] == note.read_text()
    card = call("get_call", key=hit["call_id"])
    assert len(card["artifacts"]) == 2
    (audio,) = [a for a in card["artifacts"] if a["role"] == "audio"]
    assert (
        api.get(f"media/{card['id']}/{audio['id']}").raise_for_status().content == wav.read_bytes()
    )

    def cli(*args):
        return json.loads(subprocess.check_output(["call-archive", *args], timeout=30))

    assert cli("list", "--source", "local")["total"] == 1
    (result,) = cli("search", "репетиция", "--source", "local")["results"]
    assert cli("read", result["uri"])["text"] == note.read_text()
    assert cli("get", result["call_id"])["id"] == card["id"]
    assert cli("media", card["id"], audio["id"])
    print("Loader replay, transcript search and WAV round trip passed")
