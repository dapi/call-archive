import hashlib
import re
from pathlib import Path

from .common import file_media, read, record, text_file

TELEMOST_TIMESTAMP = re.compile(
    r"(?P<day>\d{2})\.(?P<month>\d{2})\.(?P<year>\d{2}) "
    r"(?P<hour>\d{2})-(?P<minute>\d{2})-(?P<second>\d{2})"
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def stable_local_key(path: Path, sha256: str) -> str:
    match = TELEMOST_TIMESTAMP.search(path.name)
    if match:
        values = match.groupdict()
        year = 2000 + int(values["year"])
        return (
            f"telemost-{year:04d}{values['month']}{values['day']}T"
            f"{values['hour']}{values['minute']}{values['second']}-msk-{sha256[:12]}"
        )
    stem = re.sub(r"[^a-z0-9]+", "-", path.stem.lower()).strip("-")[:48] or "recording"
    return f"{stem}-{sha256[:12]}"


def load(args, client):
    files = []
    if args.transcript:
        files.append(text_file(read(args.transcript).decode("utf-8-sig")))
    if args.file:
        files.append(file_media(args.file, "recording" + args.file.suffix.lower(), args))
    yield record(args.id, args.title, args.recorded_at, files)
