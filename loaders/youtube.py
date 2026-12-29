"""Read a prepared export only. Never fetch media from a URL."""

import json
import re

from .common import file_media, read, record, text_file


def read_info(folder):
    info = json.loads(read(folder / "video.info.json"))
    if not re.fullmatch(r"[\w-]{11}", info["id"], re.ASCII):
        raise ValueError("Invalid YouTube ID")
    return info


def tracks(folder):
    for path in sorted(folder.glob("*.vtt")):
        if re.fullmatch(r"(video|subtitles)(\.[a-zA-Z0-9_-]+)?\.vtt", path.name):
            text = read(path).decode("utf-8-sig")
            if not text.startswith("WEBVTT") or " --> " not in text:
                raise ValueError("Invalid subtitles")
            yield path, text


def load(args, client):
    folder = args.folder
    info = read_info(folder)
    files = [
        dict(text_file(text, path.name), role="subtitles", mime="text/vtt")
        for path, text in tracks(folder)
    ]
    if args.media:
        files.append(file_media(folder / "video.mp4", "video.mp4", args))
    if not files:
        raise ValueError("No subtitles. Supply --media for video.mp4")
    yield record(info["id"], info.get("title"), info.get("timestamp"), files)
