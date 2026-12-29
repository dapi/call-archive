import os
import re
from datetime import timedelta

from .collection import RangeUnavailable
from .common import download, media, record, text_file


def transcript_from_vtt(raw: bytes) -> str:
    text = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    if not re.match(r"^WEBVTT(?:[ \t].*)?\n", text):
        raise ValueError("Zoom transcript is not WEBVTT")
    cues = []
    for block in re.split(r"\n[ \t]*\n", text):
        lines = block.splitlines()
        # Remove only cue IDs/header metadata. Preserve timestamps and every
        # utterance line, including numeric-only utterances and speaker tags.
        if lines and lines[0].startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue
        timing = next((i for i, line in enumerate(lines[:2]) if " --> " in line), None)
        if timing is not None and len(lines) > timing + 1:
            cues.append("\n".join(lines[timing:]))
    if not cues:
        raise ValueError("Zoom transcript has no speech cues")
    return "\n\n".join(cues) + "\n"


def meetings(client, start, end, headers, *, require_complete=False):
    def fetch(params):
        return (
            client.get(
                "https://api.zoom.us/v2/accounts/me/recordings", params=params, headers=headers
            )
            .raise_for_status()
            .json()
        )

    return iter_recordings(fetch, start, end, require_complete=require_complete)


def iter_recordings(fetch_page, start, end, *, require_complete=False):
    while start <= end:
        until = min(end, start + timedelta(days=27))
        params = {"from": str(start), "to": str(until), "page_size": 300}
        seen = set()
        # Zoom page tokens expire after 15 minutes. In regular mode gather
        # metadata for just this window before downloading or submitting files.
        inventory = {}
        expected = None
        while True:
            page = fetch_page(dict(params))
            if not isinstance(page.get("meetings"), list):
                raise TypeError("Invalid Zoom inventory")
            token = page.get("next_page_token")
            if require_complete:
                if page.get("from", str(start)) != str(start) or page.get("to", str(until)) != str(
                    until
                ):
                    raise RangeUnavailable
                if token is not None and not isinstance(token, str):
                    raise TypeError("Invalid Zoom page token")
                if token and token in seen:
                    raise RangeUnavailable
                if "total_records" in page:
                    total = page["total_records"]
                    if type(total) is not int or total < 0 or expected not in (None, total):
                        raise RangeUnavailable
                    expected = total
                for meeting in page["meetings"]:
                    identity = meeting["uuid"]
                    if not isinstance(identity, str) or not identity or identity in inventory:
                        raise RangeUnavailable
                    inventory[identity] = meeting
                if expected is not None and len(inventory) > expected:
                    raise RangeUnavailable
                if not token and (expected is None or len(inventory) != expected):
                    raise RangeUnavailable
            else:
                yield from page["meetings"]
            if not token:
                break
            if token in seen:
                raise ValueError("Repeated Zoom page")
            seen.add(token)
            params["next_page_token"] = token
        yield from inventory.values()
        start = until + timedelta(days=1)


def load(args, client, *, require_complete=False):
    token = os.getenv("ZOOM_ACCESS_TOKEN")
    if not token:
        token = (
            client.post(
                "https://zoom.us/oauth/token",
                auth=(os.environ["ZOOM_CLIENT_ID"], os.environ["ZOOM_CLIENT_SECRET"]),
                data={
                    "grant_type": "account_credentials",
                    "account_id": os.environ["ZOOM_ACCOUNT_ID"],
                },
            )
            .raise_for_status()
            .json()["access_token"]
        )
    headers = {"Authorization": "Bearer " + token}

    def trusted(host):
        return host in ("zoom.us", "zoom.com") or host.endswith((".zoom.us", ".zoom.com"))

    extra = set(os.getenv("ZOOM_DOWNLOAD_HOSTS", "").split(",")) - {""}
    for meeting in meetings(
        client, args.since, args.until, headers, require_complete=require_complete
    ):
        files, parts = [], []
        recordings = (
            meeting["recording_files"] if require_complete else meeting.get("recording_files", [])
        )
        if require_complete:
            if not isinstance(recordings, list):
                raise TypeError("Invalid Zoom recording files")
            if "recording_count" in meeting:
                count = meeting["recording_count"]
                if type(count) is not int or count != len(recordings):
                    raise RangeUnavailable
        # Count all files, then filter before sorting: CC and TB have no id.
        selected = (
            f
            for f in recordings
            if f.get("recording_type") == "audio_transcript"
            or (args.media and f.get("file_type", "").lower() in ("m4a", "mp4"))
        )
        for f in sorted(selected, key=lambda x: (x.get("recording_start", ""), x["id"])):
            kind = f.get("file_type", "").lower()
            speech = f.get("recording_type") == "audio_transcript"
            if f.get("status") != "completed":
                if require_complete:
                    raise RangeUnavailable
                continue
            data = download(client, f["download_url"], trusted, headers, extra)
            if f.get("file_size") and len(data) != int(f["file_size"]):
                raise ValueError("Incomplete Zoom file")
            if speech:
                vtt = data.decode("utf-8-sig")
                parts.append(transcript_from_vtt(data))
                files.append(
                    dict(
                        text_file(vtt, f"subtitles-{f['id']}.vtt"),
                        role="subtitles",
                        mime="text/vtt",
                    )
                )
            else:
                files.append(media(data, f"{f['id']}.{kind}"))
        if parts:
            files.insert(0, text_file("# Zoom transcript\n\n" + "\n".join(parts), "transcript.md"))
        if files:
            yield record(meeting["uuid"], meeting.get("topic"), meeting["start_time"], files)
