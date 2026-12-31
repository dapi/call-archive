"""All user-visible lookups, including media and versions, start at a scoped call."""

import hashlib
import json
import os
from urllib.parse import quote

from fastapi import HTTPException
from psycopg.types.json import Jsonb

from . import media
from .lines import read_lines
from .search import ACCESS, FILTERS, filters, segments
from .terms import passage_terms


def scope(user):
    return {"personal": user.personal, "projects": user.projects}


def register_snapshot(db, payload):
    """Keep immutable per-host evidence. Never remap a file to a different digest."""
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    rows = payload["items"]
    if not rows or not payload["profile"]:
        raise HTTPException(422)
    new = db.execute(
        """INSERT INTO snapshots(digest,profile,projects,manifest)
           VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING digest""",
        (digest, payload["profile"], Jsonb(payload["projects"]), Jsonb(payload)),
    ).fetchone()
    if new:
        result = db.execute(
            """INSERT INTO legacy_paths(path,artifact_id,snapshot)
            SELECT DISTINCT i.path,a.id,%s FROM jsonb_to_recordset(%s)
              AS i(path text, id uuid, sha256 text, size bigint, key text)
            JOIN artifacts a ON i.id=a.id AND i.sha256=a.sha256 AND i.size=a.size
            JOIN calls c ON c.id=a.call_id AND c.source_key=i.key""",
            (digest, Jsonb(rows)),
        )
        if result.rowcount != len(rows):
            raise HTTPException(409, "Неполная сверка")
    return {"digest": digest, "verified": len(rows)}


def get(db, user, key, lock=False):
    row = db.execute(
        "SELECT c.* FROM calls c WHERE "
        + ACCESS
        + """
        AND (c.source_key=%(key)s OR c.id::text=%(key)s)
        ORDER BY c.id::text=%(key)s DESC LIMIT 1"""
        + (" FOR UPDATE" if lock else ""),
        scope(user) | {"key": str(key)},
    ).fetchone()
    if not row:
        raise HTTPException(404, "Запись не найдена")
    return row


def card(c, user):
    values = {**c["original"], **(c.get("derived") or {}), **c["edits"]}
    return {
        "id": c["id"],
        "key": c["source_key"],
        "meeting_id": c["meeting_id"],
        "recorded_at": c["recorded_at"],
        "authority": c["authority"],
        "title": values["title"],
        "projects": c["projects"],
        "manual_projects": c["edits"].get(
            "projects", values.get("display", {}).get("manualProjectIds")
        ),
        "revision": c["revision"],
        "preferred": c["preferred"],
        "preferred_name": c.get("preferred_name"),
        "status": "available" if c["preferred"] else values.get("status", "pending"),
        "participants": values.get("participants", []),
        "summary": values.get("summary"),
        "display": values.get("display", {}) if user.personal else {},
    }


def list_calls(db, user, req):
    params = filters(user, req)
    calls = db.execute(
        "SELECT c.*, (SELECT name FROM artifacts WHERE id=c.preferred) AS preferred_name FROM calls c WHERE "
        + FILTERS
        + """
        ORDER BY c.recorded_at DESC NULLS LAST,c.id LIMIT %(limit)s OFFSET %(skip)s""",
        params,
    ).fetchall()
    total = db.execute("SELECT count(*) AS n FROM calls c WHERE " + FILTERS, params).fetchone()["n"]
    cards = {c["id"]: card(c, user) | {"media": []} for c in calls}
    for item in db.execute(
        """SELECT id,call_id,name,role,mime,size FROM artifacts
            WHERE call_id=ANY(%s::uuid[]) AND role IN ('audio','video','preview') ORDER BY created_at""",
        (list(cards),),
    ).fetchall():
        cards[item["call_id"]]["media"].append(item)
    return {
        "calls": list(cards.values()),
        "total": total,
        "next_offset": req.offset + len(calls) if req.offset + len(calls) < total else None,
    }


