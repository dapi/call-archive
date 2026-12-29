"""Immutable media objects. Only the trusted migrator may attach existing locators."""

import base64
import hashlib
import io
import json
import os
import re
from urllib.parse import urlparse

import boto3
from botocore.exceptions import ClientError
from fastapi import HTTPException


def checksum(stream):
    digest = hashlib.sha256()
    size = 0
    for part in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(part)
        size += len(part)
    return digest.hexdigest(), size


def s3():
    return boto3.client("s3", endpoint_url=os.environ["S3_ENDPOINT"], region_name="us-east-1")


def object_args(locator):
    uri = urlparse(locator.get("uri", ""))
    primary = os.environ["S3_BUCKET"]
    prefixes = json.loads(os.getenv("S3_READ_PREFIXES", "[]"))
    if not isinstance(prefixes, list) or any(
        not isinstance(p, str) or not re.fullmatch(r"s3://[a-z0-9.-]+/sources/(?:[\w.-]+/)*", p)
        for p in prefixes
    ):
        raise ValueError("Invalid S3_READ_PREFIXES")
    if (
        uri.scheme != "s3"
        or (uri.netloc != primary and not any(locator["uri"].startswith(p) for p in prefixes))
        or not uri.path.startswith("/sources/")
    ):
        raise HTTPException(422, "Недопустимый адрес записи")
    key = uri.path[1:]
    if any(v in {"", ".", ".."} for v in key.split("/")) or uri.query or uri.fragment:
        raise HTTPException(422, "Недопустимый ключ записи")
    args = {"Bucket": uri.netloc, "Key": key}
    if locator.get("version_id"):
        args["VersionId"] = locator["version_id"]
    return args


def verified_object(locator, sha, size):
    response = s3().get_object(**object_args(locator))
    with response["Body"] as stream:
        if checksum(stream) != (sha, size):
            raise HTTPException(409, "Контрольная сумма объекта не совпадает")
    version = response.get("VersionId")
    if not version or version == "null":
        raise HTTPException(409, "Нужна неизменяемая версия медиа")
    return {"uri": locator["uri"], "version_id": version}


def upload(stream, sha, size):
    client = s3()
    key = "sources/call-archive/" + sha
    locator = {"uri": "s3://" + os.environ["S3_BUCKET"] + "/" + key}
    args = object_args(locator)
    try:
        version = client.head_object(**args).get("VersionId")
    except ClientError as error:
        if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
            raise
        stream.seek(0)
        client.upload_fileobj(stream, args["Bucket"], key)
        version = client.head_object(**args).get("VersionId")
    return verified_object({**locator, "version_id": version}, sha, size)


def prepare(item, migrator):
    if item.locator is not None:
        if not migrator:
            raise HTTPException(403, "Нельзя привязать внешний объект")
        if item.role in ("transcript", "subtitles", "summary", "metadata"):
            if item.size > 64 * 1024 * 1024:
                raise HTTPException(413, "Текст требует отдельного переноса")
            with s3().get_object(**object_args(item.locator))["Body"] as stream:
                raw = stream.read(item.size + 1)
            return prepare(
                item.model_copy(
                    update={"locator": None, "base64_data": base64.b64encode(raw).decode()}
                ),
                migrator,
            )
        locator = verified_object(item.locator, item.sha256, item.size)
        return item.sha256, item.size, None, None, locator
    try:
        raw = (
            item.text.encode()
            if item.text is not None
            else base64.b64decode(item.base64_data, validate=True)
        )
    except ValueError:
        raise HTTPException(422, "Ошибка кодирования") from None
    sha = hashlib.sha256(raw).hexdigest()
    if item.sha256 and item.sha256 != sha or item.size is not None and item.size != len(raw):
        raise HTTPException(409, "Ошибка сверки исходного файла")
    if item.role in ("audio", "video", "preview", "attachment"):
        return sha, len(raw), None, None, upload(io.BytesIO(raw), sha, len(raw))
    try:
        content = raw.decode("utf-8-sig")
    except UnicodeError:
        raise HTTPException(422, "Требуется проверка кодировки текста") from None
    return sha, len(raw), raw, content.replace("\x00", "�"), None


def stream_media(row, byte_range):
    args = object_args(row["locator"])
    if byte_range:
        if not re.fullmatch(r"bytes=(?:\d+-\d*|-\d+)", byte_range):
            raise HTTPException(416, "Неверный диапазон")
        args["Range"] = byte_range
    try:
        result = s3().get_object(**args)
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] == 416:
            raise HTTPException(416, "Неверный диапазон") from None
        raise HTTPException(502, "Запись недоступна") from None
    return result
