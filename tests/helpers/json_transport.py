"""Shared MockTransport response stubs for provider test suites."""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple

import httpx
import pytest

from academic_tools_mcp.net import clients
from academic_tools_mcp.store import singleflight

# Sentinel: a 200 whose body is not valid JSON, simulating a malformed/truncated body.
BAD_JSON = object()


class Resp(NamedTuple):
    """A payload with a non-200 status (and optional headers), for HTTP-error branches."""

    status_code: int
    payload: Any = None
    headers: dict[str, str] | None = None


def _prepare_provider(monkeypatch: pytest.MonkeyPatch, provider: Any) -> None:
    """Zero pacing gaps and reset single-flight state on ``provider`` when given."""
    if provider is None:
        return
    for attr in ("_throttle", "_search_gap", "_content_gap", "_v1_gap"):
        gate = getattr(provider, attr, None)
        if gate is not None:
            monkeypatch.setattr(gate, "min_gap_seconds", 0.0)
            if hasattr(gate, "retry_attempts"):
                monkeypatch.setattr(gate, "retry_attempts", 1)
    if hasattr(provider, "_single_flight"):
        monkeypatch.setattr(provider, "_single_flight", singleflight.SingleFlight())


def _unpack_status_headers(
    item: Any, default_headers: dict[str, str]
) -> tuple[int, Any, dict[str, str]]:
    """Unpack ``Resp`` or ``(status, payload[, headers])`` into ``(status, payload, headers)``."""
    status = 200
    headers = dict(default_headers)
    payload = item
    if isinstance(item, Resp):
        status = item.status_code
        headers = {**headers, **(item.headers or {})}
        payload = item.payload
    elif isinstance(item, tuple):
        status, payload, *rest = item
        if rest and rest[0]:
            headers = {**headers, **rest[0]}
    return status, payload, headers


def _to_json_response(item: Any) -> httpx.Response:
    if isinstance(item, Exception):
        raise item
    if isinstance(item, httpx.Response):
        return item
    status, payload, headers = _unpack_status_headers(item, {"content-type": "application/json"})
    body = b"{ truncated" if payload is BAD_JSON else json.dumps(payload).encode()
    return httpx.Response(status, headers=headers, content=body)


def _to_text_response(item: Any) -> httpx.Response:
    if isinstance(item, Exception):
        raise item
    if isinstance(item, httpx.Response):
        return item
    status, payload, headers = _unpack_status_headers(item, {})
    if payload is None:
        content = b""
    elif isinstance(payload, bytes):
        content = payload
    elif isinstance(payload, str):
        content = payload.encode()
    else:
        content = json.dumps(payload).encode()
        headers.setdefault("content-type", "application/json")
    return httpx.Response(status, headers=headers, content=content)


def stub_transport(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], Any],
    *,
    provider: Any = None,
    follow_redirects: bool = False,
) -> list[httpx.Request]:
    """Install a real ``httpx.AsyncClient`` over ``MockTransport(handler)``.

    ``handler`` may be sync or async. Every incoming ``httpx.Request`` is recorded
    in the returned list before ``handler`` runs.
    """
    _prepare_provider(monkeypatch, provider)
    requests: list[httpx.Request] = []

    async def wrapped(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        result = handler(request)
        if inspect.isawaitable(result):
            return await result
        return result

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(wrapped),
        follow_redirects=follow_redirects,
    )
    monkeypatch.setattr(clients, "get_client", lambda *a, **kw: client)
    return requests


def _stub_sequence(
    monkeypatch: pytest.MonkeyPatch,
    items: tuple[Any, ...],
    convert: Callable[[Any], httpx.Response],
    *,
    slow: bool = False,
    provider: Any = None,
) -> list[httpx.Request]:
    seq = list(items)
    index = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal index
        if slow:
            await asyncio.sleep(0)
        item = seq[index] if index < len(seq) else seq[-1]
        index += 1
        return convert(item)

    return stub_transport(monkeypatch, respond, provider=provider)


def stub_json_responses(
    monkeypatch: pytest.MonkeyPatch,
    *payloads: Any,
    slow: bool = False,
    provider: Any = None,
) -> list[httpx.Request]:
    """Serve ``payloads`` from successive GETs over a real ``httpx.MockTransport``.

    A payload may be ``BAD_JSON``, a ``Resp`` or ``(status, payload[, headers])`` tuple,
    an ``httpx.Response``, or an exception to raise; the last payload repeats once the
    sequence is exhausted. ``slow=True`` yields to the event loop before answering so
    concurrent callers overlap. Returns the list of captured ``httpx.Request`` objects.
    """
    return _stub_sequence(monkeypatch, payloads, _to_json_response, slow=slow, provider=provider)


def stub_text_responses(
    monkeypatch: pytest.MonkeyPatch,
    *responses: Any,
    slow: bool = False,
    provider: Any = None,
) -> list[httpx.Request]:
    """Serve text/bytes/``httpx.Response`` items from successive GETs over ``MockTransport``.

    Each item may be ``str``, ``bytes``, ``httpx.Response``, ``Resp``, a
    ``(status, body[, headers])`` tuple, or an exception to raise; the last item
    repeats once exhausted. Returns the list of captured ``httpx.Request`` objects.
    """
    return _stub_sequence(monkeypatch, responses, _to_text_response, slow=slow, provider=provider)


def stub_routes(
    monkeypatch: pytest.MonkeyPatch,
    routes: Mapping[str, Any],
    *,
    provider: Any = None,
) -> list[httpx.Request]:
    """Route GETs by matching ``str(request.url)`` against ``routes`` keys.

    Matches exact URL first, then first key that is a substring of ``str(request.url)``.
    Route values may be ``httpx.Response``, ``Exception``, ``Resp``, tuples, ``str``/``bytes``,
    JSON-serializable payloads, or a callable ``(request) -> response``.
    Unmatched URLs fail with ``AssertionError``.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        matched: Any = None
        found = False
        if url in routes:
            matched = routes[url]
            found = True
        else:
            for pattern, target in routes.items():
                if pattern in url:
                    matched = target
                    found = True
                    break
        if not found:
            raise AssertionError(f"unexpected request: {url}")
        if callable(matched):
            matched = matched(request)
        if isinstance(matched, (httpx.Response, Exception)):
            if isinstance(matched, Exception):
                raise matched
            return matched
        if isinstance(matched, (str, bytes)):
            return _to_text_response(matched)
        if isinstance(matched, Resp) and isinstance(matched.payload, (str, bytes)):
            return _to_text_response(matched)
        if (
            isinstance(matched, tuple)
            and len(matched) >= 2
            and isinstance(matched[1], (str, bytes))
        ):
            return _to_text_response(matched)
        return _to_json_response(matched)

    return stub_transport(monkeypatch, handler, provider=provider)


def stub_no_network(monkeypatch: pytest.MonkeyPatch, *, provider: Any = None) -> None:
    """Install a transport that fails the test if any request reaches it."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected request: {request.url}")

    stub_transport(monkeypatch, handler, provider=provider)