def details(db, user, key):
    c = get(db, user, key)
    rows = db.execute(
        """SELECT id,name,role,sha256,size,mime,created_at FROM artifacts
        WHERE call_id=%s AND role IN ('transcript','subtitles','audio','video','preview','summary')
        ORDER BY created_at,id""",
        (c["id"],),
    ).fetchall()
    members = db.execute(
        "SELECT c.id FROM calls c WHERE " + ACCESS + " AND meeting_id=%(id)s",
        scope(user) | {"id": c["meeting_id"]},
    ).fetchall()
    c["preferred_name"] = next((r["name"] for r in rows if r["id"] == c["preferred"]), None)
    return card(c, user) | {"artifacts": rows, "members": [x["id"] for x in members]}


def read(db, user, req):
    lf_only = False
    if req.key.startswith("archive://"):
        import re

        match = re.fullmatch(
            r"archive://([a-f0-9-]{36})/([a-f0-9-]{36})#(v2:)?L([1-9]\d*)-L([1-9]\d*)",
            req.key,
        )
        if not match:
            raise HTTPException(422, "Некорректная ссылка")
        lf_only = match[3] is None
        req = req.model_copy(
            update={
                "key": match[1],
                "version": match[2],
                "start_line": int(match[4]),
                "end_line": int(match[5]),
            }
        )
    prefix = os.getenv("LEGACY_SOURCE_PREFIX")
    if prefix and req.key.startswith(prefix):
        req = req.model_copy(update={"key": "legacy://sources/" + req.key.removeprefix(prefix)})
    if req.key.startswith("legacy://sources/"):
        import re

        path, _, lines = req.key.removeprefix("legacy://sources/").partition("#")
        from urllib.parse import unquote

        path = unquote(path)
        key, _, name = path.rpartition("/")
        mapped = db.execute(
            """SELECT c.source_key, a.name, a.id FROM legacy_paths l
            JOIN artifacts a ON a.id=l.artifact_id JOIN calls c ON c.id=a.call_id
            WHERE l.path=%(path)s AND """
            + ACCESS
            + """
            AND (%(version)s::uuid IS NULL OR a.id=%(version)s)
            ORDER BY (c.preferred=a.id) DESC, a.created_at DESC LIMIT 1""",
            scope(user) | {"path": path, "version": req.version},
        ).fetchone()
        if mapped:
            key, name = mapped["source_key"], mapped["name"]
            req = req.model_copy(update={"version": mapped["id"]})
        match = re.fullmatch(r"L(\d+)(?:-L?(\d+))?", lines)
        if lines and (not match or int(match[1]) < 1):
            raise HTTPException(422, "Некорректная ссылка")
        req = req.model_copy(
            update={
                "key": key,
                "name": name,
                "start_line": int(match[1]) if match else req.start_line,
                "end_line": int(match[2] or match[1]) if match else req.end_line,
            }
        )
    c = get(db, user, req.key)
    if req.end_line and req.end_line < req.start_line:
        raise HTTPException(422, "Конец диапазона раньше начала")
    row = db.execute(
        """SELECT id,name,content,sha256 FROM artifacts WHERE call_id=%s
        AND role IN ('transcript','subtitles','summary')
        AND (%s::text IS NULL OR name=%s) AND (%s::uuid IS NULL OR id=%s)
        ORDER BY created_at DESC LIMIT 1""",
        (
            c["id"],
            req.name,
            req.name,
            req.version if req.name else req.version or c["preferred"],
            req.version if req.name else req.version or c["preferred"],
        ),
    ).fetchone()
    if not row or not (req.name or req.version or c["preferred"]):
        raise HTTPException(404 if req.version or req.name else 409, "Текст недоступен")
    text = row.pop("content")
    if req.start_line != 1 or req.end_line:
        text = read_lines(text, req.start_line, req.end_line, lf_only=lf_only)
    end = req.offset + req.length
    return row | {
        "version": row["id"],
        "call_id": c["id"],
        "key": c["source_key"],
        "text": text[req.offset : end],
        "start_line": req.start_line,
        "offset": req.offset,
        "next_offset": end if end < len(text) else None,
    }


def media_for(db, user, key, media_id):
    c = get(db, user, key)
    row = db.execute(
        """SELECT * FROM artifacts WHERE call_id=%s AND id=%s
        AND role IN ('audio','video','preview')""",
        (c["id"], media_id),
    ).fetchone()
    if not row:
        raise HTTPException(404, "Материал не найден")
    return row


