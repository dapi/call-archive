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


def meetings(client, start, end, headers, *, require_complete=False, on_page=None):
    def fetch(params):
        return (
            client.get(
                "https://api.zoom.us/v2/accounts/me/recordings", params=params, headers=headers
            )
            .raise_for_status()
            .json()
        )

    return iter_recordings(fetch, start, end, require_complete=require_complete, on_page=on_page)


def iter_recordings(fetch_page, start, end, *, require_complete=False, on_page=None):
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
                # Even a broken continuation token must not discard known files.
                if on_page is not None:
                    on_page(page["meetings"])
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


def _selected_name(f, include_media):
    # Use the same stable, ID-based name for discovery and archive verification.
    # CC and TB do not have IDs and are never selected.
    if not isinstance(f, dict):
        raise RangeUnavailable
    kind = f.get("file_type", "")
    if not isinstance(kind, str):
        raise RangeUnavailable
    speech = f.get("recording_type") == "audio_transcript"
    if not (speech or include_media and kind.lower() in ("m4a", "mp4")):
        return None
    ident = f.get("id")
    if not isinstance(ident, str) or not ident:
        raise RangeUnavailable
    return f"subtitles-{ident}.vtt" if speech else f"{ident}.{kind.lower()}"


def _complete_list(meeting):
    files = meeting.get("recording_files")
    if not isinstance(files, list):
        return False
    count = meeting.get("recording_count", len(files))
    if type(count) is not int or count != len(files):
        return False
    # Check the provider ID before filtering or deriving filenames. CC and TB
    # entries can legitimately omit IDs and still count towards the total.
    seen = set()
    for f in files:
        if not isinstance(f, dict):
            return False
        ident = f.get("id")
        if ident is None:
            continue
        if not isinstance(ident, str) or not ident.strip() or ident in seen:
            return False
        seen.add(ident)
    return True


def load(args, client, *, require_complete=False, remember=None):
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

    def discovered(page):
        # Keep identifiable files even when another entry on this page is malformed.
        files, complete, incomplete, resolved_files = [], [], [], []
        missing_uuid = False
        for meeting in page:
            native = meeting.get("uuid") if isinstance(meeting, dict) else None
            if not isinstance(native, str) or not native:
                missing_uuid = True
                continue
            valid = _complete_list(meeting)
            recordings = meeting.get("recording_files")
            selected = {}
            if isinstance(recordings, list):
                for f in recordings:
                    try:
                        name = _selected_name(f, args.media)
                    except RangeUnavailable:
                        valid = False
                        continue
                    if name is not None:
                        ident = f["id"]
                        # A repeated ID may have contradictory formats. Keep
                        # one obligation by source ID instead of inventing two
                        # archive filenames. A NUL cannot start an archive name.
                        if ident in selected:
                            selected[ident] = "\0" + ident
                        else:
                            selected[ident] = name
            files.extend((native, name) for name in selected.values())
            if valid:
                complete.append((native, len(recordings)))
                resolved_files.extend((native, "\0" + ident) for ident in selected)
            else:
                count = meeting.get("recording_count")
                expected = count if type(count) is int and 0 <= count < 2**63 else 0
                incomplete.append((native, expected))
        remember(files, complete=complete, incomplete=incomplete, resolved_files=resolved_files)
        if missing_uuid or incomplete:
            raise RangeUnavailable

    for meeting in meetings(
        client,
        args.since,
        args.until,
        headers,
        require_complete=require_complete,
        on_page=discovered if remember is not None else None,
    ):
        files, parts = [], []
        if require_complete and not _complete_list(meeting):
            raise RangeUnavailable
        recordings = meeting.get("recording_files", [])
        selected = [(name, f) for f in recordings if (name := _selected_name(f, args.media))]
        for name, f in sorted(
            selected, key=lambda pair: (pair[1].get("recording_start", ""), pair[1]["id"])
        ):
            if f.get("status") != "completed":
                if require_complete:
                    raise RangeUnavailable
                continue
            data = download(client, f["download_url"], trusted, headers, extra)
            if f.get("file_size") and len(data) != int(f["file_size"]):
                raise ValueError("Incomplete Zoom file")
            if f.get("recording_type") == "audio_transcript":
                vtt = data.decode("utf-8-sig")
                parts.append(transcript_from_vtt(data))
                files.append(
                    dict(
                        text_file(vtt, name),
                        role="subtitles",
                        mime="text/vtt",
                    )
                )
            else:
                files.append(media(data, name))
        if parts:
            files.insert(0, text_file("# Zoom transcript\n\n" + "\n".join(parts), "transcript.md"))
        if files:
            yield record(meeting["uuid"], meeting.get("topic"), meeting["start_time"], files)
