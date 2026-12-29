"""Bounded multipart writes. Clients never choose an S3 path or receive a locator."""

import asyncio
import hashlib
import logging
import os

import anyio
from botocore.exceptions import ClientError
from fastapi import HTTPException

from . import media

PREFIX = "sources/call-archive/stream/"
PART_SIZE = 8 * 1024**2
log = logging.getLogger(__name__)


async def receive(stream, expected, size):
    client = await anyio.to_thread.run_sync(media.s3)
    bucket = os.environ["S3_BUCKET"]
    key = PREFIX + expected

    upload_id = None

    async def call(method, **kwargs):
        nonlocal upload_id
        # A worker thread may still create an upload after its caller is cancelled.
        # Resolve the in-flight SDK request before aborting, including a pending part.
        with anyio.CancelScope(shield=True):
            task = asyncio.create_task(
                anyio.to_thread.run_sync(
                    lambda: getattr(client, method)(Bucket=bucket, Key=key, **kwargs)
                )
            )
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                result = await task
                if method == "create_multipart_upload":
                    upload_id = result["UploadId"]
                elif method == "complete_multipart_upload":
                    upload_id = None
                raise

    try:
        existing = await call("head_object")
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
            raise
        existing = None

    digest = hashlib.sha256()
    received = 0
    buffer = bytearray()
    parts = []

    async def flush():
        number = len(parts) + 1
        part = await call("upload_part", UploadId=upload_id, PartNumber=number, Body=buffer)
        parts.append({"PartNumber": number, "ETag": part["ETag"]})
        buffer.clear()

    try:
        if existing is None:
            upload_id = (await call("create_multipart_upload"))["UploadId"]
        # A digest alone never proves possession, even on a deduplication hit.
        async for chunk in stream:
            received += len(chunk)
            if received > size:
                raise HTTPException(409, "Размер файла не совпадает")
            digest.update(chunk)
            if existing is not None:
                continue
            view = memoryview(chunk)
            while view:
                take = min(len(view), PART_SIZE - len(buffer))
                buffer.extend(view[:take])
                view = view[take:]
                if len(buffer) == PART_SIZE:
                    await flush()
        if received != size or digest.hexdigest() != expected:
            raise HTTPException(409, "Ошибка сверки исходного файла")
        if existing is None:
            if buffer:
                await flush()
            existing = await call(
                "complete_multipart_upload", UploadId=upload_id, MultipartUpload={"Parts": parts}
            )
            upload_id = None
        version = existing.get("VersionId")
        if not version or version == "null":
            raise HTTPException(409, "Нужна неизменяемая версия медиа")
        return {"uri": f"s3://{bucket}/{key}", "version_id": version}
    finally:
        if upload_id is not None:
            # Cancelled requests must still wait for the SDK's abort and retries.
            with anyio.CancelScope(shield=True):
                try:
                    await call("abort_multipart_upload", UploadId=upload_id)
                except Exception as exc:  # noqa: BLE001 - preserve the original request failure
                    log.error("multipart abort failed: %s", type(exc).__name__)
