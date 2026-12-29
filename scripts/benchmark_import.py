"""Synthetic mixed-load benchmark. Run as `uv run python -m scripts.benchmark_import`."""

import argparse
import base64
import hashlib
import json
import math
import os
import random
import subprocess
import sys
import tempfile
import threading
import time
from concurrent import futures
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
from psycopg import sql

TOKEN = "synthetic-benchmark-only-not-a-secret"
TEXT = "Синтетический маяк измеряет нагрузку на архив.\n" * 200
BLOCK = bytes(1024**2)


def blocks(mib):
    for _ in range(mib):
        yield BLOCK


def paired_media(case, index, mib):
    # Generate outside the timed phase. Both transports receive identical bytes.
    rng = random.Random(f"{case}/{index}")
    return tuple(rng.randbytes(len(BLOCK)) for _ in range(mib))


def serve(args):
    import anyio
    import uvicorn
    from fastapi import HTTPException, Request

    from archive import api, asr, media, search

    activity = {"upload": 0, "index": 0, "asr": 0}
    lock = threading.Lock()
    mixed = threading.Event()
    vector = json.dumps([1.0] + [0.0] * 1023)
    size = args.media_mib * len(BLOCK)
    digest = hashlib.sha256()
    for block in blocks(args.media_mib):
        digest.update(block)
    expected = digest.hexdigest()
    objects = Path(args.objects)
    preloaded = objects / "preloaded"
    if args.mode == "locator":
        with preloaded.open("wb") as target:
            for block in blocks(args.media_mib):
                target.write(block)

    class SyntheticS3:
        def get_object(self, *, Bucket, Key, VersionId):
            assert Bucket == "synthetic" and VersionId == "1"
            name = Key.removeprefix("sources/")
            assert name == "preloaded" or uuid4_hex(name)
            delay("upload", args.upload_delay)
            return {"Body": (objects / name).open("rb"), "VersionId": "1"}

    def uuid4_hex(name):
        return len(name) == 32 and all(c in "0123456789abcdef" for c in name)

    @contextmanager
    def active(kind):
        with lock:
            activity[kind] += 1
        try:
            yield
        finally:
            with lock:
                activity[kind] -= 1

    def delay(kind, seconds):
        with active(kind):
            time.sleep(seconds)

    @contextmanager
    def transfer():
        with active("upload"):
            yield
            with lock:
                activity["writes"] += 1

    if args.minio_port:
        activity["writes"] = 0
        verify = media.verified_object
        make_client = media.s3

        def measured_client():
            client = make_client()
            put = client.upload_fileobj

            def measured_put(*a, **kw):
                with transfer():
                    return put(*a, **kw)

            client.upload_fileobj = measured_put
            return client

        media.s3 = measured_client

        def verify_minio(locator, sha, length):
            with active("verify"):
                return verify(locator, sha, length)

        activity["verify"] = 0
        media.verified_object = verify_minio
    else:
        media.s3 = SyntheticS3

    def upload(stream, sha, size):
        assert media.checksum(stream) == (sha, size)
        delay("upload", args.upload_delay if size > 1 else 0)
        return {"uri": f"s3://synthetic/sources/{sha}", "version_id": "1"}

    def embed(texts, task):
        if task == "passage":
            delay("index", args.mixed_index_delay if mixed.is_set() else args.index_delay)
        else:
            time.sleep(0.01)
        return [vector] * len(texts)

    def transcribe(row):
        delay("asr", args.asr_delay)
        return TEXT

    if not args.minio_port:
        media.upload = upload
    search.embed = embed
    asr.transcribe = transcribe

    @api.app.put("/benchmark-stream")
    async def stage_stream(request: Request):
        # Benchmark-only staging. The normal API verifies the resulting object via its
        # locator. This route is never shipped in archive.api.
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            raise HTTPException(401)
        if args.minio_port:
            digest = request.headers["X-Benchmark-SHA256"] if args.case_id else expected
            with transfer():
                return await stream_minio(request, media.s3, size, digest)
        name = uuid4().hex
        received = 0
        sha = hashlib.sha256()
        async with await anyio.open_file(objects / name, "xb") as stream:
            async for part in request.stream():
                received += len(part)
                if received > size:
                    raise HTTPException(413)
                sha.update(part)
                await stream.write(part)
        if (sha.hexdigest(), received) != (expected, size):
            raise HTTPException(422)
        return {"uri": f"s3://synthetic/sources/{name}", "version_id": "1"}

    @api.app.post("/benchmark-mixed")
    async def start_mixed():
        mixed.set()

    @api.app.get("/benchmark-metrics")
    async def metrics():
        stats = api.app.state.pool.get_stats()
        with lock:
            return {
                **activity,
                "busy": stats["pool_size"] - stats["pool_available"],
                "pool_max": stats["pool_max"],
                "waiting": stats["requests_waiting"],
            }

    uvicorn.run(api.app, host="127.0.0.1", port=args.port, access_log=False, log_level="error")


