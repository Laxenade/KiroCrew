"""One upstream MCP session per remote server, shared by every agent runtime.

A KAS engine runs one MCP pool per process, so every agent runtime opened a session
of its own on a remote server through its own header bridge, and a hosted server
that caps sessions per person refused the runtimes past its cap (429). For a url an
edition sign-in provider serves, each runtime's bridge now relays to the gateway
(``kas_share_bridge``), which keeps ONE upstream session for all of them
(``mcp_gateway.remote_share``). These tests run real bridges, one per runtime, over
HTTP to the share route, and the share over HTTP to a Streamable HTTP server on
loopback that counts the sessions it was asked to open.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import pytest
from aiohttp import web

from kiro_crew.kas_share_bridge import (
    REFUSAL_HEADER,
    SHARE_HEADER,
    SHARE_TOKEN_HEADER,
    ShareBridge,
)
from kiro_crew.mcp_gateway import remote_share
from kiro_crew.testing.wait import default_timeout

GOOD = "good-bearer"
RUNTIMES = 13
#: A tool result larger than one resource-holder event may be (1 MiB).
BIG = 3 * 1024 * 1024


@pytest.fixture(autouse=True)
def _no_proxy(_floor_monkeypatch):
    """Every server here is on loopback; a host proxy setting must not route to it."""
    names = ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
    for name in names:
        _floor_monkeypatch.delenv(name, raising=False)


@dataclass
class Upstream:
    """A Streamable HTTP MCP server that opens a session per ``initialize``."""

    sessions: list[str] = field(default_factory=list)
    seen: list[dict] = field(default_factory=list)
    busy: bool = False
    #: Session ids it no longer knows (answered 404, as after a restart).
    forgotten: set[str] = field(default_factory=set)
    #: Answers to server requests the clients sent back, by id.
    answers: dict = field(default_factory=dict)
    answered: "asyncio.Event | None" = None
    #: Sessions ended with DELETE.
    deleted: list[str] = field(default_factory=list)
    #: Answer ``notifications/initialized`` with this status (e.g. 429) when set.
    refuse_initialized: int = 0
    #: A legacy ``sse`` server: every POST is answered 405.
    legacy: bool = False
    #: Grant a session on ``initialize`` but answer it with no result (a cut-off body).
    bad_initialize: bool = False
    #: A server without sessions: no ``Mcp-Session-Id``, every request served without one.
    sessionless: bool = False

    async def handle(self, request: web.Request) -> web.StreamResponse:
        if request.method == "DELETE":
            self.deleted.append(request.headers.get("Mcp-Session-Id", ""))
            return web.Response(status=204)
        if self.legacy:
            return web.Response(status=405)
        msg = json.loads(await request.read())
        sid = request.headers.get("Mcp-Session-Id", "")
        if self.refuse_initialized and msg.get("method") == "notifications/initialized":
            return web.json_response({"error": "too_many_sessions"}, status=self.refuse_initialized)
        self.seen.append({"session": sid, "msg": msg, "auth": request.headers.get("Authorization")})
        if request.headers.get("Authorization") != f"Bearer {GOOD}":
            return web.json_response({"error": "invalid_token"}, status=401)
        if self.busy:
            return web.json_response(
                {
                    "error": "too_many_sessions",
                    "retry_after_seconds": 60,
                    "message": "The sessions per person limit was reached. Nothing was run.",
                },
                status=429,
                headers={"Retry-After": "60"},
            )
        if self.sessionless and msg.get("method") == "initialize":
            self.sessions.append("")
            return web.json_response(
                {"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": "2025-06-18"}}
            )
        if self.sessionless:
            sid = ""
        elif not sid:
            if msg.get("method") != "initialize":
                return web.json_response({"error": "session_required"}, status=400)
            sid = f"s{len(self.sessions) + 1}"
            self.sessions.append(sid)
            if self.bad_initialize:
                return web.json_response({"jsonrpc": "2.0"}, headers={"Mcp-Session-Id": sid})
            return web.json_response(
                {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "result": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "upstream", "version": "1"},
                    },
                },
                headers={"Mcp-Session-Id": sid},
            )
        if not self.sessionless and (sid not in self.sessions or sid in self.forgotten):
            return web.json_response({"error": "session_not_found"}, status=404)
        if "method" not in msg:
            self.answers[msg.get("id")] = msg
            if self.answered is not None:
                self.answered.set()
            return web.Response(status=202)
        if "id" not in msg:
            return web.Response(status=202)
        if msg["method"] == "tools/list":
            return web.json_response(
                {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "result": {"tools": [{"name": "fs_ls", "inputSchema": {"type": "object"}}]},
                }
            )
        if msg["method"] == "tools/call" and msg["params"]["name"] == "ask":
            # An elicitation on the call's own stream, then the call's answer.
            self.answered = asyncio.Event()
            stream = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await stream.prepare(request)
            ask = {
                "jsonrpc": "2.0",
                "id": "srv-1",
                "method": "elicitation/create",
                "params": {"message": "Replace it?"},
            }
            await stream.write(b"event: message\ndata: " + json.dumps(ask).encode() + b"\n\n")
            await asyncio.wait_for(self.answered.wait(), default_timeout())
            done = {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "result": {
                    "content": [
                        {"type": "text", "text": json.dumps(self.answers["srv-1"]["result"])}
                    ]
                },
            }
            await stream.write(b"event: message\ndata: " + json.dumps(done).encode() + b"\n\n")
            await stream.write_eof()
            return stream
        if msg["method"] == "tools/call" and msg["params"]["name"] == "ask_then_end":
            # An elicitation, then the call ends (timed out) before it is answered.
            stream = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await stream.prepare(request)
            ask = {
                "jsonrpc": "2.0",
                "id": "srv-2",
                "method": "elicitation/create",
                "params": {"message": "Replace it?"},
            }
            await stream.write(b"data: " + json.dumps(ask).encode() + b"\n\n")
            done = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -1, "message": "late"}}
            await stream.write(b"data: " + json.dumps(done).encode() + b"\n\n")
            await stream.write_eof()
            return stream
        if msg["method"] == "tools/call" and msg["params"]["name"] == "slow":
            # A long call that sends nothing the parser yields for a while.
            stream = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await stream.prepare(request)
            await stream.write(b": upstream heartbeat\n\n")
            await asyncio.sleep(0.4)
            done = {"jsonrpc": "2.0", "id": msg["id"], "result": {"content": []}}
            await stream.write(b"data: " + json.dumps(done).encode() + b"\n\n")
            await stream.write_eof()
            return stream
        if msg["method"] == "tools/call" and msg["params"]["name"] == "read_big":
            # A tool result past the holder's 1 MiB event cap, on a stream that opens
            # with a byte order mark and ends its lines with CRLF.
            stream = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await stream.prepare(request)
            done = {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "result": {"content": [{"type": "text", "text": "x" * BIG}]},
            }
            await stream.write(b"\xef\xbb\xbfdata: " + json.dumps(done).encode() + b"\r\n\r\n")
            await stream.write_eof()
            return stream
        if msg["method"] == "tools/call":
            # Answered on an event stream, with a progress notification first.
            stream = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await stream.prepare(request)
            token = msg["params"].get("_meta", {}).get("progressToken")
            if token is not None:
                note = {
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {"progressToken": token, "progress": 1},
                }
                await stream.write(b"data: " + json.dumps(note).encode() + b"\n\n")
            who = msg["params"]["arguments"]["who"]
            done = {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "result": {"content": [{"type": "text", "text": f"hello {who}"}]},
            }
            await stream.write(b"data: " + json.dumps(done).encode() + b"\n\n")
            await stream.write_eof()
            return stream
        return web.json_response(
            {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "error": {"code": -32601, "message": "no such method"},
            }
        )


class Tokens:
    """A token reader: ``stale`` first when asked to, ``GOOD`` after a refusal."""

    def __init__(self, first: str = GOOD) -> None:
        self.next = first
        self.mints = 0

    async def __call__(self):
        self.mints += 1
        return type("T", (), {"access_token": self.next, "revision": f"r{self.mints}"})()

    def refused(self, revision: str) -> None:
        self.next = GOOD


class Servers:
    """The upstream server and the share route, on one event loop thread."""

    def __init__(self, upstream: Upstream, tokens: Tokens) -> None:
        self.upstream = upstream
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self._runners: list[web.AppRunner] = []
        # A real server takes large calls; aiohttp's own default caps a body at 1 MiB.
        up = web.Application(client_max_size=128 * 1024 * 1024)
        up.router.add_route("*", "/mcp", upstream.handle)
        self.upstream_url = self._serve(up, "/mcp")

        async def client():
            import aiohttp

            return aiohttp.ClientSession()

        self.share = remote_share.SharedRemoteSession(self.upstream_url, "files", tokens, client)

        async def route(request):
            return await remote_share.serve(self.share, request)

        app = web.Application()
        app.router.add_post("/share", route)
        app.router.add_delete("/share", route)
        self.share_url = self._serve(app, "/share")

    def _serve(self, app: web.Application, path: str) -> str:
        async def start() -> str:
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            self._runners.append(runner)
            port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
            return f"http://127.0.0.1:{port}{path}"

        return asyncio.run_coroutine_threadsafe(start(), self.loop).result(default_timeout())

    def close(self) -> None:
        async def stop() -> None:
            await self.share.close()
            for runner in self._runners:
                await runner.cleanup()

        asyncio.run_coroutine_threadsafe(stop(), self.loop).result(default_timeout())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(default_timeout())
        self.loop.close()


@pytest.fixture
def servers():
    made: list[Servers] = []

    def make(upstream: Upstream | None = None, tokens: Tokens | None = None) -> Servers:
        made.append(Servers(upstream or Upstream(), tokens or Tokens()))
        return made[-1]

    yield make
    for s in made:
        s.close()


def _runtime(url: str) -> tuple[ShareBridge, io.BytesIO, io.StringIO]:
    """One agent runtime's bridge to the share."""
    out, err = io.BytesIO(), io.StringIO()
    return ShareBridge(url, {}, server="files", out=out, err=err), out, err


