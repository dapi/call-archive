import json
import re

from .common import record, run, text_file


def command(tool, *args, output="json"):
    import os
    import subprocess
    import time

    attempts = max(1, int(os.getenv("KRISP_MAX_ATTEMPTS", "3")))
    timeout = int(os.getenv("KRISP_COMMAND_TIMEOUT_SECONDS", "210"))
    for attempt in range(1, attempts + 1):
        try:
            return run(
                ["krisp", "-t", "120000", tool, *args, "-o", output], timeout=timeout
            ).decode(errors="replace")
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
            if attempt == attempts or (
                isinstance(error, subprocess.CalledProcessError)
                and not re.search(
                    rb"socket connection was closed|network|timed out",
                    error.stderr or b"",
                    re.IGNORECASE,
                )
            ):
                raise
            time.sleep(attempt)


def search_meetings(since, until="9999-12-31"):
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
            if str(since) <= meeting["date"][:10] <= str(until):
                selected[key] = meeting
        if before == len(seen):
            raise ValueError("Repeated Krisp page")
        yield from selected.values()
        if len(page) < 50 or all(m["date"][:10] < str(since) for m in page):
            return
    raise ValueError("Krisp page limit")


def get_documents(ids):
    documents = {}
    if any(not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]{0,199}", key) for key in ids):
        raise ValueError("Invalid Krisp ID")
    for start in range(0, len(ids), 3):
        batch = ids[start : start + 3]
        tool = "krisp-get-multiple-documents"
        try:
            results = json.loads(command(tool, "--ids", ",".join(batch)))["structuredContent"][
                "results"
            ]
        except json.JSONDecodeError:
            results = [
                {"id": key, "document": command(tool, "--ids", key, output="text")} for key in batch
            ]
        for row in results:
            key = row["id"]
            if key not in batch:
                raise ValueError("Unexpected Krisp ID")
            documents[key] = row.get("document") or ""
    return documents


def extract_transcript(document):
    section = re.search(r"(?m)^## Transcript(?: +\d+)?[ \t]*\r?$", document)
    if not section:
        return None
    text = re.split(r"(?m)^# Recording Download Link\s*$", document[section.start() :], maxsplit=1)[
        0
    ].rstrip()
    return text + "\n" if "\n" in text else None


def load(args, client):
    from itertools import batched

    for batch in batched(search_meetings(args.since, args.until), 3):
        docs = get_documents([row["meeting_id"] for row in batch])
        for meeting in batch:
            key = meeting["meeting_id"]
            text = extract_transcript(docs.get(key, ""))
            if text:
                yield record(
                    key, meeting.get("name"), meeting["date"], [text_file(text, "transcript.md")]
                )