async def stream_minio(request, client_factory, size, expected):
    import anyio
    from fastapi import HTTPException

    client = await anyio.to_thread.run_sync(client_factory)
    key = f"sources/{uuid4().hex}"
    locator = {"Bucket": os.environ["S3_BUCKET"], "Key": key}

    async def s3_call(method, **kwargs):
        return await anyio.to_thread.run_sync(lambda: getattr(client, method)(**locator, **kwargs))

    upload = await s3_call("create_multipart_upload")
    upload_id = upload["UploadId"]
    parts, buffer, sha = [], bytearray(), hashlib.sha256()
    received = 0
    part_size = 8 * len(BLOCK)

    async def flush():
        number = len(parts) + 1
        result = await s3_call("upload_part", UploadId=upload_id, PartNumber=number, Body=buffer)
        parts.append({"PartNumber": number, "ETag": result["ETag"]})
        buffer.clear()

    complete = False
    try:
        async for chunk in request.stream():
            received += len(chunk)
            if received > size:
                raise HTTPException(413)
            sha.update(chunk)
            view = memoryview(chunk)
            while view:
                take = part_size - len(buffer)
                buffer.extend(view[:take])
                view = view[take:]
                if len(buffer) == part_size:
                    await flush()
        if (sha.hexdigest(), received) != (expected, size):
            raise HTTPException(422)
        if buffer:
            await flush()
        result = await s3_call(
            "complete_multipart_upload", UploadId=upload_id, MultipartUpload={"Parts": parts}
        )
        complete = True
        version = result.get("VersionId")
        if not version or version == "null":
            raise RuntimeError("Benchmark MinIO bucket must be versioned")
        return {"uri": f"s3://{locator['Bucket']}/{key}", "version_id": version}
    finally:
        if not complete:
            with anyio.CancelScope(shield=True):
                await s3_call("abort_multipart_upload", UploadId=upload_id)


def percentile(values, fraction):
    return sorted(values)[math.ceil(len(values) * fraction) - 1]


def wait_for(check, timeout=45):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.1)
    raise RuntimeError("Synthetic service or workload did not become ready")