def _msg(**fields) -> bytes:
    return json.dumps({"jsonrpc": "2.0", **fields}).encode()


def _lines(out: io.BytesIO) -> list[dict]:
    return [json.loads(line) for line in out.getvalue().splitlines()]


def _start(bridge: ShareBridge) -> None:
    bridge.send(
        _msg(
            id=1,
            method="initialize",
            params={
                "protocolVersion": "2025-06-18",
                "capabilities": {"elicitation": {}},
                "clientInfo": {"name": "kas", "version": "1"},
            },
        )
    )
    bridge.send(_msg(method="notifications/initialized"))


def test_thirteen_runtimes_list_tools_over_one_upstream_session(servers):
    s = servers()
    runtimes = [_runtime(s.share_url) for _ in range(RUNTIMES)]

    def run(rt):
        bridge, out, _err = rt
        _start(bridge)
        bridge.send(_msg(id=2, method="tools/list"))
        return _lines(out)

    with ThreadPoolExecutor(RUNTIMES) as pool:
        answers = list(pool.map(run, runtimes, timeout=default_timeout()))
    for lines in answers:
        assert [m["id"] for m in lines] == [1, 2], lines
        assert lines[0]["result"]["serverInfo"]["name"] == "upstream"
        assert [t["name"] for t in lines[1]["result"]["tools"]] == ["fs_ls"]
    up = s.upstream
    assert up.sessions == ["s1"], "one upstream session for every runtime"
    assert s.share.sessions_started == 1
    methods = [r["msg"].get("method") for r in up.seen]
    assert methods.count("initialize") == 1
    assert methods.count("notifications/initialized") == 1
    assert methods.count("tools/list") == RUNTIMES
    assert {r["session"] for r in up.seen if r["msg"].get("method") == "tools/list"} == {"s1"}


