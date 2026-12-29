"""Durable ASR retries. Archive originals never become ffmpeg command arguments."""

import hashlib
import logging
import os
import subprocess
import tempfile
from pathlib import Path

import httpx
from psycopg.types.json import Jsonb

from . import media, store

log = logging.getLogger(__name__)


def transcribe(row):
    with tempfile.TemporaryDirectory() as working:
        source = Path(working) / "input"
        with source.open("wb") as target:
            args = media.object_args(row["locator"])
            media.s3().download_fileobj(
                args["Bucket"],
                args["Key"],
                target,
                ExtraArgs={"VersionId": row["locator"]["version_id"]},
            )
        with source.open("rb") as stream:
            if media.checksum(stream) != (row["sha256"], row["size"]):
                raise ValueError("media mismatch")
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-nostdin",
                "-protocol_whitelist",
                "file,pipe",
                "-i",
                str(source),
                "-map",
                "0:a:0",
                "-ar",
                "16000",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                "-f",
                "segment",
                "-segment_time",
                "600",
                str(Path(working) / "audio%06d.wav"),
            ],
            check=True,
            timeout=1800,
            stderr=subprocess.DEVNULL,
        )
        parts = []
        with httpx.Client(timeout=1850, trust_env=False) as client:
            for file in sorted(Path(working).glob("audio*.wav")):
                with file.open("rb") as stream:
                    result = client.post(
                        os.environ["ASR_URL"],
                        data={"model": "parakeet-v3"},
                        files={"file": ("part.wav", stream, "audio/wav")},
                    )
                result.raise_for_status()
                parts.append(result.json()["text"])
        if not parts:
            raise ValueError("no chunks")
        return "\n".join(parts).strip()


def status(db):
    counts = db.execute("""SELECT
        count(*) FILTER (WHERE state='pending' AND attempts=0) AS pending,
        count(*) FILTER (WHERE state='running' AND retry_at>now()) AS running,
        count(*) FILTER (WHERE state='pending' AND attempts>0 OR
            state='running' AND retry_at<=now() AND attempts<3) AS retry,
        count(*) FILTER (WHERE state='failed' OR
            state='running' AND retry_at<=now() AND attempts>=3) AS failed,
        floor(extract(epoch FROM now()-min(created_at) FILTER (
            WHERE state='pending' OR state='running' AND retry_at<=now() AND attempts<3
        )))::bigint AS oldest_waiting_seconds
        FROM asr_jobs WHERE state IN ('pending','running','failed')""").fetchone()
    return {"enabled": store.asr_enabled(), **counts}


def process(pool):
    with pool.connection() as db:
        db.execute("""UPDATE asr_jobs SET state='failed',lease=NULL
            WHERE state='running' AND retry_at<=now() AND attempts>=3""")
        job = db.execute("""UPDATE asr_jobs SET lease=gen_random_uuid(),state='running',
            attempts=attempts+1,retry_at=now()+interval '3 hours'
            WHERE id=(SELECT id FROM asr_jobs WHERE state IN ('running','pending')
            AND retry_at<=now() ORDER BY retry_at LIMIT 1 FOR UPDATE SKIP LOCKED)
            RETURNING *""").fetchone()
        if not job:
            return False
        row = db.execute("SELECT * FROM artifacts WHERE id=%s", (job["media_id"],)).fetchone()
    try:
        text = transcribe(row)
    except Exception:
        with pool.connection() as db:
            db.execute(
                """UPDATE asr_jobs SET state=CASE WHEN attempts>=3 THEN 'failed'
                ELSE 'pending' END,retry_at=now()+interval '1 minute',lease=NULL
                WHERE id=%s AND lease=%s""",
                (job["id"], job["lease"]),
            )
        raise
    with pool.connection() as db:
        claimed = db.execute(
            """UPDATE asr_jobs SET state=%s WHERE id=%s AND lease=%s RETURNING id""",
            ("done" if text else "no_speech", job["id"], job["lease"]),
        ).fetchone()
        if not claimed:
            return True
        c = db.execute("SELECT * FROM calls WHERE id=%s FOR UPDATE", (row["call_id"],)).fetchone()
        update = {"media": str(row["id"]), "job": str(job["id"]), "model": "parakeet-v3"}
        preferred = c["preferred"]
        if text:
            raw = text.encode()
            version, _ = store.add_artifact(
                db,
                c["id"],
                f"asr-{job['id']}.txt",
                "transcript",
                "text/plain",
                (hashlib.sha256(raw).hexdigest(), len(raw), raw, text, None),
            )
            update["version"] = str(version)
            preferred = preferred or version
        else:
            update["status"] = "no_speech"
        db.execute(
            """UPDATE calls SET preferred=%s, revision=revision+1,
           edits=edits || %s WHERE id=%s""",
            (preferred, Jsonb({} if preferred else {"status": "no_speech"}), c["id"]),
        )
        db.execute(
            "INSERT INTO changes(call_id,revision,actor,change) VALUES (%s,%s,%s,%s)",
            (c["id"], c["revision"] + 1, job["actor"], Jsonb(update)),
        )
    return True


def worker(pool, stop):
    while not stop.is_set():
        try:
            if not process(pool):
                stop.wait(10)
        except Exception as exc:  # noqa: BLE001 - prevent sensitive exception text in worker logs
            log.warning("ASR retry: %s", type(exc).__name__)
            stop.wait(30)
