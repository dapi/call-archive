import asyncio
import hmac
import json
import logging
import os
import re
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated
from uuid import UUID

import anyio
import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import ValidationError
from starlette.requests import ClientDisconnect

from . import asr, media, search, store, uploads
from .models import TOOLS, Identity
from .request_limits import BodyTooLarge, RequestLimits, too_large_response

log = logging.getLogger(__name__)


def background(pool, stop, process):
    while not stop.is_set():
        try:
            with pool.connection() as db:
                size = process(db)
            stop.wait(0.1 if size else 5)
        except Exception as exc:  # noqa: BLE001 - retry worker without logging private payloads
            log.warning("index batch failed: %s", type(exc).__name__)
            stop.wait(15)


def positive_setting(name, default):
    value = int(os.getenv(name, default))
    if value < 1:
        raise ValueError(f"{name} must be positive")
    return value


@asynccontextmanager
async def lifespan(app):
    app.state.max_request_bytes = positive_setting("MAX_REQUEST_BYTES", 192 * 1024**2)
    app.state.import_slots = asyncio.Semaphore(positive_setting("IMPORT_CONCURRENCY", 2))
    identities = [Identity.model_validate(x) for x in json.loads(os.environ["IDENTITIES"])]
    if not identities or len({u.token for u in identities}) != len(identities):
        raise RuntimeError("Missing or duplicate credentials")
    app.state.users = identities
    stop = threading.Event()
    with ConnectionPool(
        os.getenv("DATABASE_URL", ""),
        min_size=1,
        max_size=8,
        timeout=10,
        kwargs={"row_factory": dict_row, "connect_timeout": 5},
    ) as pool:
        with pool.connection() as db:
            db.execute("SELECT pg_advisory_xact_lock(967115)")
            db.execute(Path(__file__).with_name("schema.sql").read_text())
        app.state.pool = pool
        workers = [search.index_terms, search.backfill_passage_terms]
        if os.getenv("JINA_URL"):
            workers.append(search.index_batch)
        threads = [
            threading.Thread(target=background, args=(pool, stop, process), daemon=True)
            for process in workers
        ]
        if store.asr_enabled():
            threads.append(threading.Thread(target=asr.worker, args=(pool, stop), daemon=True))
        for worker in threads:
            worker.start()
        try:
            yield
        finally:
            stop.set()
            for worker in threads:
                worker.join(15)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def auth(request: Request, authorization: str = Header(default="")):
    if request.headers.get("origin") or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Требуется авторизация")
    for identity in request.app.state.users:
        if hmac.compare_digest(authorization[7:].encode(), identity.token.encode()):
            return identity
    raise HTTPException(401, "Требуется авторизация")


@app.middleware("http")
async def private(request, call_next):
    try:
        response = await call_next(request)
    except ClientDisconnect:
        response = Response(status_code=499)
    except BodyTooLarge:
        response = too_large_response(app.state.max_request_bytes)
    except psycopg.errors.UniqueViolation:
        response = JSONResponse({"detail": "Конфликт идентификаторов"}, 409)
    except Exception as exc:  # noqa: BLE001 - keep request and database details out of logs
        log.error("archive request failed: %s", type(exc).__name__)
        response = JSONResponse({"detail": "Сбой архива"}, 503)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


app.add_middleware(RequestLimits)


@app.get("/ready")
def ready():
    with app.state.pool.connection() as db:
        db.execute("SELECT 1 FROM calls LIMIT 1")
    return {"ready": True}


def open_media(db, user, req):
    row = store.media_for(db, user, req.key, req.media_id)
    return {
        "call_id": row["call_id"],
        "id": row["id"],
        "name": row["name"],
        "path": f"/v1/media/{row['call_id']}/{row['id']}",
    }


HANDLERS = {
    "list_calls": store.list_calls,
    "get_call": lambda db, u, r: store.details(db, u, r.key),
    "import_call": lambda db, u, r: store.operation(db, u, r, store.ingest),
    "get_import_status": store.status,
    "update_call": store.edit,
    "call_history": store.history,
    "read_transcript": store.read,
    "search_calls": search.search,
    "open_media": open_media,
    "suggest_meetings": store.suggest,
    "merge_meetings": store.merge,
    "retranscribe": lambda db, u, r: store.operation(db, u, r, store.queue_asr),
}


@app.put("/v1/uploads")
async def upload(request: Request, user: Annotated[Identity, Depends(auth)]):
    if "import" not in user.permissions:
        raise HTTPException(403, "Недостаточно прав")
    if (
        request.headers.get("content-type", "").split(";")[0].strip().lower()
        != "application/octet-stream"
    ):
        raise HTTPException(415, "Ожидается application/octet-stream")
    sha = request.headers.get("x-content-sha256", "")
    length = request.headers.get("x-content-size", "")
    if not re.fullmatch("[0-9a-f]{64}", sha) or not re.fullmatch("[1-9][0-9]{0,18}", length):
        raise HTTPException(422, "Нужны X-Content-SHA256 и X-Content-Size")
    size = int(length)
    if size > app.state.max_request_bytes:
        return too_large_response(app.state.max_request_bytes)
    locator = await uploads.receive(request.stream(), sha, size)

    def save():
        with app.state.pool.connection() as db:
            return store.register_upload(db, user, sha, size, locator)

    return await anyio.to_thread.run_sync(save)