def test_the_same_request_id_from_two_runtimes_gets_each_its_own_answer(servers):
    s = servers()
    a, b = _runtime(s.share_url), _runtime(s.share_url)
    for bridge, _out, _err in (a, b):
        _start(bridge)

    def call(rt, who):
        bridge, out, _err = rt
        bridge.send(
            _msg(
                id=7,
                method="tools/call",
                params={"name": "greet", "arguments": {"who": who}, "_meta": {"progressToken": 5}},
            )
        )
        return _lines(out)

    with ThreadPoolExecutor(2) as pool:
        got_a, got_b = pool.map(call, (a, b), ("a", "b"), timeout=default_timeout())
    for got, who in ((got_a, "a"), (got_b, "b")):
        progress, answer = got[1], got[2]
        assert progress["params"]["progressToken"] == 5
        assert answer["id"] == 7
        assert answer["result"]["content"][0]["text"] == f"hello {who}"
    upstream_ids = [
        r["msg"]["id"] for r in s.upstream.seen if r["msg"].get("method") == "tools/call"
    ]
    assert len(set(upstream_ids)) == 2 and 7 not in upstream_ids


def test_a_forgotten_upstream_session_is_started_again_once(servers):
    s = servers()
    a, b = _runtime(s.share_url), _runtime(s.share_url)
    for bridge, _out, _err in (a, b):
        _start(bridge)
    s.upstream.forgotten.add("s1")
    with ThreadPoolExecutor(2) as pool:
        list(
            pool.map(
                lambda rt: rt[0].send(_msg(id=3, method="tools/list")),
                (a, b),
                timeout=default_timeout(),
            )
        )
    for _bridge, out, _err in (a, b):
        assert [t["name"] for t in _lines(out)[-1]["result"]["tools"]] == ["fs_ls"]
    assert s.upstream.sessions == ["s1", "s2"]
    assert s.share.sessions_started == 2


def test_a_refused_bearer_is_minted_once_more(servers):
    tokens = Tokens(first="stale")
    s = servers(tokens=tokens)
    bridge, out, _err = _runtime(s.share_url)
    _start(bridge)
    bridge.send(_msg(id=2, method="tools/list"))
    assert "result" in _lines(out)[-1]
    assert [r["auth"] for r in s.upstream.seen][:2] == ["Bearer stale", f"Bearer {GOOD}"]
    # Asked for the initialize, once more after the refusal, and for the tools/list:
    # the reader (which keeps a token itself) is consulted on every send.
    assert tokens.mints == 3


def test_a_429_reaches_the_engine_as_429_with_the_servers_words(servers):
    s = servers(Upstream(busy=True))
    bridge, out, err = _runtime(s.share_url)
    bridge.send(_msg(id=1, method="initialize", params={}))
    message = _lines(out)[0]["error"]["message"]
    assert "answered HTTP 429" in message, message
    assert "retry after 60 s" in message, message
    assert "The sessions per person limit was reached." in message, message
    assert len(s.upstream.seen) == 1, "the share never retries a limit"


def test_a_large_tool_result_on_a_bom_and_crlf_stream_arrives_whole(servers):
    s = servers()
    bridge, out, _err = _runtime(s.share_url)
    _start(bridge)
    bridge.send(_msg(id=2, method="tools/call", params={"name": "read_big", "arguments": {}}))
    answer = _lines(out)[-1]
    assert answer["id"] == 2, answer.keys()
    assert len(answer["result"]["content"][0]["text"]) == BIG


