import json
import re

from .common import record, run, text_file


def command(tool, *args, output="json"):
    return run(["krisp", "-t", "120000", tool, *args, "-o", output]).decode()


def load(args, client):
    seen = set()
    for offset in range(0, 1000, 50):
        page = json.loads(
            command(
                "krisp-search-meetings",
                "--limit",
                "50",
                "--offset",
                str(offset),
                "--fields",
                "name,date",
            )
        )["structuredContent"]["meetings"]
        if not page:
            return
        before = len(seen)
        selected = {}
        for meeting in page:
            key = meeting["meeting_id"]
            if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]{0,199}", key):
                raise ValueError("Invalid Krisp ID")
            if key in seen:
                continue
            seen.add(key)
            if str(args.since) <= meeting["date"][:10] <= str(args.until):
                selected[key] = meeting
        if before == len(seen):
            raise ValueError("Repeated Krisp page")
        ids = list(selected)
        for start in range(0, len(ids), 3):
            batch = ids[start : start + 3]
            tool = "krisp-get-multiple-documents"
            try:
                results = json.loads(command(tool, "--ids", ",".join(batch)))["structuredContent"][
                    "results"
                ]
            except json.JSONDecodeError:
                results = [
                    {"id": key, "document": command(tool, "--ids", key, output="text")}
                    for key in batch
                ]
            for row in results:
                key = row["id"]
                if key not in batch:
                    raise ValueError("Unexpected Krisp ID")
                doc = row.get("document") or ""
                section = re.search(r"(?m)^## Transcript(?: +\d+)?[ \t]*\r?$", doc)
                if not section:
                    continue
                text = re.split(
                    r"(?m)^# Recording Download Link\s*$", doc[section.start() :], maxsplit=1
                )[0].rstrip()
                if "\n" in text:
                    meeting = selected[key]
                    yield record(
                        key,
                        meeting.get("name"),
                        meeting["date"],
                        [text_file(text + "\n", "transcript.md")],
                    )
        if len(page) < 50 or all(m["date"][:10] < str(args.since) for m in page):
            return
    raise ValueError("Krisp page limit")
