"""Synthetic mixed-load benchmark. Run as `uv run python -m scripts.benchmark_import`."""

import argparse
import base64
import json
import math
import os
import subprocess
import sys
import threading
import time
from concurrent import futures
from uuid import uuid4

import httpx
import psycopg
from psycopg import sql

TOKEN = "synthetic-benchmark-only-not-a-secret"
TEXT = "Синтетический маяк измеряет нагрузку на архив.\n" * 200


def serve(args):
    import uvicorn

    from archive import api, asr, media, search

    activity = {"upload": 0, "index": 0, "asr": 0}
    lock = threading.Lock()
    mixed = threading.Event()
    vector = json.dumps([1.0] + [0.0] * 1023)

    def delay(kind, seconds):
        with lock:
            activity[kind] += 1
        try:
            time.sleep(seconds)
        finally:
            with lock:
                activity[kind] -= 1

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

    media.upload = upload
    search.embed = embed
    asr.transcribe = transcribe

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


def p95(values):
    return sorted(values)[math.ceil(len(values) * 0.95) - 1]


def wait_for(check, timeout=45):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.1)
    raise RuntimeError("Synthetic service or workload did not become ready")


def benchmark(args, dsn):
    env = {**os.environ, "DATABASE_URL": dsn, "ASR_URL": "synthetic", "JINA_URL": "synthetic"}
    for name in ("MAX_REQUEST_BYTES", "IMPORT_CONCURRENCY", "LEGACY_ZOOM_KEYS"):
        env.pop(name, None)
    env["IDENTITIES"] = json.dumps(
        [
            {
                "actor": "benchmark",
                "token": TOKEN,
                "personal": True,
                "permissions": ["read", "import", "asr"],
            }
        ]
    )
    server = subprocess.Popen(
        [sys.executable, "-m", "scripts.benchmark_import", *sys.argv[1:], "--serve"], env=env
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

            def ingest(key, binary=None):
                artifacts = [{"role": "transcript", "name": "text.txt", "text": TEXT}]
                if binary:
                    artifacts.append(
                        {
                            "role": "audio",
                            "name": "audio.wav",
                            "mime": "audio/wav",
                            "base64_data": binary,
                        }
                    )
                return post(
                    "import_call",
                    operation_id=key,
                    authority="synthetic",
                    native_id=key,
                    artifacts=artifacts,
                )

            def queue(ident, result):
                post(
                    "retranscribe",
                    operation_id=ident,
                    key=result["call_id"],
                    media_id=result["added"][1],
                )

            def phase(workload=None):
                latencies, samples = [], []
                stop = threading.Event()

                def sample():
                    while not stop.is_set():
                        row = client.get("/benchmark-metrics").raise_for_status().json()
                        rss = subprocess.check_output(["ps", "-o", "rss=", "-p", str(server.pid)])
                        samples.append({**row, "rss_kib": int(rss)})
                        stop.wait(0.05)

                with futures.ThreadPoolExecutor() as workers:
                    sampler = workers.submit(sample)
                    load = (
                        [workers.submit(workload, i) for i in range(args.parallel)]
                        if workload
                        else []
                    )
                    try:
                        for _ in range(args.searches):
                            start = time.monotonic()
                            post("search_calls", query="синтетический маяк", limit=5)
                            latencies.append((time.monotonic() - start) * 1000)
                        for job in load:
                            job.result()
                    finally:
                        stop.set()
                        sampler.result()
                return {
                    "import_429": len(overloads),
                    "searches": len(latencies),
                    "search_p95_ms": round(p95(latencies), 1),
                    "rss_peak_mib": round(max(s["rss_kib"] for s in samples) / 1024, 1),
                    "pool_busy_peak": max(s["busy"] for s in samples),
                    "pool_capacity": samples[0]["pool_max"],
                    "pool_waiting_peak": max(s["waiting"] for s in samples),
                    "parallel_uploads_peak": max(s["upload"] for s in samples),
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
            binary = base64.b64encode(bytes(args.media_mib * 1024**2)).decode()
            client.post("/benchmark-mixed").raise_for_status()
            seed = ingest("asr-seed", "AA==")
            queue("asr-seed-job", seed)
            wait_for(lambda: client.get("/benchmark-metrics").json()["asr"])

            def mixed_worker(i):
                for n in range(args.imports):
                    key = f"load-{i}-{n}"
                    queue("asr-" + key, ingest(key, binary))

            mixed = phase(mixed_worker)
            print(json.dumps({"idle": idle, "mixed": mixed}, indent=2))
            if not mixed["all_three_active_samples"]:
                raise RuntimeError("No overlap sampled; increase the synthetic delay or workload")
    finally:
        server.terminate()
        try:
            server.wait(timeout=20)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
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
            benchmark(args, dsn + f" options='-c search_path={schema},public'")
        finally:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


if __name__ == "__main__":
    main()
