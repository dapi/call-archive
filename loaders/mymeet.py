import json
import os
import re
from contextlib import nullcontext
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from .common import download, media, record, text_file


class Client:
    def __init__(self, client, key):
        self.client = client
        self.key = key

    def get(self, path, **params):
        return (
            self.client.get(
                "https://backend.mymeet.ai/api/" + path,
                params=params,
                headers={"X-API-KEY": self.key},
                follow_redirects=False,
            )
            .raise_for_status()
            .json()
        )

    def meetings(self):
        seen = set()
        for page in range(1000):
            batch = self.get("workspaces/active/user-meetings", page=page, perPage=10)
            before = len(seen)
            for row in batch["followups"]:
                key = row["id"]
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", key):
                    raise ValueError("Invalid MyMeet ID")
                if key not in seen:
                    seen.add(key)
                    yield row
            if len(seen) >= batch["total"]:
                return
            if before == len(seen):
                raise ValueError("Incomplete MyMeet inventory")
        raise ValueError("MyMeet page limit")

    def report(self, key):
        report = self.get("video/report", meeting_id=key)["followup_v2"]
        if report["meetingId"] != key or report["status"] != "processed":
            raise ValueError("MyMeet report mismatch")
        return report


def transcript(report):
    """Preserve verbatim source segments, timestamps and speaker labels, not summaries."""
    segments = []
    for chapter in report["chapters"]:
        for segment in chapter["transcript"]:
            text = segment["text"]
            if text.strip():
                segments.append(
                    {"timestamp": segment["timestamp"], "speaker": segment["speaker"], "text": text}
                )
    if not segments:
        return None
    raw = json.dumps(segments, ensure_ascii=False, indent=2) + "\n"
    plain = (
        "\n\n".join(f"[{s['timestamp']}] {s['speaker']['speaker']}: {s['text']}" for s in segments)
        + "\n"
    )
    return {"transcript.json": raw.encode(), "transcript.txt": plain.encode()}


def load(args, client):
    source = Client(client, os.environ["MYMEET_API_KEY"])
    for row in source.meetings():
        if row["status"] != "processed":
            continue
        key = row["id"]
        report = source.report(key)
        rendered = transcript(report)
        files = [text_file(rendered["transcript.txt"].decode())] if rendered else []
        with TemporaryDirectory() if args.stream and args.media else nullcontext() as folder:
            if args.media and report.get("file_path"):
                url = report["file_path"]
                data = download(
                    client,
                    url,
                    lambda host: host == "storage.yandexcloud.net",
                    output=Path(folder) / "media" if folder else None,
                )
                files.append(
                    media(data, "recording" + PurePosixPath(urlsplit(url).path).suffix.lower())
                )
            if files:
                stamp = report.get("date")
                # A wall-clock value without an offset cannot identify an instant.
                if isinstance(stamp, str):
                    try:
                        date = datetime.fromisoformat(stamp)
                    except ValueError:
                        date = parsedate_to_datetime(stamp)
                    stamp = date.isoformat() if date.tzinfo else None
                yield record(key, report.get("name"), stamp, files)
