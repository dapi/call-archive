"""JSON CLI for Call Archive. Read commands never enqueue jobs or change cards."""

import argparse
import json
import os
import sys

import httpx
from pydantic import ValidationError

from .models import TOOLS

READ = {
    "list": "list_calls",
    "search": "search_calls",
    "get": "get_call",
    "read": "read_transcript",
    "media": "open_media",
    "history": "call_history",
    "status": "get_import_status",
}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["import"]:
        from loaders.__main__ import main as load

        return load(argv[1:])
    cli = argparse.ArgumentParser(prog="call-archive", description="Архив звонков · JSON")
    commands = cli.add_subparsers(required=True, dest="command")
    commands.add_parser("import", help="Загрузчики источников, запись только с --apply")
    for name, tool in READ.items():
        cmd = commands.add_parser(name, help=TOOLS[tool][2])
        if name in ("search", "list"):
            if name == "search":
                cmd.add_argument("query")
                cmd.add_argument("--all-versions", action="store_true")
            for flag in ("project", "source", "since", "until"):
                cmd.add_argument("--" + flag)
            cmd.add_argument("--limit", type=int, default=30)
            cmd.add_argument("--offset", type=int, default=0)
        elif name == "status":
            cmd.add_argument("operation_id")
        else:
            cmd.add_argument("key")
            if name == "media":
                cmd.add_argument("media_id")
            if name == "read":
                cmd.add_argument("--version")
                for flag in ("start-line", "end-line", "offset", "length"):
                    cmd.add_argument("--" + flag, type=int)
    args = vars(cli.parse_args(argv))
    operation = READ[args.pop("command")]
    try:
        payload = TOOLS[operation][0].model_validate(
            {k: v for k, v in args.items() if v is not None}
        )
        token = os.environ.get("CALL_ARCHIVE_TOKEN")
        if not token:
            cli.error("Задайте CALL_ARCHIVE_TOKEN")
        with httpx.Client(
            base_url=archive_url(),
            timeout=120,
            trust_env=False,
            headers={"Authorization": "Bearer " + token},
        ) as client:
            response = client.post(
                operation, json=payload.model_dump(mode="json", exclude_none=True)
            )
            response.raise_for_status()
            print(json.dumps(response.json(), ensure_ascii=False))
        return 0
    except httpx.HTTPStatusError as exc:
        print(f"Архив вернул HTTP {exc.response.status_code}", file=sys.stderr)
    except (ValidationError, ValueError, httpx.HTTPError, httpx.InvalidURL) as exc:
        print(f"Ошибка запроса: {type(exc).__name__}", file=sys.stderr)
    return 1


def archive_url():
    url = httpx.URL(
        os.getenv("CALL_ARCHIVE_URL", "http://127.0.0.1:" + os.getenv("ARCHIVE_PORT", "8080"))
    )
    if (
        not url.host
        or url.userinfo
        or url.query
        or url.fragment
        or url.path != "/"
        or (
            url.scheme != "https"
            and not (url.scheme == "http" and url.host in ("localhost", "127.0.0.1", "::1"))
        )
    ):
        raise ValueError("Require HTTPS origin or loopback")
    return url.join("/v1/")


if __name__ == "__main__":
    sys.exit(main())
