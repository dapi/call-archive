import json

import httpx
import pytest

from archive.cli import main


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("CALL_ARCHIVE_TOKEN", "test-token")
    monkeypatch.setenv("CALL_ARCHIVE_URL", "https://archive.example.org")
    calls = []

    def respond(self, request, **kwargs):
        assert request.headers["authorization"] == "Bearer test-token"
        assert request.url.host == "archive.example.org"
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"total": 0}, request=request)

    monkeypatch.setattr(httpx.Client, "send", respond)
    return calls


def test_filter_and_version(client, capsys):
    assert main(["search", "запуск", "--project", "demo", "--limit", "2"]) == 0
    assert json.loads(capsys.readouterr().out) == {"total": 0}
    path, body = client.pop()
    assert path == "/v1/search_calls"
    assert body["project"] == "demo" and body["limit"] == 2 and body["query"] == "запуск"
    assert main(["read", "demo", "--start-line", "3", "--end-line", "8"]) == 0
    assert client[0][1]["start_line"] == 3 and client[0][1]["end_line"] == 8


def test_no_remote_http_or_invalid_queries(client, monkeypatch):
    assert main(["list", "--limit", "201"]) == 1
    monkeypatch.setenv("CALL_ARCHIVE_URL", "http://archive.example.org")
    assert main(["list"]) == 1
    assert not client


def test_no_error_body(client, monkeypatch, capsys):
    monkeypatch.setattr(
        httpx.Client,
        "send",
        lambda self, request, **kw: httpx.Response(403, text="private", request=request),
    )
    assert main(["get", "private"]) == 1
    out = capsys.readouterr()
    assert (
        not out.out
        and "403" in out.err
        and "private" not in out.err
        and "test-token" not in out.err
    )
