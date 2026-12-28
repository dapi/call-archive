import os
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from .common import download, media, record, text_file


def load(args, client):
    def get(path, **params):
        return (
            client.get(
                "https://backend.mymeet.ai/api/" + path,
                params=params,
                headers={"X-API-KEY": os.environ["MYMEET_API_KEY"]},
            )
            .raise_for_status()
            .json()
        )

    seen = set()
    for page in range(1000):
        batch = get("workspaces/active/user-meetings", page=page, perPage=10)
        before = len(seen)
        for row in batch["followups"]:
            key = row["id"]
            if key in seen:
                continue
            seen.add(key)
            if row["status"] != "processed":
                continue
            report = get("video/report", meeting_id=key)["followup_v2"]
            if report["meetingId"] != key or report["status"] != "processed":
                raise ValueError("MyMeet report mismatch")
            lines = [
                f"[{s['timestamp']}] {s['speaker']['speaker']}: {s['text']}"
                for chapter in report["chapters"]
                for s in chapter["transcript"]
                if s["text"].strip()
            ]
            files = [text_file("\n\n".join(lines) + "\n")] if lines else []
            if args.media and report.get("file_path"):
                url = report["file_path"]
                data = download(client, url, lambda host: host == "storage.yandexcloud.net")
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
        if len(seen) >= batch["total"]:
            return
        if before == len(seen):
            raise ValueError("Incomplete MyMeet inventory")
    raise ValueError("MyMeet page limit")