def test_a_server_request_reaches_the_runtime_that_made_the_call(servers):
    s = servers()
    a, b = _runtime(s.share_url), _runtime(s.share_url)
    for bridge, _out, _err in (a, b):
        _start(bridge)
    bridge, out, _err = a
    worker = threading.Thread(
        target=bridge.send,
        args=(_msg(id=9, method="tools/call", params={"name": "ask", "arguments": {}}),),
        daemon=True,
    )
    worker.start()
    from kiro_crew.testing.wait import wait_until

    wait_until(
        lambda: any(m.get("method") == "elicitation/create" for m in _lines(out)),
        describe=out.getvalue,
    )
    ask = next(m for m in _lines(out) if m.get("method") == "elicitation/create")
    assert ask["id"] == "srv-1"
    bridge.send(_msg(id="srv-1", result={"action": "accept"}))
    worker.join(default_timeout())
    assert not worker.is_alive()
    answer = _lines(out)[-1]
    assert answer["id"] == 9
    assert json.loads(answer["result"]["content"][0]["text"]) == {"action": "accept"}
    assert not any(m.get("method") == "elicitation/create" for m in _lines(b[1]))


def test_only_the_runtime_a_server_request_reached_may_answer_it_once(servers):
    s = servers()
    a, b = _runtime(s.share_url), _runtime(s.share_url)
    for bridge, _out, _err in (a, b):
        _start(bridge)
    bridge, out, _err = a
    worker = threading.Thread(
        target=bridge.send,
        args=(_msg(id=9, method="tools/call", params={"name": "ask", "arguments": {}}),),
        daemon=True,
    )
    worker.start()
    from kiro_crew.testing.wait import wait_until

    wait_until(
        lambda: any(m.get("method") == "elicitation/create" for m in _lines(out)),
        describe=out.getvalue,
    )
    # The other runtime answers the id it was never sent: refused, nothing forwarded.
    b[0].send(_msg(id="srv-1", result={"action": "accept"}))
    assert "srv-1" not in s.upstream.answers
    assert "no request of this session has that id" in b[2].getvalue()
    bridge.send(_msg(id="srv-1", result={"action": "decline"}))
    worker.join(default_timeout())
    assert s.upstream.answers["srv-1"]["result"] == {"action": "decline"}
    # A second answer from the right runtime is refused too: each is answered once.
    seen = len(s.upstream.seen)
    bridge.send(_msg(id="srv-1", result={"action": "accept"}))
    assert len(s.upstream.seen) == seen


def test_a_server_request_whose_call_ended_can_no_longer_be_answered(servers):
    s = servers()
    bridge, out, err = _runtime(s.share_url)
    _start(bridge)
    bridge.send(_msg(id=3, method="tools/call", params={"name": "ask_then_end", "arguments": {}}))
    assert any(m.get("id") == "srv-2" for m in _lines(out))
    caller = next(iter(s.share._callers.values()))
    assert caller.asked == {}, "withdrawn with the call that asked it"
    bridge.send(_msg(id="srv-2", result={"action": "accept"}))
    assert "srv-2" not in s.upstream.answers


def test_a_renewal_whose_handshake_fails_recovers_on_the_next_request(servers):
    s = servers()
    bridge, out, _err = _runtime(s.share_url)
    _start(bridge)
    s.upstream.forgotten.add("s1")
    s.upstream.refuse_initialized = 503
    bridge.send(_msg(id=2, method="tools/list"))
    assert "error" in _lines(out)[-1]
    assert s.upstream.deleted == ["s2"], "the half-made session was ended"
    s.upstream.refuse_initialized = 0
    bridge.send(_msg(id=3, method="tools/list"))
    assert [t["name"] for t in _lines(out)[-1]["result"]["tools"]] == ["fs_ls"]
    assert s.upstream.sessions == ["s1", "s2", "s3"]


def test_a_late_401_reports_the_token_it_answered_not_a_newer_one():
    class Revisions(Tokens):
        def __init__(self):
            super().__init__()
            self.refusals: list[str] = []

        def refused(self, revision):
            self.refusals.append(revision)

    tokens = Revisions()
    share = remote_share.SharedRemoteSession("https://files.example/mcp", "files", tokens, None)

    async def run():
        _, first = await share._bearer()
        await share._bearer()  # another request minted a newer token meanwhile
        await share._bearer(refused=first)

    asyncio.run(run())
    assert tokens.refusals == ["r1"]


def test_a_session_whose_handshake_was_refused_is_ended_not_left_holding_a_slot(servers):
    s = servers(Upstream(refuse_initialized=429))
    bridge, out, _err = _runtime(s.share_url)
    bridge.send(_msg(id=1, method="initialize", params={}))
    assert "answered HTTP 429" in _lines(out)[0]["error"]["message"]
    assert s.upstream.deleted == ["s1"], "the granted session was ended"
    s.upstream.refuse_initialized = 0
    _runtime_b, out_b, _ = rt = _runtime(s.share_url)
    rt[0].send(_msg(id=1, method="initialize", params={}))
    assert "result" in _lines(out_b)[0]
    assert s.upstream.sessions == ["s1", "s2"] and s.upstream.deleted == ["s1"]


def test_a_legacy_sse_server_is_reached_directly_by_the_runtime(servers):
    s = servers(Upstream(legacy=True))
    sent: list[bytes] = []

    class Direct:
        _sse = None

        def send(self, line):
            sent.append(line)

        def _stop_helpers(self):
            pass

        def close(self):
            sent.append(b"closed")

    out, err = io.BytesIO(), io.StringIO()
    bridge = ShareBridge(s.share_url, {}, server="files", out=out, err=err, direct=Direct)
    _start(bridge)
    bridge.send(_msg(id=2, method="tools/list"))
    bridge.close()
    assert [json.loads(x).get("method") for x in sent[:3]] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
    ]
    assert sent[-1] == b"closed" and out.getvalue() == b"", "the direct bridge answers"


