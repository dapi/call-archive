import base64
import hashlib
import json
import mimetypes
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import httpx

from archive.models import Import


def moment(value):
    if not value:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, UTC).isoformat()
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("Timezone required")
    return result.astimezone(UTC).isoformat()


def text_file(text, name="transcript.txt"):
    if not text.strip():
        raise ValueError("Empty transcript")
    return {"role": "transcript", "name": name, "text": text}


def limit():
    size = int(os.getenv("IMPORT_MAX_MIB", "128"))
    if size < 1:
        raise ValueError("Invalid size limit")
    return size * 1024 * 1024


def read(path: Path):
    if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= limit():
        raise ValueError("Missing or oversized file")
    return path.read_bytes()


def media(data, name):
    mime = {
        ".m4a": "audio/mp4",
        ".caf": "audio/x-caf",
        ".ogg": "audio/ogg",
        ".wav": "audio/wav",
    }.get(Path(name).suffix.lower(), mimetypes.guess_type(name)[0])
    if not data or len(data) > limit() or not mime or not mime.startswith(("audio/", "video/")):
        raise ValueError("Invalid media")
    return {
        "name": name,
        "role": mime.split("/")[0],
        "mime": mime,
        "base64_data": base64.b64encode(data).decode(),
    }


def download(client, url, allowed, headers=None, redirect_hosts=()):
    original = allowed
    for _ in range(5):
        target = httpx.URL(url)
        if (
            target.scheme != "https"
            or target.userinfo
            or target.port not in (None, 443)
            or not allowed(target.host)
        ):
            raise ValueError("Untrusted media location")
        with client.stream("GET", target, headers=headers) as response:
            if response.is_redirect:
                url = target.join(response.headers["location"])
                if url.host != target.host:
                    headers = {}

                    def allowed(host):
                        return original(host) or host in redirect_hosts

                continue
            response.raise_for_status()
            if int(response.headers.get("content-length", 0)) > limit():
                raise ValueError("Oversized download")
            data = bytearray()
            for chunk in response.iter_bytes(65536):
                if len(data) + len(chunk) > limit():
                    raise ValueError("Oversized download")
                data.extend(chunk)
            return bytes(data)
    raise ValueError("Too many redirects")


def run(args):
    # External CLIs have their own sessions. Do not pass archive or provider secrets.
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        in ("PATH", "HOME", "TMPDIR", "LANG", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")
    }
    return subprocess.run(args, capture_output=True, check=True, timeout=210, env=env).stdout


def record(native_id, title, recorded_at, artifacts):
    if not native_id:
        raise ValueError("Missing source identity")
    return {
        "native_id": str(native_id),
        "title": title or "",
        "recorded_at": moment(recorded_at),
        "artifacts": artifacts,
    }


def digest(payload):
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def submit(client, args, item):
    data = dict(item, authority=args.source, scope=args.scope, projects=sorted(set(args.project)))
    operation = "loader-" + digest(data)
    payload = Import(operation_id=operation, **data).model_dump(mode="json", exclude_none=True)
    if not args.apply:
        return "preview"
    result = client.post("import_call", json=payload).raise_for_status().json()
    key = result["call_id"]
    card = client.post("get_call", json={"key": key}).raise_for_status().json()
    saved = {(a["name"], a["role"], a["sha256"]): a["id"] for a in card["artifacts"]}
    for file in payload["artifacts"]:
        raw = file["text"].encode() if "text" in file else base64.b64decode(file["base64_data"])
        ident = saved[file["name"], file["role"], hashlib.sha256(raw).hexdigest()]
        if args.asr and not card["preferred"] and file["role"] in ("audio", "video"):
            client.post(
                "retranscribe", json={"key": key, "media_id": ident, "operation_id": "asr-" + ident}
            ).raise_for_status()
    return "verified"