def benchmark(args, dsn, objects):
    env = {
        **os.environ,
        "DATABASE_URL": dsn,
        "ASR_URL": "synthetic",
        "JINA_URL": "synthetic",
        "S3_BUCKET": "synthetic",
        "S3_READ_PREFIXES": "[]",
    }
    if args.minio_port:
        env.update(
            S3_ENDPOINT=f"http://127.0.0.1:{args.minio_port}",
            AWS_ACCESS_KEY_ID="synthetic-minio",
            AWS_SECRET_ACCESS_KEY="synthetic-benchmark-password",
            AWS_SESSION_TOKEN="",
            AWS_SECURITY_TOKEN="",
            AWS_CONFIG_FILE=os.devnull,
            AWS_SHARED_CREDENTIALS_FILE=os.devnull,
            AWS_EC2_METADATA_DISABLED="true",
            NO_PROXY="127.0.0.1,localhost",
            no_proxy="127.0.0.1,localhost",
        )
    for name in ("MAX_REQUEST_BYTES", "IMPORT_CONCURRENCY", "LEGACY_ZOOM_KEYS"):
        env.pop(name, None)
    env["IDENTITIES"] = json.dumps(
        [
            {
                "actor": "benchmark",
                "token": TOKEN,
                "personal": True,
                "permissions": ["read", "import", "asr", "migrate"],
            }
        ]
    )
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "scripts.benchmark_import",
            *sys.argv[1:],
            "--serve",
            "--objects",
            objects,
        ],
        env=env,
    )
    try:
        with httpx.Client(
            base_url=f"http://127.0.0.1:{args.port}",
            trust_env=False,
            headers={"Authorization": f"Bearer {TOKEN}"},
            timeout=30,
        ) as client:
            overloads = []

            def post(op, **payload):
                deadline = time.monotonic() + 90
                while True:
                    response = client.post(f"/v1/{op}", json=payload)
                    if op != "import_call" or response.status_code != 429:
                        return response.raise_for_status().json()
                    overloads.append(1)
                    if time.monotonic() >= deadline:
                        response.raise_for_status()
                    time.sleep(int(response.headers["Retry-After"]))

            def ready():
                if server.poll() is not None:
                    raise RuntimeError("Synthetic API exited")
                try:
                    return client.get("/ready").is_success
                except httpx.ConnectError:
                    return False

            def payload_for(key, **source):
                artifacts = [{"role": "transcript", "name": "text.txt", "text": TEXT}]
                if source:
                    artifacts.append(
                        {"role": "audio", "name": "audio.wav", "mime": "audio/wav", **source}
                    )
                return {
                    "operation_id": key,
                    "authority": "synthetic",
                    "native_id": key,
                    "artifacts": artifacts,
                }

            def ingest(key, **source):
                return post("import_call", **payload_for(key, **source))

            def queue(ident, result):
                post(
                    "retranscribe",
                    operation_id=ident,
                    key=result["call_id"],
                    media_id=result["added"][1],
                )

            def phase(workload=None):
                searches, samples, rss_samples = [], [], []
                windows = []
                started = time.monotonic()
                stop = threading.Event()

                def sample():
                    while not stop.is_set():
                        row = client.get("/benchmark-metrics").raise_for_status().json()
                        samples.append(row)
                        stop.wait(0.05)

                def sample_rss():
                    while not stop.is_set():
                        rss = subprocess.check_output(["ps", "-o", "rss=", "-p", str(server.pid)])
                        rss_samples.append(int(rss))
                        stop.wait(0.05)

                with futures.ThreadPoolExecutor(max_workers=args.parallel + 2) as workers:
                    sampler = workers.submit(sample)
                    memory_sampler = workers.submit(sample_rss)
                    load = (
                        [workers.submit(workload, i) for i in range(args.parallel)]
                        if workload
                        else []
                    )
                    try:
                        for _ in range(args.searches):
                            start = time.monotonic()
                            post("search_calls", query="синтетический маяк", limit=5)
                            searches.append((start, time.monotonic()))
                        for job in load:
                            windows.extend(job.result())
                    finally:
                        stop.set()
                        sampler.result()
                        memory_sampler.result()
                latencies = [(end - start) * 1000 for start, end in searches]
                during = [
                    (end - start) * 1000
                    for start, end in searches
                    if any(start < b and end > a for a, b in windows)
                ]
                extra = {}
                if windows:
                    if args.case_id and max(a for a, _ in windows) >= min(b for _, b in windows):
                        raise RuntimeError("Paired imports did not overlap")
                    if not during:
                        raise RuntimeError("No searches overlapped imports")
                    extra = {
                        "import_seconds": [round(b - a, 3) for a, b in windows],
                        "import_span_seconds": round(
                            max(b for _, b in windows) - min(a for a, _ in windows), 3
                        ),
                        "overlap_searches": len(during),
                        "overlap_p95_ms": round(percentile(during, 0.95), 1),
                        "overlap_p99_ms": round(percentile(during, 0.99), 1),
                    }
                return {
                    **extra,
                    "phase_seconds": round(time.monotonic() - started, 2),
                    "import_429": len(overloads),
                    "searches": len(latencies),
                    "search_p95_ms": round(percentile(latencies, 0.95), 1),
                    "search_p99_ms": round(percentile(latencies, 0.99), 1),
                    "rss_peak_mib": round(max(rss_samples) / 1024, 1),
                    "pool_busy_peak": max(s["busy"] for s in samples),
                    "pool_capacity": samples[0]["pool_max"],
                    "pool_waiting_peak": max(s["waiting"] for s in samples),
                    "parallel_uploads_peak": max(s["upload"] for s in samples),
                    "parallel_verifications_peak": max(s.get("verify", 0) for s in samples),
                    "two_uploads_with_index_asr_samples": sum(
                        bool(s["upload"] >= 2 and s["asr"] and s["index"]) for s in samples
                    ),
                    "all_three_active_samples": sum(
                        bool(s["upload"] and s["asr"] and s["index"]) for s in samples
                    ),
                }

            wait_for(ready)
            for i in range(args.seed):
                ingest(f"seed-{i}")
            wait_for(lambda: not post("index_status")["pending"])
            idle = phase()
            # Buffered client payload is in this driver process, not the measured API RSS.
            binary = None
            if args.mode == "base64" and not args.case_id:
                binary = base64.b64encode(bytes(args.media_mib * len(BLOCK))).decode()
            sha = hashlib.sha256()
            for block in blocks(args.media_mib):
                sha.update(block)
            prepared, hashes = [], []
            if args.case_id:
                for i in range(args.parallel):
                    chunks = paired_media(args.case_id, i, args.media_mib)
                    digest = hashlib.sha256()
                    for chunk in chunks:
                        digest.update(chunk)
                    hashes.append(digest.hexdigest())
                    if args.mode == "base64":
                        payload = payload_for(
                            f"load-{i}-0",
                            base64_data=base64.b64encode(b"".join(chunks)).decode(),
                            sha256=hashes[-1],
                        )
                        prepared.append(
                            client.build_request("POST", "/v1/import_call", json=payload)
                        )
                        del payload
                    else:
                        prepared.append(chunks)
                    del chunks
            client.post("/benchmark-mixed").raise_for_status()
            seed = ingest("asr-seed", base64_data="AA==")
            queue("asr-seed-job", seed)

            def background_active():
                activity = client.get("/benchmark-metrics").raise_for_status().json()
                return activity["asr"] and (not args.minio_port or activity["index"])

            wait_for(background_active)

            before = client.get("/benchmark-metrics").raise_for_status().json().get("writes", 0)
            barrier = threading.Barrier(args.parallel, timeout=30)

            def mixed_worker(i):
                windows = []
                barrier.wait()
                for n in range(args.imports):
                    key = f"load-{i}-{n}"
                    started = time.monotonic()
                    if args.mode == "base64":
                        if args.case_id:
                            result = client.send(prepared[i]).raise_for_status().json()
                        else:
                            result = ingest(key, base64_data=binary)
                    else:
                        locator = {"uri": "s3://synthetic/sources/preloaded", "version_id": "1"}
                        expected = hashes[i] if args.case_id else sha.hexdigest()
                        if args.mode == "stream":
                            locator = (
                                client.put(
                                    "/benchmark-stream",
                                    content=iter(prepared[i])
                                    if args.case_id
                                    else blocks(args.media_mib),
                                    headers={
                                        "Content-Type": "application/octet-stream",
                                        "X-Benchmark-SHA256": expected,
                                    },
                                )
                                .raise_for_status()
                                .json()
                            )
                        result = ingest(
                            key, locator=locator, sha256=expected, size=args.media_mib * len(BLOCK)
                        )
                    windows.append((started, time.monotonic()))
                    queue("asr-" + key, result)
                return windows

            mixed = phase(mixed_worker)
            if args.minio_port:
                after = client.get("/benchmark-metrics").raise_for_status().json()["writes"]
                mixed["minio_writes"] = after - before
                if after - before != args.parallel * args.imports:
                    raise RuntimeError("Missing MinIO writes. Use a fresh case ID or bucket.")
            print(
                json.dumps(
                    {
                        "mode": args.mode,
                        "case": args.case_id,
                        "sha256": hashes,
                        "idle": idle,
                        "mixed": mixed,
                    },
                    indent=2,
                )
            )
            if not mixed["all_three_active_samples"]:
                raise RuntimeError("No overlap sampled; increase the synthetic delay or workload")
            if (
                args.minio_port
                and not args.case_id
                and args.parallel >= 2
                and not mixed["two_uploads_with_index_asr_samples"]
            ):
                raise RuntimeError("No simultaneous MinIO uploads alongside indexing and ASR")
    finally:
        server.terminate()
        try:
            server.wait(timeout=20)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("base64", "stream", "locator"), default="base64")
    parser.add_argument("--minio-port", type=int, help="Use disposable loopback MinIO")
    parser.add_argument(
        "--case-id", help="Deterministic paired MinIO input set, one file per worker"
    )
    parser.add_argument("--objects", help=argparse.SUPPRESS)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--db-port", required=True, type=int)
    for name, default in (
        ("parallel", 8),
        ("media-mib", 8),
        ("imports", 3),
        ("searches", 80),
        ("seed", 30),
    ):
        parser.add_argument("--" + name, type=int, default=default)
    for name, default in (("upload-delay", 0.35), ("index-delay", 0.25), ("asr-delay", 8.0)):
        parser.add_argument("--" + name, type=float, default=default)
    parser.add_argument("--mixed-index-delay", type=float, help="Override index delay after warmup")
    parser.add_argument("--serve", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.minio_port and args.mode == "locator":
        parser.error("--minio-port supports base64 and stream")
    if args.minio_port and args.mode == "base64" and not args.case_id:
        parser.error("MinIO base64 requires --case-id to avoid deduplication")
    if args.case_id and (not args.minio_port or args.imports != 1 or args.parallel != 2):
        parser.error("--case-id requires --minio-port --parallel 2 --imports 1")
    if args.mixed_index_delay is None:
        args.mixed_index_delay = args.index_delay
    if args.serve:
        serve(args)
        return
    dsn = (
        f"host=127.0.0.1 port={args.db_port} dbname=archive_test user=postgres "
        "password=synthetic connect_timeout=3"
    )
    schema = "benchmark_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as db:
        db.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
        db.execute(sql.SQL("CREATE SCHEMA {} ").format(sql.Identifier(schema)))
        try:
            with tempfile.TemporaryDirectory(dir=Path.cwd(), prefix=".benchmark-objects-") as temp:
                benchmark(args, dsn + f" options='-c search_path={schema},public'", temp)
        finally:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


if __name__ == "__main__":
    main()
