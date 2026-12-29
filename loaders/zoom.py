import os
import re
from contextlib import nullcontext
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from .collection import RangeUnavailable
from .common import download, media, moment, record, text_file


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


def _identifier(value):
    return isinstance(value, str) and bool(value) and value == value.strip() and "\0" not in value


def _started(row):
    try:
        return moment(row["start_time"])
    except (KeyError, TypeError, ValueError, OSError, OverflowError):
        return None


def _observe_page(rows, inventory, start, until, matches, total, on_page, *, has_more):
    # Zoom's envelope can be correct while one of its rows belongs to the
    # next interval. It cannot stand in for a meeting in the current one.
    observed = []
    misplaced = []
    new_ids = set()
    unknown = 0
    valid_dates = True
    for row in rows if isinstance(rows, list) else ():
        stamp = _started(row)
        if stamp is None:
            valid_dates = False
        elif not start <= date.fromisoformat(stamp[:10]) <= until:
            valid_dates = False
            misplaced.append((date.fromisoformat(stamp[:10]), row))
            continue
        observed.append(row)
        native = row.get("uuid") if isinstance(row, dict) else None
        if not _identifier(native):
            unknown += 1
        elif native not in inventory:
            new_ids.add(native)
    # Keep only evidence for our dates when the response covers another range.
    reported = total if matches else None
    # A token is independent evidence of another meeting. Persist that
    # lower bound before rejecting a contradictory total on this very page.
    observed_count = len(inventory) + len(new_ids) + unknown
    if matches and has_more:
        observed_count += 1
    minimum = max(reported or 0, observed_count)
    on_page(
        observed,
        window=(start, until),
        minimum=minimum,
        reported=reported,
        misplaced=misplaced,
        previous=inventory.keys(),
    )
    if not valid_dates:
        raise RangeUnavailable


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
            rows = page.get("meetings")
            token = page.get("next_page_token")
            if require_complete:
                matches = page.get("from", str(start)) == str(start) and page.get(
                    "to", str(until)
                ) == str(until)
                total = page.get("total_records")
                reported = total if matches and type(total) is int and 0 <= total < 2**63 else None
                if on_page is not None:
                    _observe_page(
                        rows,
                        inventory,
                        start,
                        until,
                        matches,
                        reported,
                        on_page,
                        has_more=isinstance(token, str) and bool(token),
                    )
                if not matches or not isinstance(rows, list):
                    raise RangeUnavailable
                if token is not None and not isinstance(token, str):
                    raise TypeError("Invalid Zoom page token")
                if token and token in seen:
                    raise RangeUnavailable
                if "total_records" in page:
                    if reported is None or expected not in (None, total):
                        raise RangeUnavailable
                    expected = total
                for meeting in rows:
                    identity = meeting.get("uuid") if isinstance(meeting, dict) else None
                    if not _identifier(identity) or identity in inventory:
                        raise RangeUnavailable
                    inventory[identity] = meeting
                if token and expected is not None and len(inventory) >= expected:
                    raise RangeUnavailable
                if not token and (
                    expected is None or len(inventory) != expected or (seen and not rows)
                ):
                    raise RangeUnavailable
            else:
                if not isinstance(rows, list):
                    raise TypeError("Invalid Zoom inventory")
                yield from rows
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
    speech = f.get("recording_type") == "audio_transcript"
    # Zoom can identify a transcript by recording_type alone, even when
    # file_type is explicitly null. Its ID still needs verification.
    if not speech:
        if not isinstance(kind, str):
            raise RangeUnavailable
        if not include_media or kind.lower() not in ("m4a", "mp4"):
            return None
    ident = f.get("id")
    if not _identifier(ident):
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
        kind = f.get("file_type")
        speech = f.get("recording_type") == "audio_transcript"
        if not speech and not _identifier(kind):
            return False
        ident = f.get("id")
        if ident is None and not speech and kind.upper() in ("CC", "TB"):
            continue
        if not _identifier(ident) or ident in seen:
            return False
        seen.add(ident)
    return True


def _file_minimum(meeting):
    count = meeting.get("recording_count")
    expected = count if type(count) is int and 0 <= count < 2**63 else 0
    # Count duplicate IDs once. Empty placeholders still require a real entry
    # on replay even if no count was supplied.
    files = meeting.get("recording_files")
    if not isinstance(files, list):
        return expected
    seen = set()
    unnamed = 0
    for f in files:
        ident = f.get("id") if isinstance(f, dict) else None
        if _identifier(ident):
            seen.add(ident)
        else:
            unnamed += 1
    return max(expected, len(seen) + unnamed)


