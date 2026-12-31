"""Exercise the guide's actual generator and command without shipping a demo loader."""

import importlib.util
import json
import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest

from loaders.__main__ import SOURCES, parse
from loaders.common import submit

GUIDE = (Path(__file__).parents[1] / "loaders/adding-source.md").read_text()


@pytest.fixture
def demo(tmp_path):
    code = GUIDE.split("```python\n", 1)[1].split("```", 1)[0]
    module = tmp_path / "demo.py"
    module.write_text(code)
    spec = importlib.util.spec_from_file_location("loaders.demo", module)
    demo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(demo)
    export = tmp_path / "demo.jsonl"
    export.write_text(GUIDE.split("```jsonl\n", 1)[1].split("```", 1)[0])
    return demo.load, export


@pytest.mark.parametrize("started", [True, 1, None, "", "2026-03-04T10:00:00"])
def test_demo_requires_timestamp_string_with_timezone(demo, started):
    load, export = demo
    export.write_text(json.dumps({"id": "evt", "started": started, "text": "demo"}))
    with pytest.raises(ValueError):
        list(load(SimpleNamespace(export=export), None))


def test_demo_apply_twice_with_project_token(demo, monkeypatch, clients):
    load, export = demo
    command = next(
        line for line in GUIDE.splitlines() if line.startswith("uv run ") and "--apply" in line
    )
    argv = shlex.split(command.removeprefix("uv run --frozen python -m loaders "))
    # Only the tutorial registers the positional export argument.
    argv.remove("/tmp/example/demo.jsonl")
    monkeypatch.setitem(SOURCES, "demo", SimpleNamespace(load=load))
    args = parse(argv)
    assert args.apply and args.scope == "sandbox" and args.project == ["sandbox"]
    args.export = export
    args.project = ["a"]  # Project granted to the test token.
    calls = []

    class Archive:
        def post(self, operation, json):
            response = clients(1, operation, **json)
            if operation == "get_call":
                calls.append((json["key"], [f["id"] for f in response.json()["artifacts"]]))
            return response

    for _ in range(2):
        assert [submit(Archive(), args, item) for item in load(args, None)] == ["verified"] * 2
    assert calls[:2] == calls[2:]
    assert clients(1, "list_calls").json()["total"] == 2
