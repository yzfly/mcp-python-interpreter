"""Regression tests for CVE-2026-155815 HTTP exposure defaults.

The streamable-http / sse transports expose run_python_code, so they
must default to loopback and refuse non-loopback binds without a
bearer token.
"""
import asyncio

import pytest

from mcp_python_interpreter.main import (
    BearerTokenMiddleware,
    is_loopback_host,
    require_auth_token_for_host,
)


@pytest.mark.parametrize(
    "host", ["127.0.0.1", "127.0.0.2", "localhost", "::1", "[::1]"]
)
def test_loopback_hosts(host):
    assert is_loopback_host(host)


@pytest.mark.parametrize(
    "host", ["0.0.0.0", "::", "192.168.1.10", "10.0.0.5", "example.com", ""]
)
def test_non_loopback_hosts_fail_closed(host):
    assert not is_loopback_host(host)


def test_non_loopback_without_token_refuses_to_start():
    with pytest.raises(SystemExit):
        require_auth_token_for_host("0.0.0.0", "")


def test_non_loopback_with_token_and_loopback_without_token_allowed():
    require_auth_token_for_host("0.0.0.0", "secret")
    require_auth_token_for_host("127.0.0.1", "")


def _call_middleware(headers):
    seen = {}

    async def app(scope, receive, send):
        seen["called"] = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    messages = []

    async def send(message):
        messages.append(message)

    scope = {"type": "http", "headers": headers}
    asyncio.run(BearerTokenMiddleware(app, "secret")(scope, None, send))
    return seen.get("called", False), messages


def test_middleware_rejects_missing_and_wrong_token():
    for headers in ([], [(b"authorization", b"Bearer wrong")]):
        called, messages = _call_middleware(headers)
        assert not called
        assert messages[0]["status"] == 401


def test_middleware_accepts_correct_token():
    called, messages = _call_middleware([(b"authorization", b"Bearer secret")])
    assert called
    assert messages[0]["status"] == 200