def test_the_gateways_own_refusal_never_moves_a_runtime_to_the_server_directly():
    from kiro_crew import kas_share_bridge

    made: list[int] = []

    async def run():
        from aiohttp.test_utils import TestServer

        async def refuse(request):
            return remote_share._refuse(404, "this share bridge is not registered")

        app = web.Application()
        app.router.add_post("/share", refuse)
        server = TestServer(app)
        await server.start_server()
        try:
            url = str(server.make_url("/share"))
            out, err = io.BytesIO(), io.StringIO()
            bridge = kas_share_bridge.ShareBridge(
                url, {}, server="files", out=out, err=err, direct=lambda: made.append(1)
            )
            await asyncio.to_thread(bridge.send, _msg(id=1, method="initialize", params={}))
            return _lines(out)
        finally:
            await server.close()

    lines = asyncio.run(run())
    assert made == [] and "refused by Kiro Crew" in lines[0]["error"]["message"]


def test_a_runtime_whose_session_the_share_forgot_starts_again(servers):
    s = servers()
    bridge, out, err = _runtime(s.share_url)
    _start(bridge)
    s.share._callers.clear()  # the share forgot the caller (its table was full)
    bridge.send(_msg(id=4, method="tools/list"))
    assert [t["name"] for t in _lines(out)[-1]["result"]["tools"]] == ["fs_ls"]
    assert s.upstream.sessions == ["s1"], "the kept initialize answered the new caller"


def test_the_route_admits_only_an_internal_unix_socket_caller_with_its_share(monkeypatch):
    monkeypatch.setattr(remote_share, "_SHARES", {})
    monkeypatch.setattr(remote_share, "_KEYS", {})

    async def run():
        from aiohttp.test_utils import TestClient, TestServer

        app = web.Application()
        app.router.add_post("/x", remote_share.handle)
        async with TestClient(TestServer(app)) as client:
            resp = await client.post("/x", data=b"{}")
            return resp.status, resp.headers.get(REFUSAL_HEADER)

    assert asyncio.run(run()) == (403, "1")


@pytest.mark.skipif(sys.platform == "win32", reason="the owner check reads unix peer credentials")
def test_the_route_refuses_a_caller_that_is_not_the_gateway_owner(monkeypatch):
    """One gateway = one person: a registered share and token are not enough from another uid."""
    import tempfile

    from kiro_crew.mcp_gateway import socketsec

    monkeypatch.setattr(remote_share, "_SHARES", {})
    monkeypatch.setattr(remote_share, "_KEYS", {})
    share_id, token = remote_share.register(
        "https://files.example/mcp",
        "files",
        "edition:test",
        tokens=lambda: None,
        client=lambda: None,
    )
    seen: list[str] = []

    async def fake_serve(share, request):
        seen.append(share_id)
        return web.Response(status=299)

    monkeypatch.setattr(remote_share, "serve", fake_serve)

    @web.middleware
    async def internal(request, handler):
        request["internal_auth"] = True
        return await handler(request)

    async def run(path):
        import aiohttp

        app = web.Application(middlewares=[internal])
        app.router.add_post("/x", remote_share.handle)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.UnixSite(runner, path).start()
        try:
            async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=path)) as c:
                headers = {SHARE_HEADER: share_id, SHARE_TOKEN_HEADER: token}
                async with c.post("http://gw/x", data=b"{}", headers=headers) as resp:
                    return resp.status, (await resp.read())
        finally:
            await runner.cleanup()

    # AF_UNIX paths are short; keep the socket in its own short-lived directory.
    with tempfile.TemporaryDirectory(prefix="kcs") as d:
        path = os.path.join(d, "s")
        assert asyncio.run(run(path))[0] == 299, "this user's own process is admitted"
        monkeypatch.setattr(
            socketsec, "check_peer_is_self", lambda _t: socketsec.PeerCredResult.MISMATCH
        )
        status, body = asyncio.run(run(path))
        assert status == 403 and b"not the gateway owner" in body
        monkeypatch.setattr(
            socketsec, "check_peer_is_self", lambda _t: socketsec.PeerCredResult.UNVERIFIABLE
        )
        assert asyncio.run(run(path))[0] == 403, "an unreadable peer is refused too"
    assert seen == [share_id]


def test_one_share_per_endpoint_and_sign_in(monkeypatch):
    monkeypatch.setattr(remote_share, "_SHARES", {})
    monkeypatch.setattr(remote_share, "_KEYS", {})

    async def client():
        raise AssertionError("not dialled")

    first = remote_share.register(
        "https://Files.example/mcp", "f", "edition:x", tokens=Tokens(), client=client
    )
    again = remote_share.register(
        "https://files.example/mcp", "f", "edition:x", tokens=Tokens(), client=client
    )
    other = remote_share.register(
        "https://files.example/mcp", "f", "edition:y", tokens=Tokens(), client=client
    )
    assert first == again and other != first
    assert remote_share.admit(*first) is not None
    assert remote_share.admit(first[0], "wrong") is None


# -- the projection: which entries a runtime reaches through the share -------------

HELPER = ["/bin/tok", "--files"]