def blank_id_repairs(entries):
    """Require exact operator-supplied names for blank or padded legacy IDs."""
    if not isinstance(entries, list) or not entries:
        raise ValueError("Expected a nonempty list")
    repairs = {}
    targets = {}
    for entry in entries:
        native, old, new = entry["uuid"], entry["old_name"], entry["id"]
        if not _identifier(native) or not _identifier(new) or not isinstance(old, str):
            raise ValueError("Invalid Zoom replacement")
        match = re.fullmatch(r"([^\0]+)\.(?:m4a|mp4)|subtitles-([^\0]+)\.vtt", old)
        if not match:
            raise ValueError("Invalid Zoom replacement")
        legacy_id = match[1] or match[2]
        if legacy_id == legacy_id.strip():
            raise ValueError("Expected whitespace around a legacy Zoom ID")
        # Earlier versions stored either exact names or one shared ID marker.
        # Distinct formats of the same ID may have separate replacements.
        group = repairs.setdefault(native, {}).setdefault(legacy_id, {})
        if old in group or targets.get((native, new), legacy_id) != legacy_id:
            raise ValueError("Ambiguous Zoom replacement")
        targets[native, new] = legacy_id
        group[old] = new
    return repairs


def _remember_files(
    page, include_media, remember, *, window, minimum, reported, previous, repairs=None
):
    # Keep identifiable files even when another entry on this page is malformed.
    files, complete, incomplete, resolved = [], [], [], []
    anonymous, candidates, days = [], [], []
    for row in page:
        meeting = row if isinstance(row, dict) else {}
        native = meeting.get("uuid")
        identified = _identifier(native)
        valid = _complete_list(meeting)
        recordings = meeting.get("recording_files")
        selected = set()
        if isinstance(recordings, list):
            for f in recordings:
                try:
                    name = _selected_name(f, include_media)
                except RangeUnavailable:
                    valid = False
                    continue
                if name is not None:
                    ident = f["id"]
                    selected.add(ident)
                    if identified:
                        files.append((native, name))
        stamp = _started(meeting)
        if identified and stamp:
            days.append((native, stamp[:10]))
        if not identified:
            anonymous.append((stamp, selected, _file_minimum(meeting)))
        elif valid:
            candidates.append((native, stamp, selected, len(recordings)))
            complete.append((native, len(recordings)))
            # Only a successfully verified selection may reconcile conflicting
            # formats, including old filename hashes and the ID-only marker.
            if repairs:
                for legacy_id, group in repairs.get(native, {}).items():
                    # No single format can clear the shared marker when the
                    # operator has specified several replacement files.
                    if selected.issuperset(group.values()):
                        resolved.extend((native, old) for old in group)
                        resolved.append((native, "\0" + legacy_id))
            for ident in selected:
                # Legacy checkpoints keyed unidentified files by exact dates.
                resolved.append((f"\0{window[0]}/{window[1]}", ident))
                for alias in (
                    f"{ident}.m4a",
                    f"{ident}.mp4",
                    f"subtitles-{ident}.vtt",
                    "\0" + ident,
                ):
                    resolved.append((native, alias))
        else:
            incomplete.append((native, _file_minimum(meeting)))
    remember(
        files,
        complete=complete,
        incomplete=incomplete,
        resolved_files=resolved,
        window=window,
        minimum=minimum,
        reported=reported,
        anonymous=anonymous,
        days=days,
        peers=set(previous).union(native for native, _ in complete + incomplete)
        if anonymous
        else (),
        candidates=candidates,
    )
    if anonymous or incomplete:
        raise RangeUnavailable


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

    def discovered(page, *, misplaced, **coverage):
        # Keep evidence for the full attempt without counting wrong-day rows
        # towards this particular window. Never import from the rejected page.
        left, right = getattr(remember, "bounds", (args.since, args.until))
        page.extend(row for day, row in misplaced if left <= day <= right)
        _remember_files(
            page, args.media, remember, repairs=getattr(args, "repairs", None), **coverage
        )

    for meeting in meetings(
        client,
        args.since,
        args.until,
        headers,
        require_complete=require_complete,
        on_page=discovered if remember is not None else None,
    ):
        if require_complete and not _complete_list(meeting):
            raise RangeUnavailable
        recordings = meeting.get("recording_files", [])
        selected = [(name, f) for f in recordings if (name := _selected_name(f, args.media))]
        with TemporaryDirectory() if args.stream and args.media else nullcontext() as folder:
            files, parts = [], []
            for name, f in sorted(
                selected, key=lambda pair: (pair[1].get("recording_start", ""), pair[1]["id"])
            ):
                if f.get("status") != "completed":
                    if require_complete:
                        raise RangeUnavailable
                    continue
                speech = f.get("recording_type") == "audio_transcript"
                output = Path(folder) / str(len(files)) if folder and not speech else None
                data = download(client, f["download_url"], trusted, headers, extra, output=output)
                if f.get("file_size") and (output.stat().st_size if output else len(data)) != int(
                    f["file_size"]
                ):
                    raise ValueError("Incomplete Zoom file")
                if speech:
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
                files.insert(
                    0, text_file("# Zoom transcript\n\n" + "\n".join(parts), "transcript.md")
                )
            if files:
                yield record(meeting["uuid"], meeting.get("topic"), meeting["start_time"], files)
