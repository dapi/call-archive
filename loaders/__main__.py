"""One source per invocation. Credentials and source content never go to stdout."""

import argparse
import json
import os
import sqlite3
import sys
from copy import copy
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from itertools import islice
from pathlib import Path

import httpx

from archive.cli import archive_url

from . import krisp, local, mymeet, telegram, voice_memos, youtube, zoom
from .collection import RangeUnavailable, collect, read_status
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


CHECKPOINT_SOURCES = ("zoom", "voice-memos")


def parse(argv=None):
    cli = argparse.ArgumentParser(description="Архив звонков. Без --apply только проверка.")
    commands = cli.add_subparsers(dest="source", required=True)
    status = commands.add_parser("collection-status", help="Показать локальный checkpoint")
    status.add_argument("checkpoint", type=Path)
    status.add_argument("provider", choices=CHECKPOINT_SOURCES)
    status.add_argument("--scope", required=True)
    today = datetime.now(UTC).date()
    yesterday = today - timedelta(days=1)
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
        sub.add_argument("--limit", type=int)
        sub.add_argument("--offset", type=int)
        if name == "zoom":
            sub.add_argument(
                "--repair-blank-ids",
                action="store_true",
                help="Прочитать из stdin замены старых ID с пробелами по краям или из одних пробелов",
            )
        if name in CHECKPOINT_SOURCES:
            sub.add_argument("--checkpoint", type=Path, help="SQLite для регулярного сбора")
            sub.add_argument("--overlap-days", type=int, help="Дней перекрытия (по умолчанию 14)")
            sub.add_argument(
                "--available-since",
                type=date.fromisoformat,
                help="Подтверждённая нижняя граница доступной истории",
            )
        if name in ("zoom", "mymeet", "youtube"):
            sub.add_argument("--media", action="store_true", help="Скачать также аудио и видео")
        if name in CHECKPOINT_SOURCES or name == "krisp":
            sub.add_argument("--since", type=date.fromisoformat)
            sub.add_argument("--until", type=date.fromisoformat)
        if name in ("voice-memos", "youtube"):
            sub.add_argument("folder", type=Path)
        if name == "local":
            sub.add_argument("--id", required=True)
            sub.add_argument("--title", required=True)
            sub.add_argument("--recorded-at", required=True)
            sub.add_argument("--file", type=Path)
            sub.add_argument("--transcript", type=Path)
    args = cli.parse_args(argv)
    if args.scope is not None and not args.scope.strip():
        cli.error("Нужен непустой scope")
    if args.source == "collection-status":
        return args
    args.checkpoint = getattr(args, "checkpoint", None)
    if args.checkpoint:
        if not (args.scope and args.apply and args.since and args.available_since):
            cli.error("Для --checkpoint нужны --scope, --apply, --since и --available-since")
        if args.limit is not None or args.offset is not None:
            cli.error("--checkpoint нельзя сочетать с --limit или --offset")
        if args.overlap_days is None:
            args.overlap_days = 14
        args.until = args.until or yesterday
        if args.overlap_days < 1 or args.until > yesterday:
            cli.error("Нужны положительное перекрытие и завершённые дни UTC")
        if args.source == "voice-memos":
            catalog = args.folder / "CloudRecordings.db"
            if args.checkpoint.resolve() == catalog.resolve() or (
                catalog.exists() and args.checkpoint.exists() and catalog.samefile(args.checkpoint)
            ):
                cli.error("Для checkpoint нужен отдельный файл вне базы Диктофона")
    elif args.source in CHECKPOINT_SOURCES:
        if (
            args.overlap_days is not None
            or args.available_since
            or getattr(args, "repair_blank_ids", False)
        ):
            cli.error("Параметры регулярного сбора требуют --checkpoint")
        if args.source == "voice-memos" and (args.since or args.until):
            cli.error("Для Диктофона --since и --until требуют --checkpoint")
    if args.limit is None:
        args.limit = 10
    if args.offset is None:
        args.offset = 0
    if args.limit < 1 or args.offset < 0:
        cli.error("Нужны положительный лимит и неотрицательное смещение")
    if hasattr(args, "since"):
        args.since = args.since or today - timedelta(days=13)
        args.until = args.until or today
    if hasattr(args, "since") and args.since > args.until:
        cli.error("Неверный диапазон дат")
    if args.source == "local" and not (args.file or args.transcript):
        cli.error("Укажите --file или --transcript")
    return args


def print_status(status):
    yesterday = datetime.now(UTC).date() - timedelta(days=1)
    print(json.dumps(dict(asdict(status), lag_days=status.lag_at(yesterday)), ensure_ascii=False))


def main(argv=None):
    args = parse(argv)
    if args.source == "collection-status":
        try:
            status = read_status(args.checkpoint, source=args.provider, scope=args.scope)
        except (OSError, sqlite3.Error) as error:  # Do not print local paths.
            print(f"{args.provider}: {type(error).__name__}", file=sys.stderr)
            return 1
        if status is None:
            print(
                json.dumps({"source": args.provider, "scope": args.scope, "error": "no_checkpoint"})
            )
            return 1
        print_status(status)
        return int(status.error is not None)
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
            if args.checkpoint:
                if args.source == "zoom" and args.repair_blank_ids:
                    args.repairs = zoom.blank_id_repairs(json.load(sys.stdin))

                def inventory(start, end, remember):
                    if start < args.available_since:
                        raise RangeUnavailable
                    window = copy(args)
                    window.since, window.until = start, end
                    yield from SOURCES[args.source].load(
                        window, provider, require_complete=True, remember=remember
                    )

                status = collect(
                    args.checkpoint,
                    source=args.source,
                    scope=args.scope,
                    since=args.since,
                    until=args.until,
                    overlap_days=args.overlap_days,
                    enumerate_inventory=inventory,
                    submit_record=lambda item: submit(api, args, item),
                )
                print_status(status)
                return int(status.error is not None)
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