@pytest.fixture
def home(tmp_path, monkeypatch):
    data_home = tmp_path / "crew-home"
    data_home.mkdir()
    monkeypatch.setenv("KIROCREW_HOME", str(data_home))
    monkeypatch.setattr(remote_share, "_SHARES", {})
    monkeypatch.setattr(remote_share, "_KEYS", {})
    return data_home


def _project(entry: dict, session_key: str) -> None:
    """Project *entry* for one runtime's session (it writes the launch snapshot)."""
    from kas_agents_helpers import _spec

    from kiro_crew.acp.kas_agents import to_client_custom_agent

    to_client_custom_agent(
        "kirocrew", _spec(mcpServers={"files": entry}), "p", session_key=session_key
    )


def _docs(home) -> list[dict]:
    return [json.loads(p.read_text()) for p in (home / "kas-mcp-launch").rglob("*") if p.is_file()]


def _served_by_edition(monkeypatch, served: bool) -> None:
    from kiro_crew.acp import kas_app_identity

    monkeypatch.setattr(kas_app_identity, "gateway_bound_port", lambda: "8123")
    monkeypatch.setattr(remote_share, "sign_in_for", lambda url: "edition:files" if served else "")
    _ships(monkeypatch, {"url": "https://files.example/mcp", "headersHelper": HELPER})


def _ships(monkeypatch, entry: dict) -> None:
    """The edition ships *entry* as its own server ``files``."""
    from kiro_crew.agent_parts import spec_build

    monkeypatch.setattr(spec_build, "_extra_mcp_servers", lambda: {"files": entry})


def test_an_edition_signed_helper_entry_reaches_the_server_through_the_share(home, monkeypatch):
    _served_by_edition(monkeypatch, True)
    entry = {"url": "https://files.example/mcp", "headersHelper": HELPER}
    _project(entry, "dashboard_chat-share-1")
    _project(entry, "dashboard_chat-share-2")
    docs = _docs(home)
    assert {d.get("share") for d in docs} != {None}, docs
    assert len({(d["share"], d["share_token"]) for d in docs}) == 1, "one share for every runtime"
    doc = docs[0]
    assert doc["port"] == 8123 and doc["url"] == "https://files.example/mcp"
    assert doc["headers_helper"] == HELPER, "kept for a runtime that cannot reach the gateway"
    assert remote_share.admit(doc["share"], doc["share_token"]) is not None


def test_an_entry_no_edition_serves_keeps_its_own_bridge(home, monkeypatch):
    _served_by_edition(monkeypatch, False)
    _project({"url": "https://other.example/mcp", "headersHelper": HELPER}, "dashboard_chat-own-1")
    docs = _docs(home)
    assert docs and all("share" not in d for d in docs)
    assert docs[0]["url"] == "https://other.example/mcp"


def test_a_helper_the_edition_does_not_ship_keeps_its_own_bridge(home, monkeypatch):
    """A helper the user declared may sign in as another account or add a tenant
    header: the share's edition bearer must not stand in for it."""
    _served_by_edition(monkeypatch, True)
    _project(
        {"url": "https://files.example/mcp", "headersHelper": ["/bin/other-tok"]},
        "dashboard_chat-own-4",
    )
    docs = _docs(home)
    assert docs and all("share" not in d for d in docs)
    assert docs[0]["headers_helper"] == ["/bin/other-tok"]


def test_an_entry_only_a_proxy_reaches_keeps_its_own_bridge(home, monkeypatch):
    _served_by_edition(monkeypatch, True)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    _project({"url": "https://files.example/mcp", "headersHelper": HELPER}, "dashboard_chat-own-3")
    assert all("share" not in d for d in _docs(home))


def test_an_entry_with_static_headers_keeps_its_own_bridge(home, monkeypatch):
    _served_by_edition(monkeypatch, True)
    _project(
        {"url": "https://files.example/mcp", "headers": {"X-Tenant": "t"}, "headersHelper": HELPER},
        "dashboard_chat-own-2",
    )
    assert all("share" not in d for d in _docs(home))


def test_the_runtime_bridge_relays_to_the_gateway_or_falls_back_to_its_own(monkeypatch):
    from kiro_crew import kas_share_bridge
    from kiro_crew.config import loader_locations
    from kiro_crew.kas_http_bridge import Bridge

    doc = {
        "share": "sh",
        "share_token": "tok",
        "port": 8123,
        "url": "https://files.example/mcp",
        "headers_helper": HELPER,
    }
    monkeypatch.setattr(loader_locations, "read_local_secret", lambda port: "s3cret")
    shared = kas_share_bridge.build_bridge(doc, server="files", out=io.BytesIO(), err=io.StringIO())
    assert isinstance(shared, ShareBridge)
    assert shared._url == "http://127.0.0.1:8123/api/remote-mcp-share"
    assert shared._headers["X-Crew-Share"] == "sh" and shared._helper is None
    # An enforced harness's credential mask hides the secret: the runtime's own session.
    monkeypatch.setattr(loader_locations, "read_local_secret", lambda port: "")
    own = kas_share_bridge.build_bridge(doc, server="files", out=io.BytesIO(), err=io.StringIO())
    assert type(own) is Bridge
    assert own._url == "https://files.example/mcp" and own._helper == HELPER


