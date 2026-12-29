"""The provider hop: which requests an impaired network slows, and what it counts as crossing."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from sregym.service.apps.mattermost.runtime import transit
from sregym.service.apps.mattermost.transit_fleets import MattermostTransitFleetsApplication

pytestmark = pytest.mark.usefixtures("offline_kubectl")


class Chunks:
    def __init__(self, *chunks):
        self.chunks = list(chunks)

    async def read(self, _):
        return self.chunks.pop(0) if self.chunks else b""


class Sink:
    def __init__(self):
        self.written = []

    def write(self, data):
        self.written.append(data)

    async def drain(self):
        return None

    def close(self):
        return None


@pytest.fixture
def impaired(monkeypatch):
    """An impaired link that records each delay it hands out instead of sleeping."""
    delays = []
    monkeypatch.setattr(transit.link, "waits", lambda: delays.append(0.8) or [0.8])

    async def no_sleep(_):
        return None

    monkeypatch.setattr(transit.asyncio, "sleep", no_sleep)
    monkeypatch.setitem(transit.counters, "requests", 0)
    return delays


def copy(mode, chunks):
    sink = Sink()
    asyncio.run(transit.pipe(Chunks(*chunks), sink, mode))
    return sink.written


def test_routes_name_their_mode():
    routes = transit.parse_routes("8065=mattermost.ns.svc:8065/request,9000=push.ns.svc:9000/stream,7000=a.svc:7000")
    assert routes == {
        8065: ("mattermost.ns.svc", 8065, "request"),
        9000: ("push.ns.svc", 9000, "stream"),
        7000: ("a.svc", 7000, None),
    }


def test_one_request_per_connection_is_not_slowed_twice(impaired):
    assert copy("request", [b"POST /api/v4/posts HTTP/1.0\r\n", b'{"message": "hi"}']) == [
        b"POST /api/v4/posts HTTP/1.0\r\n",
        b'{"message": "hi"}',
    ]
    assert impaired == []


def test_kept_alive_requests_after_the_first_are_slowed(impaired):
    assert copy("request", [b"GET /a", b"GET /b", b"POST /c", b"body"]) == [b"GET /a", b"GET /b", b"POST /c", b"body"]
    assert len(impaired) == 2


def test_an_unmarked_route_slows_only_the_connection(impaired):
    copy(None, [b"GET /a", b"GET /b"])
    assert impaired == []


def test_a_stream_route_slows_every_chunk(impaired):
    copy("stream", [b"a", b"b"])
    assert len(impaired) == 2


def test_requests_are_counted_only_on_request_routes(impaired):
    copy("request", [b"GET /a", b"GET /b", b"POST /c", b"body"])
    copy(None, [b"GET /d"])
    copy("stream", [b"POST /push"])
    assert transit.counters["requests"] == 3


def test_a_lost_request_resets_the_kept_alive_connection(impaired, monkeypatch):
    monkeypatch.setattr(transit.link, "waits", lambda: None)
    reset = []
    monkeypatch.setattr(transit, "reset", reset.append)
    sink = Sink()
    asyncio.run(transit.pipe(Chunks(b"GET /a", b"body", b"GET /b", b"GET /c"), sink, "request"))
    assert sink.written == [b"GET /a", b"body"]
    assert reset == [sink]


def test_chat_crosses_the_provider_per_request():
    app = MattermostTransitFleetsApplication()
    hop = next(
        d for d in app.provider_documents() if d.get("kind") == "Deployment" and d["metadata"]["name"] == "transit"
    )
    env = {e["name"]: e["value"] for e in hop["spec"]["template"]["spec"]["containers"][0]["env"]}
    chat = env["TRANSIT_ROUTES"].split(",")[0]
    assert chat.endswith(f"mattermost.{app.namespace}.svc:8065/request")


@pytest.mark.parametrize("mode", ["request", "stream"])
def test_metered_routes_reject_unknown_sources_and_limit_registered_instances(monkeypatch, mode):
    async def exercise():
        forward, reset = AsyncMock(), Mock()
        monkeypatch.setattr(transit, "forward", forward)
        monkeypatch.setattr(transit, "reset", reset)
        monkeypatch.setattr(transit, "instances", {})
        monkeypatch.setattr(transit, "counters", dict(transit.counters))
        reader, writer = object(), Mock()
        writer.get_extra_info.return_value = ("10.0.0.1", 9090)
        limit = transit.FlowLimit(1, max_wait=0.01)
        handle = transit.handler("backend", 80, mode, flows=limit)
        await handle(reader, writer)
        reset.assert_called_once_with(writer)
        forward.assert_not_awaited()

        transit.instances["10.0.0.1"] = "pod-uid"
        assert await limit.acquire("pod-uid")
        await handle(reader, writer)
        assert reset.call_count == 2
        forward.assert_not_awaited()
        limit.release("pod-uid")
        await handle(reader, writer)
        forward.assert_awaited_once_with(reader, writer, "backend", 80, mode)
        assert writer not in transit.connections
        assert await limit.acquire("pod-uid")

    asyncio.run(exercise())


@pytest.mark.parametrize("reason", ["expired", "removed", "reused"])
def test_open_flows_do_not_outlive_their_registration(monkeypatch, reason):
    writer = Mock()
    monkeypatch.setattr(transit, "instances", {})
    monkeypatch.setattr(transit, "connections", {writer: ("10.0.0.1", "original")})
    monkeypatch.setattr(transit.time, "time", lambda: 100)
    snapshot = {"at": 100, "addresses": {"10.0.0.1": "original"}}
    transit.refresh_instances(snapshot)
    writer.close.assert_not_called()
    if reason == "expired":
        snapshot["at"] -= transit.MAX_INVENTORY_AGE + 1
    elif reason == "removed":
        snapshot["addresses"].clear()
    else:
        snapshot["addresses"]["10.0.0.1"] = "new"
    transit.refresh_instances(snapshot)
    writer.close.assert_called_once()
    assert transit.instances.get("10.0.0.1") != "original"


@pytest.mark.parametrize("path", ["/api/v4/system/ping", "/api/v4/posts"])
def test_registration_cannot_forward_customer_traffic_or_inflate_chat_counts(monkeypatch, path):
    monkeypatch.setattr(transit, "counters", {"requests": 0, "registrations": 0})
    reader = AsyncMock()
    reader.readuntil.return_value = (
        f"GET {path} HTTP/1.1\r\nX-Extra: ignore\r\n\r\nGET /api/v4/posts HTTP/1.1\r\n\r\n".encode()
    )
    client, upstream = Sink(), Sink()
    asyncio.run(transit.registration(reader, client, Chunks(b"OK"), upstream))
    assert transit.counters["requests"] == 0
    if path.endswith("ping"):
        assert client.written == [b"OK"]
        assert transit.counters["registrations"] == 1
        assert upstream.written == [
            b"GET /api/v4/system/ping HTTP/1.1\r\nHost: mattermost\r\nConnection: close\r\n\r\n"
        ]
    else:
        assert not upstream.written
        assert not client.written
