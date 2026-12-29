"""One source per invocation. Credentials and source content never go to stdout."""

import argparse
import os
import sys
from datetime import UTC, date, datetime, timedelta
from itertools import islice
from pathlib import Path

import httpx

from archive.cli import archive_url

from . import krisp, local, mymeet, telegram, voice_memos, youtube, zoom
from .common import submit

SOURCES = {
    "zoom": zoom,
    "krisp": krisp,
    "mymeet": mymeet,
    "telegram": telegram,
    "voice-memos": voice_memos,
    "local": local,
    "youtube": youtube,
}


def parse(argv=None):
    cli = argparse.ArgumentParser(description="Архив звонков. Без --apply только проверка.")
    commands = cli.add_subparsers(dest="source", required=True)
    for name in SOURCES:
        sub = commands.add_parser(name)
        identity = sub.add_mutually_exclusive_group(required=True)
        identity.add_argument(
            "--legacy-identity",
            action="store_true",
            help="Сохранить идентификаторы старого однопользовательского архива",
        )
        identity.add_argument("--scope", help="Стабильный псевдоним аккаунта")
        sub.add_argument("--project", action="append", default=[])
        transport = sub.add_mutually_exclusive_group()
        transport.add_argument(
            "--stream",
            action="store_true",
            default=True,
            help="Передавать медиа частями через PUT /v1/uploads (по умолчанию)",
        )
        transport.add_argument(
            "--base64",
            dest="stream",
            action="store_false",
            help="Передавать медиа в JSON через import_call для совместимости со старым сервером",
        )
        sub.add_argument("--apply", action="store_true", help="Записать в архив")
        sub.add_argument("--asr", action="store_true", help="Запросить ASR для записи без текста")
        sub.add_argument("--limit", type=int, default=10)
        sub.add_argument("--offset", type=int, default=0)
        if name in ("zoom", "mymeet", "youtube"):
            sub.add_argument("--media", action="store_true", help="Скачать также аудио и видео")
        if name in ("zoom", "krisp"):
            today = datetime.now(UTC).date()
            sub.add_argument("--since", type=date.fromisoformat, default=today - timedelta(days=13))
            sub.add_argument("--until", type=date.fromisoformat, default=today)
        if name in ("voice-memos", "youtube"):
            sub.add_argument("folder", type=Path)
        if name == "local":
            sub.add_argument("--id", required=True)
            sub.add_argument("--title", required=True)
            sub.add_argument("--recorded-at", required=True)
            sub.add_argument("--file", type=Path)
            sub.add_argument("--transcript", type=Path)
    args = cli.parse_args(argv)
    if args.limit < 1 or args.offset < 0 or (args.scope is not None and not args.scope.strip()):
        cli.error("Нужны положительный лимит и непустой scope")
    if hasattr(args, "since") and args.since > args.until:
        cli.error("Неверный диапазон дат")
    if args.source == "local" and not (args.file or args.transcript):
        cli.error("Укажите --file или --transcript")
    return args


def main(argv=None):
    args = parse(argv)
    required = {
        "telegram": ["TGCLI_SAVED_MESSAGES_CHAT_ID"],
        "mymeet": ["MYMEET_API_KEY"],
        "zoom": []
        if os.getenv("ZOOM_ACCESS_TOKEN")
        else ["ZOOM_ACCOUNT_ID", "ZOOM_CLIENT_ID", "ZOOM_CLIENT_SECRET"],
    }.get(args.source, [])
    if args.apply:
        required.append("CALL_ARCHIVE_TOKEN")
    missing = [key for key in required if not os.getenv(key)]
    if missing:
        print("Задайте переменные " + ", ".join(missing), file=sys.stderr)
        return 1
    count = 0
    try:
        url = archive_url()
        headers = (
            {"Authorization": "Bearer " + os.environ["CALL_ARCHIVE_TOKEN"]} if args.apply else {}
        )
        with (
            httpx.Client(timeout=120, trust_env=False) as provider,
            httpx.Client(base_url=url, headers=headers, timeout=180, trust_env=False) as api,
        ):
            items = SOURCES[args.source].load(args, provider)
            offset = 0 if args.source == "telegram" else args.offset
            for item in islice(items, offset, offset + args.limit):
                submit(api, args, item)
                count += 1
    except Exception as error:  # noqa: BLE001 - never echo source payloads
        # Provider errors can contain private payloads, signed URLs and credentials.
        reason = type(error).__name__
        if isinstance(error, httpx.HTTPStatusError):
            reason += f" HTTP {error.response.status_code}"
            if (
                error.request.method == "PUT"
                and error.request.url.path == "/v1/uploads"
                and error.response.status_code in (404, 405)
            ):
                reason += ". Для сервера без потоковой загрузки укажите --base64"
        print(f"{args.source}: {reason}, completed={count}", file=sys.stderr)
        return 1
    print(args.source, "verified" if args.apply else "preview", count)
    return 0


if __name__ == "__main__":
    sys.exit(main())
