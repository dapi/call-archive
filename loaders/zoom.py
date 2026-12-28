import os
import re
from datetime import timedelta

from .common import download, media, record, text_file


def meetings(client, start, end, headers):
    while start <= end:
        until = min(end, start + timedelta(days=27))
        params = {"from": str(start), "to": str(until), "page_size": 300}
        seen = set()
        while True:
            page = (
                client.get(
                    "https://api.zoom.us/v2/accounts/me/recordings", params=params, headers=headers
                )
                .raise_for_status()
                .json()
            )
            yield from page["meetings"]
            token = page.get("next_page_token")
            if not token:
                break
            if token in seen:
                raise ValueError("Repeated Zoom page")
            seen.add(token)
            params["next_page_token"] = token
        start = until + timedelta(days=1)


def load(args, client):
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
    for meeting in meetings(client, args.since, args.until, headers):
        files, parts = [], []
        for f in sorted(
            meeting.get("recording_files", []),
            key=lambda x: (x.get("recording_start", ""), x["id"]),
        ):
            kind = f.get("file_type", "").lower()
            speech = f.get("recording_type") == "audio_transcript"
            if f.get("status") != "completed" or not (
                speech or args.media and kind in ("m4a", "mp4")
            ):
                continue
            data = download(client, f["download_url"], trusted, headers, extra)
            if f.get("file_size") and len(data) != int(f["file_size"]):
                raise ValueError("Incomplete Zoom file")
            if speech:
                vtt = data.decode("utf-8-sig")
                if not vtt.startswith("WEBVTT") or " --> " not in vtt:
                    raise ValueError("Invalid Zoom transcript")
                cues = []
                for block in re.split(r"\n[ \t]*\n", vtt.replace("\r\n", "\n").replace("\r", "\n")):
                    lines = block.splitlines()
                    if not lines or lines[0].startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
                        continue
                    for i, line in enumerate(lines[:2]):
                        if " --> " in line and len(lines) > i + 1:
                            cues.append("\n".join(lines[i:]))
                            break
                if not cues:
                    raise ValueError("Missing Zoom cues")
                parts.append("\n\n".join(cues) + "\n")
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
