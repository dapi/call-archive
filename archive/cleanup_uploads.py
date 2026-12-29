"""Recover multipart uploads left by a killed process or an unavailable S3 endpoint."""

import argparse
import os
import re
from datetime import UTC, datetime, timedelta

from botocore.exceptions import ClientError

from . import media
from .uploads import PREFIX


def cleanup(client, bucket, cutoff, *, apply=False):
    candidates = aborted = 0
    pages = client.get_paginator("list_multipart_uploads")
    # MinIO can treat Prefix as an exact object key for multipart listings.
    # Filter the paginated bucket listing locally before inspecting any parts.
    for page in pages.paginate(Bucket=bucket):
        for upload in page.get("Uploads", []):
            key = upload["Key"]
            if not re.fullmatch(re.escape(PREFIX) + "[0-9a-f]{64}", key):
                continue
            if upload["Initiated"] >= cutoff:
                continue
            target = {"Bucket": bucket, "Key": key, "UploadId": upload["UploadId"]}
            try:
                parts = client.get_paginator("list_parts").paginate(**target)
                if any(p["LastModified"] >= cutoff for row in parts for p in row.get("Parts", [])):
                    continue
                candidates += 1
                if apply:
                    client.abort_multipart_upload(**target)
                    aborted += 1
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "NoSuchUpload":
                    raise
    return candidates, aborted


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply", action="store_true", help="Отменить загрузки без активности более суток"
    )
    args = parser.parse_args()
    try:
        candidates, aborted = cleanup(
            media.s3(),
            os.environ["S3_BUCKET"],
            datetime.now(UTC) - timedelta(days=1),
            apply=args.apply,
        )
    except Exception as exc:  # noqa: BLE001 - omit paths and SDK request data
        parser.exit(1, f"Ошибка очистки: {type(exc).__name__}\n")
    print(f"Найдено: {candidates}, отменено: {aborted}")


if __name__ == "__main__":
    main()