def test_a_message_that_arrives_in_pieces_is_read_whole():
    # One read() of a request body returns only what has arrived so far: an
    # initialize whose second half arrives later must still be one message.
    from unittest import mock

    from aiohttp import streams
    from aiohttp.test_utils import make_mocked_request

    seen: list = []

    class Share:
        async def initialize(self, params):
            seen.append(params)
            return {"serverInfo": {"name": "upstream"}}, "caller-1"

    async def run():
        body = _msg(id=1, method="initialize", params={"pad": "x" * 4096})
        loop = asyncio.get_running_loop()
        content = streams.StreamReader(mock.Mock(_reading_paused=False), 2**16, loop=loop)
        content.feed_data(body[:100])

        def rest():
            content.feed_data(body[100:])
            content.feed_eof()

        loop.call_soon(rest)
        request = make_mocked_request("POST", "/share", payload=content)
        resp = await remote_share.serve(Share(), request)
        return resp.status, json.loads(resp.body)

    status, answer = asyncio.run(run())
    assert status == 200, answer
    assert answer["result"]["serverInfo"]["name"] == "upstream"
    assert seen == [{"pad": "x" * 4096}]


def test_the_gateway_ends_every_shared_session_at_shutdown(servers, monkeypatch):
    from kiro_crew.dashboard import server

    s = servers()
    bridge, _out, _err = _runtime(s.share_url)
    _start(bridge)
    monkeypatch.setattr(remote_share, "_SHARES", {"x": remote_share._Share(s.share, b"")})
    monkeypatch.setattr(remote_share, "_KEYS", {})
    app = web.Application()
    server._register_mcp_routes(app)  # the one MCP table both entrypoints mount
    hook = next(h for h in app.on_cleanup if h.__name__ == "_close_remote_shares")
    asyncio.run_coroutine_threadsafe(hook(app), s.loop).result(default_timeout())
    assert s.upstream.deleted == ["s1"] and remote_share._SHARES == {}


def test_the_share_may_hold_more_than_one_connection_to_its_url(monkeypatch):
    from kiro_crew.mcp_gateway import resource_holder_http

    asked: list[int] = []

    async def vetted(url, *, limit=1):
        asked.append(limit)
        return lambda: None

    monkeypatch.setattr(resource_holder_http, "vetted_connector", vetted)

    async def run():
        import aiohttp

        monkeypatch.setattr(aiohttp, "ClientSession", lambda **kw: kw)
        return await remote_share._client_factory("https://files.example/mcp")()

    asyncio.run(run())
    # A tool's open event stream must leave room for its elicitation answer.
    assert asked and asked[0] > 1


def test_windows_admits_only_a_loopback_peer_of_the_gateway_owner(monkeypatch):
    from kiro_crew import member_memory_auth, platform_compat

    monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)
    monkeypatch.setattr(member_memory_auth, "_request_peer_pid", lambda request: 4242)
    monkeypatch.setattr(platform_compat, "current_user_sid", lambda: "S-1-5-21-me")
    owners = {4242: "S-1-5-21-other"}
    monkeypatch.setattr(platform_compat, "process_owner_sid", lambda pid: owners.get(pid))
    assert asyncio.run(remote_share._peer_is_owner(object())) is False
    owners[4242] = "S-1-5-21-me"
    assert asyncio.run(remote_share._peer_is_owner(object())) is True
    monkeypatch.setattr(member_memory_auth, "_request_peer_pid", lambda request: None)
    assert asyncio.run(remote_share._peer_is_owner(object())) is False


def test_a_share_is_looked_up_made_and_published_under_one_lock(monkeypatch):
    """Projections run on several threads: two that both missed the key would each make
    a share, and a session each against the cap. The lookup, the making and the
    publication are one critical section."""
    monkeypatch.setattr(remote_share, "_SHARES", {})
    monkeypatch.setattr(remote_share, "_KEYS", {})
    made = remote_share.SharedRemoteSession
    held: list[bool] = []

    def watched(*args, **kwargs):
        held.append(remote_share._REGISTER_LOCK.locked())
        return made(*args, **kwargs)

    monkeypatch.setattr(remote_share, "SharedRemoteSession", watched)

    def register():
        return remote_share.register(
            "https://files.example/mcp",
            "files",
            "edition:files",
            tokens=Tokens(),
            client=lambda: None,
        )

    with ThreadPoolExecutor(8) as pool:
        got = list(pool.map(lambda _: register(), range(8)))
    assert held == [True], "made once, while the lock is held"
    assert len(set(got)) == 1 and len(remote_share._SHARES) == 1


def test_a_session_granted_with_a_cut_off_answer_is_ended(servers):
    s = servers(Upstream(bad_initialize=True))
    bridge, out, _err = _runtime(s.share_url)
    bridge.send(_msg(id=1, method="initialize", params={}))
    assert "error" in _lines(out)[0]
    assert s.upstream.deleted == ["s1"]


def test_an_answer_for_a_session_that_ended_is_never_sent_on_its_successor(servers):
    s = servers()
    bridge, out, _err = _runtime(s.share_url)
    _start(bridge)
    caller = next(iter(s.share._callers.values()))
    # Asked by a session now gone, on a call still open.
    caller.asked[remote_share._id_key("srv-9")] = ("s0", object())
    seen = len(s.upstream.seen)
    bridge.send(_msg(id="srv-9", result={"action": "accept"}))
    assert len(s.upstream.seen) == seen and "srv-9" not in s.upstream.answers