def add_artifact(db, call_id, name, role, mime, prepared):
    sha, size, raw, text, locator = prepared
    row = db.execute(
        """INSERT INTO artifacts(call_id,name,role,mime,sha256,size,body,content,locator)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT(call_id,role,name,sha256) DO NOTHING RETURNING id""",
        (call_id, name, role, mime, sha, size, raw, text, Jsonb(locator) if locator else None),
    ).fetchone()
    if not row:
        existing = db.execute(
            """SELECT id FROM artifacts WHERE call_id=%s AND role=%s AND name=%s
            AND sha256=%s""",
            (call_id, role, name, sha),
        ).fetchone()
        return existing["id"], False
    if role in {"transcript", "subtitles"} and text:
        with db.cursor() as cur:
            cur.executemany(
                """INSERT INTO chunks(artifact_id,offset_chars,start_line,end_line,passage,citation_v2,match_terms)
                VALUES (%s,%s,%s,%s,%s,true,%s)""",
                ((row["id"], *part, passage_terms(part[-1])) for part in segments(text)),
            )
    return row["id"], True


def event(db, c, user, change):
    db.execute(
        "INSERT INTO changes(call_id,revision,actor,change) VALUES (%s,%s,%s,%s)",
        (c["id"], c["revision"], user.actor, Jsonb(change)),
    )


def validate_projects(user, projects):
    if not user.personal and (not projects or not set(projects) <= set(user.projects)):
        raise HTTPException(403, "Проект вне области доступа")


def register_upload(db, user, sha, size, locator):
    return db.execute(
        """INSERT INTO media_uploads(actor,sha256,size,locator) VALUES(%s,%s,%s,%s)
        ON CONFLICT(actor,sha256,size) DO UPDATE SET locator=excluded.locator
        RETURNING id AS upload_id,sha256,size""",
        (user.actor, sha, size, Jsonb(locator)),
    ).fetchone()


