import datetime as dt
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from .common import media, read, record, run

SUPPORTED_MEDIA_TYPES = {"voice", "video", "video_note", "round_video", "video_message"}
TGCLI_LOG_LINE = re.compile(
    r"^(?P<timestamp>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z) "
    r"\[(?:DBG|INF|WRN|ERR)\](?: |$)"
)


def is_tgcli_log_line(line: str) -> bool:
    match = TGCLI_LOG_LINE.match(line)
    if not match:
        return False
    try:
        dt.datetime.fromisoformat(match.group("timestamp"))
    except ValueError:
        return False
    return True


def parse_tgcli_json(output: str) -> dict[str, Any]:
    lines = output.splitlines()
    payload_index = None
    for index, line in enumerate(lines):
        if line.startswith("{"):
            payload_index = index
            break
        if line.strip() and not is_tgcli_log_line(line):
            raise ValueError("tgcli returned an unexpected non-JSON prefix")
    if payload_index is None:
        raise ValueError("tgcli returned no JSON object")
    try:
        payload = json.loads("\n".join(lines[payload_index:]))
    except json.JSONDecodeError as error:
        raise ValueError(f"tgcli returned an invalid JSON response: {error}") from error
    if not isinstance(payload, dict):
        raise TypeError("tgcli returned a non-object JSON response")
    return payload


def artifact_spec(message: dict[str, Any]) -> tuple[str, str, str]:
    raw_media = message.get("media")
    media: dict[str, Any] = raw_media if isinstance(raw_media, dict) else {}
    media_type = str(media.get("type") or "")
    if media_type == "voice":
        return "audio.ogg", "ogg", str(media.get("mimeType") or "audio/ogg")
    if media_type in SUPPORTED_MEDIA_TYPES:
        return "video.mp4", "mp4", str(media.get("mimeType") or "video/mp4")
    raise ValueError(f"Unsupported Telegram media type: {media_type or 'missing'}")


def list_messages(chat, limit, *, binary="tgcli", invoke=None):
    if not chat.isdecimal():
        raise ValueError("Expected numeric Saved Messages ID")
    output = (invoke or run)(
        [
            str(binary),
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
            str(limit),
        ]
    )
    messages = parse_tgcli_json(output.decode() if isinstance(output, bytes) else output).get(
        "messages"
    )
    if not isinstance(messages, list):
        raise TypeError("tgcli returned no messages array")
    for item in messages:
        if not isinstance(item, dict) or not str(item.get("messageId", "")).isdecimal():
            raise ValueError("Invalid message ID")
    return messages


def download(chat, key, path, *, binary="tgcli", invoke=None):
    if not chat.isdecimal() or not str(key).isdecimal():
        raise ValueError("Invalid Telegram identity")
    (invoke or run)(
        [
            str(binary),
            "--json",
            "--timeout",
            "180s",
            "media",
            "download",
            "--chat",
            chat,
            "--id",
            str(key),
            "--output",
            str(path),
        ]
    )
    if path.is_symlink() or not path.is_file() or not path.stat().st_size:
        raise ValueError("Missing Telegram media")


def load(args, client):
    chat = os.environ["TGCLI_SAVED_MESSAGES_CHAT_ID"]
    for message in list_messages(chat, args.offset + args.limit)[args.offset :]:
        kind = (message.get("media") or {}).get("type")
        if kind not in SUPPORTED_MEDIA_TYPES:
            continue
        key = str(message["messageId"])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ("voice.ogg" if kind == "voice" else "video.mp4")
            download(chat, key, path)
            if args.stream:
                yield record(key, "Telegram", message["date"], [media(path, path.name)])
                continue
            item = media(read(path), path.name)
        yield record(key, "Telegram", message["date"], [item])