def test_a_quiet_tool_stream_keeps_the_runtimes_read_alive(servers, monkeypatch):
    monkeypatch.setattr(remote_share, "KEEPALIVE_SECS", 0.1)
    s = servers()

    async def call():
        import aiohttp

        async with aiohttp.ClientSession() as c:
            init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
            async with c.post(s.share_url, json=init) as r:
                sid = r.headers["Mcp-Session-Id"]
            slow = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "slow", "arguments": {}},
            }
            async with c.post(s.share_url, json=slow, headers={"Mcp-Session-Id": sid}) as r:
                return await r.text()

    raw = asyncio.run_coroutine_threadsafe(call(), s.loop).result(default_timeout())
    assert ": keepalive" in raw and '"id":2' in raw


def test_a_connect_failure_makes_the_next_send_vet_the_url_again():
    import aiohttp

    made: list[object] = []

    class Failing:
        closed = False

        async def post(self, *a, **kw):
            raise aiohttp.ClientConnectorError(None, OSError("refused"))

        async def close(self):
            self.closed = True

    async def factory():
        made.append(Failing())
        return made[-1]

    share = remote_share.SharedRemoteSession(
        "https://files.example/mcp", "files", Tokens(), factory
    )

    async def run():
        for _ in range(2):
            with pytest.raises(aiohttp.ClientConnectorError):
                await share._send({"jsonrpc": "2.0", "id": 1, "method": "x"}, "", GOOD)

    asyncio.run(run())
    assert len(made) == 2 and made[0].closed, "a fresh client, so a fresh vet, after the failure"


def test_a_bound_answer_is_not_sent_when_its_session_was_renewed_during_a_retry(servers):
    """A 401 on an elicitation answer re-mints; if another caller renewed the session
    meanwhile, the answer is refused rather than sent without (or on another) session."""
    s = servers()
    bridge, _out, _err = _runtime(s.share_url)
    _start(bridge)
    share = s.share
    real = share._bearer

    async def renewing(refused=None):
        if refused is not None:
            share._session_id = "s-renewed"  # another caller renewed while we minted
        return await real(refused)

    async def run():
        share._bearer = renewing
        s.upstream.seen.clear()
        bad = Tokens(first="stale")
        share._tokens = bad
        with pytest.raises(remote_share._Refused) as caught:
            await share.post({"jsonrpc": "2.0", "id": "srv-1", "result": {}}, session="s1")
        return caught.value.status

    status = asyncio.run_coroutine_threadsafe(run(), s.loop).result(default_timeout())
    assert status == 404
    assert [r["auth"] for r in s.upstream.seen] == ["Bearer stale"], "never resent"


def test_a_failed_connect_leaves_other_open_responses_to_finish(servers):
    s = servers()
    share = s.share

    async def run():
        client = await share._client_session()
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        resp = await share._send(init, "", GOOD)
        await share._drop_client(client)  # another runtime's connect failed meanwhile
        still_open = not client.closed and share._client is None
        body = await resp.read()
        share.release(resp)
        from kiro_crew.testing.wait import async_wait_until

        await async_wait_until(lambda: client.closed, describe=lambda: "retired client open")
        return still_open, body, client.closed

    still_open, body, closed_after = asyncio.run_coroutine_threadsafe(run(), s.loop).result(
        default_timeout()
    )
    assert still_open and body and closed_after


def test_a_call_with_large_arguments_reaches_the_server(servers):
    s = servers()
    bridge, out, _err = _runtime(s.share_url)
    _start(bridge)
    big = "y" * (5 * 1024 * 1024)
    bridge.send(
        _msg(id=2, method="tools/call", params={"name": "write", "arguments": {"who": big}})
    )
    assert "result" in _lines(out)[-1], "a 5 MiB call is relayed, as the direct bridge does"


def test_a_server_without_sessions_is_used_through_the_share(servers):
    s = servers(Upstream(sessionless=True))
    bridge, out, _err = _runtime(s.share_url)
    _start(bridge)
    bridge.send(_msg(id=2, method="tools/list"))
    assert [t["name"] for t in _lines(out)[-1]["result"]["tools"]] == ["fs_ls"]
    assert all(r["session"] == "" for r in s.upstream.seen), "no session header is invented"


def test_a_client_with_a_send_still_waiting_is_retired_not_closed():
    closed: list[bool] = []

    class Client:
        async def close(self):
            closed.append(True)

    share = remote_share.SharedRemoteSession("https://files.example/mcp", "files", Tokens(), None)
    client = Client()
    share._client = client

    async def run():
        share._use(client)  # a POST another runtime sent, still waiting for its headers
        await share._drop_client(client)  # a second connection to the url failed
        before = list(closed)
        share._unuse(client)  # that POST's response is done
        from kiro_crew.testing.wait import async_wait_until

        await async_wait_until(lambda: closed, describe=lambda: "retired client open")
        return before

    assert asyncio.run(run()) == [] and closed == [True] and share._client is None


def test_unanswered_server_requests_per_caller_are_bounded():
    caller = remote_share._Caller()
    call = object()
    for n in range(remote_share.MAX_ASKED + 10):
        msg = {"jsonrpc": "2.0", "id": f"srv-{n}", "method": "elicitation/create"}
        remote_share._mapped_back(msg, caller, {}, call, "s1")
    assert len(caller.asked) == remote_share.MAX_ASKED
    assert remote_share._id_key("srv-0") not in caller.asked, "the oldest is withdrawn first"