def ingest(db, user, req):
    migrator = "migrate" in user.permissions and user.personal
    if (req.source_key or req.metadata or any(a.locator for a in req.artifacts)) and not migrator:
        raise HTTPException(403, "Служебные поля доступны только мигратору")
    key = req.source_key or "/".join(
        quote(x, safe="") for x in (req.authority, req.scope, req.native_id) if x
    )
    if (
        os.getenv("LEGACY_ZOOM_KEYS") == "1"
        and req.authority == "zoom"
        and not req.scope
        and not req.source_key
    ):
        import re

        if not re.fullmatch(r"[a-zA-Z0-9+/]+={0,2}", req.native_id):
            raise HTTPException(422, "Некорректный UUID Zoom")
        key = "zoom/" + req.native_id.rstrip("=").replace("+", "-").replace("/", "_")
    if len(key) > 1024:
        raise HTTPException(422, "Слишком длинный ключ")
    identity = (req.authority, req.scope, req.native_id)
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (json.dumps(identity),))
    c = db.execute(
        """SELECT * FROM calls WHERE (authority,scope,native_id)=(%s,%s,%s)
                  FOR UPDATE""",
        identity,
    ).fetchone()
    created = not c
    if created:
        validate_projects(user, req.projects)
        meeting = db.execute("INSERT INTO meetings DEFAULT VALUES RETURNING id").fetchone()["id"]
        c = db.execute(
            """INSERT INTO calls(authority,scope,native_id,source_key,original,projects,
             recorded_at,meeting_id) VALUES(%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
            (
                *identity,
                key,
                Jsonb(
                    req.metadata | {"title": req.title or req.authority, "projects": req.projects}
                ),
                req.projects,
                req.recorded_at,
                meeting,
            ),
        ).fetchone()
    else:
        c = get(db, user, c["id"])
        if req.source_key and c["source_key"] != key:
            raise HTTPException(409, "Нужно сопоставить прежний ключ")
    added = []
    chosen = None
    for item in req.artifacts:
        if migrator and item.locator:
            known = db.execute(
                """SELECT id FROM artifacts WHERE call_id=%s AND name=%s
                AND role=%s AND sha256=%s AND size=%s AND locator=%s""",
                (c["id"], item.name, item.role, item.sha256, item.size, Jsonb(item.locator)),
            ).fetchone()
            if known:
                continue
        if item.upload_id is not None:
            receipt = db.execute(
                """SELECT locator FROM media_uploads
                WHERE id=%s AND actor=%s AND sha256=%s AND size=%s""",
                (item.upload_id, user.actor, item.sha256, item.size),
            ).fetchone()
            if not receipt:
                raise HTTPException(404, "Загрузка не найдена")
            locator = media.verified_object(receipt["locator"], item.sha256, item.size)
            if locator != receipt["locator"]:
                raise HTTPException(409, "Версия медиа не совпадает")
            prepared = item.sha256, item.size, None, None, locator
        else:
            prepared = media.prepare(item, migrator)
        ident, new = add_artifact(db, c["id"], item.name, item.role, item.mime, prepared)
        if new:
            added.append(str(ident))
        if (
            item.role in ("transcript", "subtitles")
            and prepared[3].strip()
            and (req.preferred == item.name or not req.preferred and not chosen)
        ):
            chosen = ident
    if req.preferred and not chosen:
        raise HTTPException(422, "Предпочтительный текст отсутствует")
    refresh = (
        migrator
        and req.metadata.get("processor")
        in ("import-worker", os.getenv("LEGACY_PROCESSOR") or "import-worker")
        and not created
    )
    derived = dict(c.get("derived") or {})
    if refresh:
        # A new provider version never overrides an operator edit or grants access.
        for field in ("display", "summary", "participants", "status"):
            if req.metadata.get(field):
                derived[field] = req.metadata[field]
    changed = derived != (c.get("derived") or {})
    if created or added or changed:
        preferred = c["preferred"] or chosen
        if req.preferred and not c["edits"].get("preferred") and str(chosen) in added:
            preferred = chosen
        c = db.execute(
            """UPDATE calls SET preferred=%s, derived=%s, revision=revision+%s
            WHERE id=%s RETURNING *""",
            (preferred, Jsonb(derived), int(not created), c["id"]),
        ).fetchone()
        event(db, c, user, {"imported": added, **({"derived": derived} if changed else {})})
    return {"call_id": str(c["id"]), "revision": c["revision"], "added": added, "state": "done"}


def operation(db, user, req, action):
    payload = json.dumps(req.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    fingerprint = hashlib.sha256(payload.encode()).hexdigest()
    args = (user.actor, req.operation_id)
    new = db.execute(
        """INSERT INTO operations(actor,operation_id,fingerprint) VALUES(%s,%s,%s)
        ON CONFLICT DO NOTHING RETURNING operation_id""",
        (*args, fingerprint),
    ).fetchone()
    if not new:
        row = db.execute(
            "SELECT * FROM operations WHERE actor=%s AND operation_id=%s", args
        ).fetchone()
        get(db, user, row["call_id"])
        if row["fingerprint"] != fingerprint:
            raise HTTPException(409, "Ключ использован с другими данными")
        result = row["result"]
        return result if "job" in result else {"state": "done", **result}
    result = action(db, user, req)
    db.execute(
        "UPDATE operations SET call_id=%s,result=%s WHERE actor=%s AND operation_id=%s",
        (result["call_id"], Jsonb(result), *args),
    )
    return result


def status(db, user, req):
    row = db.execute(
        "SELECT * FROM operations WHERE actor=%s AND operation_id=%s",
        (user.actor, req.operation_id),
    ).fetchone()
    if not row:
        raise HTTPException(404, "Операция не найдена")
    get(db, user, row["call_id"])
    result = row["result"]
    if "job" not in result:
        return {"state": "done", **result}
    job = db.execute(
        """SELECT attempts, CASE
        WHEN state='pending' AND attempts>0 THEN 'retry'
        WHEN state='running' AND retry_at<=now() THEN CASE
            WHEN attempts>=3 THEN 'failed' ELSE 'retry' END
        ELSE state END AS state
        FROM asr_jobs WHERE id=%s""",
        (result["job"],),
    ).fetchone()
    return {**result, **job, "asr_enabled": asr_enabled()}


def edit(db, user, req):
    c = get(db, user, req.key, True)
    if c["revision"] != req.revision:
        raise HTTPException(409, "Запись изменилась")
    fields = req.model_dump(exclude_unset=True, exclude={"revision", "key"}, mode="json")
    if not fields:
        raise HTTPException(422, "Пустая правка")
    projects = c["projects"]
    if "projects" in fields:
        projects = (
            fields["projects"]
            if fields["projects"] is not None
            else c["original"].get("projects", [])
        )
        validate_projects(user, projects)
        if not user.personal and set(projects) != set(c["projects"]):
            raise HTTPException(403, "Смена границы доступа требует прав владельца")
    preferred = c["preferred"]
    if "preferred" in fields:
        if (
            not req.preferred
            or not db.execute(
                """SELECT 1 FROM artifacts WHERE id=%s AND call_id=%s
            AND role IN ('transcript','subtitles') AND length(trim(content))>0""",
                (req.preferred, c["id"]),
            ).fetchone()
        ):
            raise HTTPException(422, "Недоступная версия")
        preferred = req.preferred
    edits = {k: v for k, v in (c["edits"] | fields).items() if v is not None}
    c = db.execute(
        """UPDATE calls SET edits=%s,projects=%s,preferred=%s,revision=revision+1
        WHERE id=%s RETURNING *""",
        (Jsonb(edits), projects, preferred, c["id"]),
    ).fetchone()
    event(db, c, user, fields)
    return card(c, user)


def history(db, user, req):
    c = get(db, user, req.key)
    rows = db.execute(
        "SELECT * FROM changes WHERE call_id=%s ORDER BY revision", (c["id"],)
    ).fetchall()
    if not user.personal:
        for row in rows:
            row["change"].pop("projects", None)
            row["change"].pop("derived", None)
            row["change"].pop("previous_meeting", None)
    return {"changes": rows}


def suggest(db, user, req):
    c = get(db, user, req.key)
    rows = db.execute(
        "SELECT c.* FROM calls c WHERE "
        + ACCESS
        + """
        AND c.meeting_id<>%(meeting)s AND c.recorded_at BETWEEN
        %(recorded)s::timestamptz-interval '15 minutes' AND %(recorded)s::timestamptz+interval '15 minutes'
        ORDER BY lower(c.original->>'title')=lower(%(title)s) DESC,
        abs(extract(epoch from c.recorded_at-%(recorded)s)) LIMIT 15""",
        scope(user)
        | {
            "recorded": c["recorded_at"],
            "title": c["original"]["title"],
            "meeting": c["meeting_id"],
        },
    ).fetchall()
    return {"candidates": [card(r, user) for r in rows]}


def merge(db, user, req):
    rows = [get(db, user, key, True) for key in sorted(req.calls)]
    groups = {r["meeting_id"] for r in rows}
    count = db.execute(
        "SELECT count(*) AS n FROM calls WHERE meeting_id=ANY(%s)", (list(groups),)
    ).fetchone()
    if count["n"] != len(rows) or any(r["revision"] != req.calls[r["id"]] for r in rows):
        raise HTTPException(409, "Подтвердите полный состав и актуальные версии")
    target = rows[0]["meeting_id"]
    for row in rows:
        updated = db.execute(
            "UPDATE calls SET meeting_id=%s,revision=revision+1 WHERE id=%s RETURNING *",
            (target, row["id"]),
        ).fetchone()
        event(
            db, updated, user, {"previous_meeting": str(row["meeting_id"]), "meeting": str(target)}
        )
    return {"meeting_id": target, "records": len(rows)}


def asr_enabled():
    return bool(os.getenv("ASR_URL", "").strip())


def queue_asr(db, user, req):
    if not asr_enabled():
        raise HTTPException(503, {"code": "asr_disabled", "message": "Распознавание отключено"})
    row = media_for(db, user, req.key, req.media_id)
    if row["role"] not in ("audio", "video"):
        raise HTTPException(422, "Нужно аудио или видео")
    job = db.execute(
        "INSERT INTO asr_jobs(media_id,actor) VALUES(%s,%s) RETURNING id", (row["id"], user.actor)
    ).fetchone()
    return {"job": str(job["id"]), "call_id": str(row["call_id"])}
