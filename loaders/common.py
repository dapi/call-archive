import base64
import hashlib
import io
import json
import mimetypes
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path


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


def check_file(path: Path):
    if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= limit():
        raise ValueError("Missing or oversized file")


def read(path: Path):
    check_file(path)
    return path.read_bytes()


def chunks(path):
    check_file(path)
    with path.open("rb") as source:
        yield from iter(lambda: source.read(1024 * 1024), b"")


def media(data, name):
    mime = {
        ".m4a": "audio/mp4",
        ".caf": "audio/x-caf",
        ".ogg": "audio/ogg",
        ".wav": "audio/wav",
    }.get(Path(name).suffix.lower(), mimetypes.guess_type(name)[0])
    if not mime or not mime.startswith(("audio/", "video/")):
        raise ValueError("Invalid media")
    if isinstance(data, Path):
        check_file(data)
        return {"name": name, "role": mime.split("/")[0], "mime": mime, "_source": data}
    if not data or len(data) > limit():
        raise ValueError("Invalid media")
    return {
        "name": name,
        "role": mime.split("/")[0],
        "mime": mime,
        "base64_data": base64.b64encode(data).decode(),
    }


def file_media(path, name, args):
    return media(path if args.stream else read(path), name)


def download(client, url, allowed, headers=None, redirect_hosts=(), *, output=None):
    import httpx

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
            with output.open("xb") if output else io.BytesIO() as data:
                for chunk in response.iter_bytes(65536):
                    if data.tell() + len(chunk) > limit():
                        raise ValueError("Oversized download")
                    data.write(chunk)
                return output if output else data.getvalue()
    raise ValueError("Too many redirects")


def run(args, *, timeout=210):
    # External CLIs have their own sessions. Do not pass archive or provider secrets.
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        in ("PATH", "HOME", "TMPDIR", "LANG", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")
    }
    return subprocess.run(args, capture_output=True, check=True, timeout=timeout, env=env).stdout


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


def identity(args, native_id):
    if not args.legacy_identity:
        return args.source, args.scope, native_id
    if args.source == "voice-memos":
        return "local", "", "voice-memo-" + native_id.lower()
    return args.source, "saved-messages" if args.source == "telegram" else "", native_id


def artifact_sha(file):
    if "sha256" in file:
        return file["sha256"]
    raw = file["text"].encode() if "text" in file else base64.b64decode(file["base64_data"])
    return hashlib.sha256(raw).hexdigest()


def submit(client, args, item):
    from archive.models import Import

    authority, scope, native = identity(args, item["native_id"])
    data = dict(
        item, authority=authority, scope=scope, native_id=native, projects=sorted(set(args.project))
    )
    # Paths never enter the operation ID, request JSON or archive metadata.
    sources = {}
    data["artifacts"] = [dict(f) for f in data["artifacts"]]
    for i, file in enumerate(data["artifacts"]):
        if "_source" not in file:
            continue
        path = sources[i] = file.pop("_source")
        sha = hashlib.sha256()
        size = 0
        for chunk in chunks(path):
            sha.update(chunk)
            size += len(chunk)
            if size > limit():
                raise ValueError("Oversized file")
        file.update(sha256=sha.hexdigest(), size=size)
    if args.legacy_identity and args.apply:
        # Keep names of identical media from historical exporters. Only look up
        # the explicit source namespace. API authorization still applies.
        from urllib.parse import quote

        key = "/".join(quote(x, safe="") for x in (authority, scope, native) if x)
        if authority == "zoom":
            key = "zoom/" + native.rstrip("=").replace("+", "-").replace("/", "_")
        response = client.post("get_call", json={"key": key})
        if response.status_code != 404:
            card = response.raise_for_status().json()
            names = {(a["role"], a["sha256"]): a["name"] for a in card["artifacts"]}
            files = []
            for f in data["artifacts"]:
                name = names.get((f["role"], artifact_sha(f)), f["name"])
                files.append(dict(f, name=name))
            data["artifacts"] = files
    operation = "loader-" + digest(data)
    for i in sources:
        # Validate the complete manifest before any PUT, including in offline preview.
        data["artifacts"][i]["upload_id"] = "00000000-0000-0000-0000-000000000000"
    payload = Import(operation_id=operation, **data).model_dump(mode="json", exclude_none=True)
    if not args.apply:
        return "preview"
    for i, path in sources.items():
        file = payload["artifacts"][i]
        receipt = (
            client.put(
                "uploads",
                content=chunks(path),
                headers={
                    "Content-Type": "application/octet-stream",
                    "X-Content-Size": str(file["size"]),
                    "X-Content-SHA256": file["sha256"],
                },
            )
            .raise_for_status()
            .json()
        )
        if receipt["sha256"] != file["sha256"] or receipt["size"] != file["size"]:
            raise ValueError("Upload verification failed")
        file["upload_id"] = receipt["upload_id"]
    result = client.post("import_call", json=payload).raise_for_status().json()
    key = result["call_id"]
    card = client.post("get_call", json={"key": key}).raise_for_status().json()
    saved = {(a["name"], a["role"], a["sha256"]): a["id"] for a in card["artifacts"]}
    for file in payload["artifacts"]:
        ident = saved[file["name"], file["role"], artifact_sha(file)]
        if args.asr and not card["preferred"] and file["role"] in ("audio", "video"):
            client.post(
                "retranscribe", json={"key": key, "media_id": ident, "operation_id": "asr-" + ident}
            ).raise_for_status()
    return "verified"
