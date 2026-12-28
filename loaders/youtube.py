"""Read a prepared export only. Never fetch media from a URL."""

import json
import re

from .common import media, read, record, text_file


def load(args, client):
    folder = args.folder
    info = json.loads(read(folder / "video.info.json"))
    if not re.fullmatch(r"[\w-]{11}", info["id"], re.ASCII):
        raise ValueError("Invalid YouTube ID")
    files = []
    for path in sorted(folder.glob("*.vtt")):
        if re.fullmatch(r"(video|subtitles)(\.[a-zA-Z0-9_-]+)?\.vtt", path.name):
            text = read(path).decode("utf-8-sig")
            if not text.startswith("WEBVTT") or " --> " not in text:
                raise ValueError("Invalid subtitles")
            files.append(dict(text_file(text, path.name), role="subtitles", mime="text/vtt"))
    if args.media:
        files.append(media(read(folder / "video.mp4"), "video.mp4"))
    if not files:
        raise ValueError("No subtitles. Supply --media for video.mp4")
    yield record(info["id"], info.get("title"), info.get("timestamp"), files)