@app.post("/v1/{operation}")
def execute(operation: str, payload: dict, user: Annotated[Identity, Depends(auth)]):
    if user.personal and "migrate" in user.permissions and "read" in user.permissions:
        if operation == "processor_files":
            with app.state.pool.connection() as db:
                # Only private workers can build a disposable input directory.
                # Binary media stay in versioned object storage.
                return {
                    "files": db.execute("""
                    SELECT DISTINCT ON (c.source_key,a.name)
                        c.source_key AS key,a.name,a.id,a.sha256,a.size
                    FROM calls c JOIN artifacts a ON c.id=a.call_id
                    WHERE a.body IS NOT NULL
                    ORDER BY c.source_key,a.name,(a.id=c.preferred) DESC,
                        a.created_at DESC,a.id
                """).fetchall()
                }
        if operation == "processor_batch":
            ids = payload.get("ids")
            if not isinstance(ids, list) or not 1 <= len(ids) <= 200:
                raise HTTPException(422)
            try:
                ids = [UUID(i) for i in ids if isinstance(i, str)]
            except ValueError:
                raise HTTPException(422) from None
            with app.state.pool.connection() as db:
                if (
                    db.execute(
                        "SELECT coalesce(sum(size),0) AS size FROM artifacts WHERE id=ANY(%s)",
                        (ids,),
                    ).fetchone()["size"]
                    > 64 * 1024**2
                ):
                    raise HTTPException(413)
                return {
                    "files": db.execute(
                        """
                    SELECT id,encode(body,'base64') AS data FROM artifacts
                    WHERE id=ANY(%s) AND body IS NOT NULL
                """,
                        (ids,),
                    ).fetchall()
                }
    if user.personal and "migrate" in user.permissions and operation == "register_snapshot":
        with app.state.pool.connection() as db:
            return store.register_snapshot(db, payload)
    if user.personal and "read" in user.permissions and operation == "project_catalog":
        with app.state.pool.connection() as db:
            row = db.execute(
                "SELECT projects FROM snapshots ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            return {"projects": row["projects"] if row else []}
    if operation == "verify_import" and "migrate" in user.permissions and user.personal:
        with app.state.pool.connection() as db:
            c = store.get(db, user, payload["key"])
            return {
                "artifacts": db.execute(
                    """SELECT id,name,role,sha256,size,locator FROM artifacts
                WHERE call_id=%s ORDER BY name,id""",
                    (c["id"],),
                ).fetchall()
            }
    if operation == "asr_status":
        if not user.personal or "asr" not in user.permissions:
            raise HTTPException(403, "Недостаточно прав")
        with app.state.pool.connection() as db:
            return asr.status(db)
    if operation == "index_status" and user.personal:
        with app.state.pool.connection() as db:
            return db.execute("""SELECT count(*) AS total,
                count(*) FILTER(WHERE embedding IS NULL) AS pending,
                count(*) FILTER(WHERE embedding IS NULL AND created_at<now()-interval '5 minutes') AS overdue,
                (SELECT count(*) FROM calls c WHERE c.preferred IS NOT NULL AND
                  NOT EXISTS (SELECT 1 FROM term_windows w WHERE w.artifact_id=c.preferred)) AS missing_terms,
                (SELECT count(*) FROM calls c JOIN chunks ck ON ck.artifact_id=c.preferred
                    WHERE ck.embedding IS NULL) AS pending_preferred,
                (SELECT count(*) FROM calls) AS calls FROM chunks JOIN artifacts a ON a.id=artifact_id""").fetchone()
    if operation not in HANDLERS:
        raise HTTPException(404)
    model, permission, _ = TOOLS[operation]
    if permission not in user.permissions:
        raise HTTPException(403, "Недостаточно прав")
    try:
        req = model.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(
            422, exc.errors(include_input=False, include_context=False, include_url=False)
        ) from None
    with app.state.pool.connection() as db:
        return HANDLERS[operation](db, user, req)


@app.get("/v1/original/{call_id}/{version}")
def original(call_id: UUID, version: UUID, user: Annotated[Identity, Depends(auth)]):
    if "read" not in user.permissions:
        raise HTTPException(403)
    with app.state.pool.connection() as db:
        c = store.get(db, user, call_id)
        item = db.execute(
            """SELECT body FROM artifacts WHERE call_id=%s AND id=%s
            AND role IN ('transcript','subtitles')""",
            (c["id"], version),
        ).fetchone()
    if not item:
        raise HTTPException(404)
    return Response(
        bytes(item["body"]),
        media_type="application/octet-stream",
        headers={"Content-Disposition": "attachment"},
    )


@app.get("/v1/media/{call_id}/{media_id}")
def download(
    call_id: UUID, media_id: UUID, request: Request, user: Annotated[Identity, Depends(auth)]
):
    if "read" not in user.permissions:
        raise HTTPException(403)
    with app.state.pool.connection() as db:
        row = store.media_for(db, user, call_id, media_id)
    result = media.stream_media(row, request.headers.get("range"))
    headers = {"Accept-Ranges": "bytes", "Content-Length": str(result["ContentLength"])}
    if "ContentRange" in result:
        headers["Content-Range"] = result["ContentRange"]

    def content():
        stream = result["Body"]
        try:
            yield from stream.iter_chunks(chunk_size=256 * 1024)
        finally:
            stream.close()

    mime = row["mime"]
    if not (mime.startswith(("audio/", "video/")) or mime in {"image/jpeg", "image/png"}):
        mime = "application/octet-stream"
    return StreamingResponse(
        content(),
        status_code=206 if "ContentRange" in result else 200,
        headers=headers,
        media_type=mime,
    )
