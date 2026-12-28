import json
import os
import tempfile
from pathlib import Path

from .common import media, read, record, run


def load(args, client):
    chat = os.environ["TGCLI_SAVED_MESSAGES_CHAT_ID"]
    if not chat.isdecimal():
        raise ValueError("Expected numeric Saved Messages ID")
    output = run(
        [
            "tgcli",
            "--json",
            "--timeout",
            "90s",
            "messages",
            "list",
            "--chat",
            chat,
            "--source",
            "live",
            "--limit",
            str(args.offset + args.limit),
        ]
    ).decode()
    lines = output.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("{"))
    for i, message in enumerate(json.loads("\n".join(lines[start:]))["messages"]):
        if i < args.offset:
            continue
        kind = (message.get("media") or {}).get("type")
        if kind not in {"voice", "video", "video_note", "round_video", "video_message"}:
            continue
        key = str(message["messageId"])
        if not key.isdecimal():
            raise ValueError("Invalid message ID")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ("voice.ogg" if kind == "voice" else "video.mp4")
            run(
                [
                    "tgcli",
                    "--json",
                    "--timeout",
                    "180s",
                    "media",
                    "download",
                    "--chat",
                    chat,
                    "--id",
                    key,
                    "--output",
                    str(path),
                ]
            )
            item = media(read(path), path.name)
        yield record(key, "Telegram", message["date"], [item])
