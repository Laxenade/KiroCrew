"""One upstream MCP session per remote server, shared by every agent runtime of the gateway.

A KAS engine runs one MCP pool per process, so each agent runtime opened its own
session on a remote (``url``) server through its own header bridge
(:mod:`kiro_crew.kas_http_bridge`). A hosted server that caps sessions per person
(the same cap the remote resource holder names, RFC remote-resource-subscriptions
§4.11.3) then refuses the runtimes past its cap with 429. For a url entry whose
endpoint an edition sign-in provider serves (``remote_sign_in.provider_for``: the
gateway person's own sign-in, so one session is the right number), each runtime's
bridge talks to this gateway instead (:mod:`kiro_crew.kas_share_bridge`), and this
module relays every message over ONE upstream Streamable HTTP session:

* ``initialize`` goes upstream once, with the first caller's params; its result is
  kept and every later caller's ``initialize`` is answered from it. Each caller gets
  a downstream session id of its own; ``notifications/initialized`` is not sent again.
* A caller's request goes upstream under an id unique to the shared session, and
  every answer on that request's own POST (JSON or an event stream) comes back on
  the caller's POST with the caller's id. ``notifications/cancelled`` and a request's
  ``progressToken`` are mapped the same way. A server request on that stream (an
  elicitation) reaches that caller unchanged; its answer is forwarded unchanged.
* The bearer is the provider's (the remote holder's :class:`ProviderTokenReader`),
  added here and never returned. A 401 mints once more and resends once; a 404 on
  the shared session (the server forgot it) starts a new one with the kept
  ``initialize`` and resends once. Any other refusal (a 429 limit, a 5xx) is
  relayed with its status, ``Retry-After`` and body, and never retried here.

No GET listen stream is opened, as the bridge opens none: resource subscriptions
stay on the holder's own link. No bearer, header value or message body is logged.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import itertools
import json
import logging
import secrets
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

#: The route a share bridge posts to (a strict internal path, Unix socket only).
SHARE_PATH = "/api/remote-mcp-share"
SHARE_HEADER = "X-Crew-Share"
SHARE_TOKEN_HEADER = "X-Crew-Share-Token"
#: Marks an answer as the gateway's own refusal, not the remote server's.
REFUSAL_HEADER = "X-Crew-Share-Refusal"
_SESSION_HEADER = "Mcp-Session-Id"
_PROTOCOL_HEADER = "MCP-Protocol-Version"
#: Most of a refusal's body relayed to the caller.
_MAX_REFUSAL_BYTES = 16 * 1024
#: Largest single message relayed, either way: a tool result (a file read) or a call's
#: arguments (a file written) can be large.
MAX_MESSAGE_BYTES = 64 * 1024 * 1024
#: How long one read from the server may block: a tool call can run for minutes.
READ_TIMEOUT_SECS = 600.0
#: How often an open tool stream sends the runtime a comment line, well inside the
#: bridge's own 600 s read timeout.
KEEPALIVE_SECS = 30.0
#: Downstream sessions kept per share; the oldest is forgotten first. A forgotten
#: caller is answered 404 and initializes again, which the kept result answers.
MAX_CALLERS = 4096
#: Unanswered server requests kept per caller; the oldest is withdrawn first.
MAX_ASKED = 64
#: How long ending one upstream session may take (gateway shutdown waits on it).
_CLOSE_TIMEOUT_SECS = 5.0
#: Connections the share may hold open to its one vetted url: a tool's event stream
#: stays open while it runs, and its elicitation answer and every other runtime's
#: requests need connections of their own beside it.
_CONNECTIONS = 32
_JSONRPC_SERVER_ERROR = -32000


class _Refused(Exception):
    """The remote server refused a message: relayed to the caller as it answered."""

    def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.headers = headers
        self.body = body


@dataclass
class _Caller:
    #: The caller's own ids of its requests in flight, by the upstream id they went as.
    inflight: dict[Any, str] = field(default_factory=dict)
    #: Server requests (elicitations) delivered to this caller and not yet answered,
    #: by :func:`_id_key`, each with the upstream session that asked it and the call
    #: whose stream carried it: only this caller may answer each, once, only on that
    #: session, and only while that call is open. At most :data:`MAX_ASKED`.
    asked: "OrderedDict[str, tuple[str, object]]" = field(default_factory=OrderedDict)


def _id_key(value: Any) -> str:
    """A JSON-RPC id as a set key that keeps ``1`` and ``"1"`` apart."""
    return json.dumps(value, sort_keys=True)


#: Reads the current bearer: ``.access_token`` and ``.revision``, or ``None``.
TokenReader = Callable[[], Awaitable[Any]]
#: Makes the aiohttp client session the share posts with.
ClientFactory = Callable[[], Awaitable[Any]]


class SharedRemoteSession:
    """One upstream MCP session on one url, relayed for every caller."""

    def __init__(self, url: str, server: str, tokens: TokenReader, client: ClientFactory) -> None:
        self.url = url
        self.server = server
        self._tokens = tokens
        self._client_factory = client
        self._client: Any = None
        self._token: Any = None
        self._session_id = ""
        self._protocol = ""
        self._init_params: Optional[dict[str, Any]] = None
        self._init_result: Optional[dict[str, Any]] = None
        self._lock = asyncio.Lock()
        self._ids = itertools.count(1)
        self._callers: "OrderedDict[str, _Caller]" = OrderedDict()
        #: The client each open response came from, by ``id(response)``.
        self._leases: dict[int, Any] = {}
        #: Clients no new send uses, each closed with its last use.
        self._retired: list[Any] = []
        #: Sends in progress or responses open, by ``id(client)``.
        self._users: dict[int, int] = {}
        #: Upstream sessions this share started (for tests and the E2E).
        self.sessions_started = 0

    # -- callers -------------------------------------------------------------

    def _new_caller(self) -> str:
        sid = secrets.token_urlsafe(24)
        self._callers[sid] = _Caller()
        while len(self._callers) > MAX_CALLERS:
            self._callers.popitem(last=False)
        return sid

    def caller(self, sid: str) -> Optional[_Caller]:
        found = self._callers.get(sid)
        if found is not None:
            self._callers.move_to_end(sid)
        return found

    def forget(self, sid: str) -> None:
        self._callers.pop(sid, None)

    # -- upstream ------------------------------------------------------------

    async def _bearer(self, refused: Any = None) -> tuple[str, Any]:
        """``(bearer, token)`` for one send. The reader is asked every time: it keeps the
        token until expiry itself, and checks each time that the provider still serves
        this endpoint under this sign-in. *refused* is the token a 401 answered, reported
        by its own revision, so a late 401 never drops a newer token."""
        if refused is not None:
            report = getattr(self._tokens, "refused", None)
            if callable(report):
                report(getattr(refused, "revision", ""))
        token = await self._tokens()
        access = getattr(token, "access_token", None)
        if not isinstance(access, str) or not access:
            raise _Refused(401, {}, b'{"error":"not_signed_in"}')
        self._token = token
        return access, token

    def _headers(
        self, bearer: str, session_id: str, protocol: Optional[str] = None
    ) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {bearer}",
        }
        if session_id:
            headers[_SESSION_HEADER] = session_id
        version = self._protocol if protocol is None else protocol
        if version:
            headers[_PROTOCOL_HEADER] = version
        return headers

    async def _client_session(self) -> Any:
        if self._client is None or getattr(self._client, "closed", False):
            self._client = await self._client_factory()
        return self._client

    def _use(self, client: Any) -> None:
        """Count a send on *client*, from before its POST until its response is released."""
        self._users[id(client)] = self._users.get(id(client), 0) + 1

    def _unuse(self, client: Any) -> None:
        """End one use of *client*; a retired client closes with its last use."""
        left = self._users.get(id(client), 1) - 1
        if left > 0:
            self._users[id(client)] = left
            return
        self._users.pop(id(client), None)
        if client in self._retired:
            self._retired.remove(client)
            asyncio.ensure_future(_close_client(client))

    async def _drop_client(self, client: Any) -> None:
        """Retire *client*: no new send uses it. It is closed with its last use, so a
        call another runtime already sent on it (waiting for headers, or reading a
        stream) ends as it would have."""
        if self._client is client:
            self._client = None
        if self._users.get(id(client), 0) > 0:
            if client not in self._retired:
                self._retired.append(client)
        else:
            await _close_client(client)

    def release(self, resp: Any) -> None:
        """Release a response :meth:`post` returned, ending its use of the client."""
        resp.release()
        client = self._leases.pop(id(resp), None)
        if client is not None:
            self._unuse(client)

    async def _send(
        self, frame: dict[str, Any], session_id: str, bearer: str, protocol: Optional[str] = None
    ) -> Any:
        """POST *frame*; the open aiohttp response, or :class:`_Refused` for a non-2xx."""
        import aiohttp

        client = await self._client_session()
        self._use(client)
        try:
            resp = await client.post(
                self.url,
                data=json.dumps(frame, separators=(",", ":")),
                headers=self._headers(bearer, session_id, protocol),
                allow_redirects=False,
            )
        except aiohttp.ClientConnectorError:
            # Nothing was sent. The client is pinned to the addresses vetted when it was
            # made; a fresh one vets the url again, so a host that moved is reached at
            # its new address on the next send. This send is not replayed.
            self._unuse(client)
            await self._drop_client(client)
            raise
        except BaseException:
            self._unuse(client)
            raise
        if 200 <= resp.status < 300:
            self._leases[id(resp)] = client
            return resp
        try:
            body = await _read_all(resp.content, _MAX_REFUSAL_BYTES, cut=True) or b""
        finally:
            resp.release()
            self._unuse(client)
        relayed = {k: resp.headers[k] for k in ("Retry-After", "Content-Type") if k in resp.headers}
        raise _Refused(resp.status, relayed, body)

    async def _start(self, params: dict[str, Any]) -> dict[str, Any]:
        """Initialize a new upstream session with *params* and publish it; its ``result``.

        Under the lock. The session id, protocol and result are published together, only
        once ``notifications/initialized`` was accepted; until then nothing changes, and a
        session the server granted for a handshake that did not finish is ended.
        """
        frame = {
            "jsonrpc": "2.0",
            "id": f"kc-share-init-{next(self._ids)}",
            "method": "initialize",
            "params": params,
        }
        bearer, token = await self._bearer()
        try:
            resp = await self._send(frame, "", bearer, "")
        except _Refused as exc:
            if exc.status != 401:
                raise
            bearer, token = await self._bearer(refused=token)
            resp = await self._send(frame, "", bearer, "")
        session_id = resp.headers.get(_SESSION_HEADER, "")
        protocol = ""
        try:
            try:
                answer = None
                async for msg in _messages(resp):
                    if msg.get("id") == frame["id"] and "method" not in msg:
                        answer = msg
                        break
            finally:
                self.release(resp)
            if answer is None or not isinstance(answer.get("result"), dict):
                error = answer.get("error") if isinstance(answer, dict) else None
                raise _Refused(
                    502, {"Content-Type": "application/json"}, json.dumps(error).encode()
                )
            result = answer["result"]
            version = result.get("protocolVersion")
            protocol = version if isinstance(version, str) else ""
            resp = await self._send(
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                session_id,
                bearer,
                protocol,
            )
            self.release(resp)
        except BaseException:
            # The server granted a session the handshake did not finish (its answer was
            # cut off, malformed, or the handshake refused): end it, so a retry does not
            # hold a second slot against the cap.
            await self._end(session_id, bearer, protocol)
            raise
        self._session_id, self._protocol, self._init_result = session_id, protocol, result
        self.sessions_started += 1
        logger.info(
            "remote share %r: started upstream session %d", self.server, self.sessions_started
        )
        return result

    async def _end(self, session_id: str, bearer: str, protocol: Optional[str] = None) -> None:
        """DELETE *session_id* upstream so the server frees its slot; best effort."""
        if not session_id or self._client is None:
            return
        try:
            resp = await asyncio.wait_for(
                self._client.delete(
                    self.url,
                    headers=self._headers(bearer, session_id, protocol),
                    allow_redirects=False,
                ),
                _CLOSE_TIMEOUT_SECS,
            )
            resp.release()
        except Exception:  # noqa: BLE001 - the server ends an idle session itself
            pass

    async def initialize(self, params: Any) -> tuple[dict[str, Any], str]:
        """``(result, caller session id)`` for one caller's ``initialize``."""
        async with self._lock:
            result = self._init_result
            if result is None:
                self._init_params = dict(params) if isinstance(params, dict) else {}
                result = await self._start(self._init_params)
            return result, self._new_caller()

    async def _renew(self, stale: str) -> None:
        """Start a new upstream session in place of *stale*, once for concurrent callers.

        The stale handshake is withdrawn first: if the new one fails, the next caller's
        ``initialize`` starts afresh instead of being answered from a dead session.
        """
        async with self._lock:
            if self._session_id != stale or self._init_params is None:
                return
            logger.info(
                "remote share %r: the server forgot its session; starting a new one", self.server
            )
            self._session_id, self._init_result = "", None
            # A server request of the old session cannot be answered on the new one.
            for caller in self._callers.values():
                caller.asked.clear()
            await self._start(self._init_params)

    @property
    def session_id(self) -> str:
        return self._session_id

    def _live(self, bound: Optional[str]) -> str:
        """The session to send on now: the live one, which must be *bound* when given.

        A server may run without sessions (no ``Mcp-Session-Id`` on its ``initialize``
        answer): its session id is ``""``, and a finished handshake is still live."""
        if self._init_result is None:
            raise _Refused(404, {}, b'{"error":"session_not_found"}')
        if bound is not None and bound != self._session_id:
            raise _Refused(404, {}, b'{"error":"session_not_found"}')
        return self._session_id

    async def post(
        self, frame: dict[str, Any], *, session: Optional[str] = None
    ) -> tuple[Any, str]:
        """POST *frame* on the shared session: ``(open response, session it went on)``,
        the response released with :meth:`release`. A 401 mints once more and a 404 on
        the live session starts a new one, each resending once.

        *session* binds *frame* to the upstream session it belongs to (the answer to a
        server request, a cancellation): it is sent on that session only, and never
        resent on a new one, which never asked for it. The live session is read again
        after every wait, since another caller may have renewed it meanwhile."""
        session_id = self._live(session)
        bearer, token = await self._bearer()
        session_id = self._live(session if session is not None else session_id)
        try:
            return await self._send(frame, session_id, bearer), session_id
        except _Refused as exc:
            if exc.status == 401:
                bearer, _ = await self._bearer(refused=token)
                session_id = self._live(session if session is not None else session_id)
                return await self._send(frame, session_id, bearer), session_id
            if exc.status == 404 and session is None and session_id:
                await self._renew(session_id)
                bearer, _ = await self._bearer()
                session_id = self._live(None)
                return await self._send(frame, session_id, bearer), session_id
            raise

    def upstream_id(self, caller: _Caller, own_id: Any) -> str:
        upstream = f"kc-share-{next(self._ids)}"
        caller.inflight[upstream] = own_id
        return upstream

    async def close(self) -> None:
        """End the upstream session (best effort) and close every client."""
        try:
            access = getattr(self._token, "access_token", None)
            if self._client is not None and isinstance(access, str) and access:
                await self._end(self._session_id, access)
        finally:
            clients = [c for c in (self._client, *self._retired) if c is not None]
            self._client, self._session_id = None, ""
            self._retired.clear()
            for client in clients:
                await _close_client(client)


async def _messages(resp: Any) -> AsyncIterator[dict[str, Any]]:
    """Each JSON-RPC object of an answer: a JSON body, or each event of a stream."""
    from kiro_crew.mcp_gateway.resource_holder_http import _is_event_stream, _sse_messages

    if _is_event_stream(resp.headers):
        async for msg in _sse_messages(resp.content, limit=MAX_MESSAGE_BYTES):
            yield msg
        return
    body = await _read_all(resp.content, MAX_MESSAGE_BYTES)
    if body is None:
        return
    for msg in _objects(body):
        yield msg


async def _read_all(content: Any, limit: int, *, cut: bool = False) -> Optional[bytes]:
    """The whole body up to EOF (one ``read()`` returns only what has arrived so far);
    past *limit*, ``None``, or with *cut* its first *limit* bytes."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in content.iter_chunked(64 * 1024):
        size += len(chunk)
        chunks.append(chunk)
        if size > limit:
            return b"".join(chunks)[:limit] if cut else None
    return b"".join(chunks)


def _objects(data: bytes) -> list[dict[str, Any]]:
    """The JSON-RPC objects of one JSON body (the holder's event parser, on a whole body)."""
    from kiro_crew.mcp_gateway.resource_holder_http import _sse_event

    return _sse_event([data])


def _mapped_back(
    msg: dict[str, Any],
    caller: _Caller,
    progress: dict[str, Any],
    call: object,
    session: str,
) -> dict[str, Any]:
    """*msg* as the caller sees it: an answer under its own id, its own progress token.

    A server request is recorded as the caller's to answer, with its session and the
    *call* that carried it, whose end withdraws it."""
    if "method" not in msg and "id" in msg and msg["id"] in caller.inflight:
        msg = {**msg, "id": caller.inflight.pop(msg["id"])}
    elif "method" in msg and "id" in msg:
        key = _id_key(msg["id"])
        caller.asked[key] = (session, call)
        while len(caller.asked) > MAX_ASKED:
            caller.asked.popitem(last=False)
    elif msg.get("method") == "notifications/progress" and isinstance(msg.get("params"), dict):
        token = msg["params"].get("progressToken")
        if isinstance(token, str) and token in progress:
            msg = {**msg, "params": {**msg["params"], "progressToken": progress[token]}}
    return msg


def _rewritten(
    msg: dict[str, Any], share: SharedRemoteSession, caller: _Caller
) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(frame, progress)``: a caller request under a share-unique id and progress token."""
    frame = {**msg, "id": share.upstream_id(caller, msg["id"])}
    progress: dict[str, Any] = {}
    params = msg.get("params")
    if not isinstance(params, dict):
        return frame, progress
    meta = params.get("_meta")
    if isinstance(meta, dict) and "progressToken" in meta:
        token = f"{frame['id']}-progress"
        progress[token] = meta["progressToken"]
        frame["params"] = {**params, "_meta": {**meta, "progressToken": token}}
    return frame, progress


def _cancel_rewritten(msg: dict[str, Any], caller: _Caller) -> Optional[dict[str, Any]]:
    """A caller's ``notifications/cancelled`` for its own request, or ``None`` when that
    request is not in flight on the share (nothing to cancel)."""
    params = msg.get("params")
    if not isinstance(params, dict):
        return None
    own = params.get("requestId")
    for upstream, mine in caller.inflight.items():
        if mine == own and type(mine) is type(own):
            return {**msg, "params": {**params, "requestId": upstream}}
    return None


# -- registry ----------------------------------------------------------------


@dataclass
class _Share:
    session: SharedRemoteSession
    token_digest: bytes


#: Shares by id; one per (endpoint, sign-in) in this process.
_SHARES: dict[str, _Share] = {}
#: Share id and token by (endpoint, sign-in), so a shared launch snapshot stays stable.
_KEYS: dict[tuple[str, str], tuple[str, str]] = {}
#: Held while a share is looked up or made: projections run on several threads, and two
#: that missed the same key would each make a share, a session each against the cap.
_REGISTER_LOCK = threading.Lock()


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).digest()


def sign_in_for(url: str) -> str:
    """The edition sign-in that makes *url* shareable (``edition:<name>``), else ``""``."""
    from kiro_crew.mcp_gateway.remote_sign_in import provider_for
    from kiro_crew.mcp_gateway.resource_holder_http import EDITION_SIGN_IN_PREFIX

    try:
        provider = provider_for(url)
    except Exception:  # noqa: BLE001 - an unreadable provider shares nothing
        logger.info("remote share: sign-in lookup failed", exc_info=True)
        return ""
    return EDITION_SIGN_IN_PREFIX + provider.name if provider is not None else ""


def register(
    url: str,
    server: str,
    sign_in: str,
    *,
    tokens: Optional[TokenReader] = None,
    client: Optional[ClientFactory] = None,
) -> tuple[str, str]:
    """``(share id, token)`` for *url* under *sign_in*, creating its share once.

    *tokens* and *client* default to the production reader (the remote holder's
    :func:`provider_token_reader`) and an aiohttp session pinned to the vetted url.
    """
    from kiro_crew.mcp_gateway.remote_sign_in import url_key

    key = (url_key(url), sign_in)
    with _REGISTER_LOCK:
        held = _KEYS.get(key)
        if held is not None and held[0] in _SHARES:
            return held
        share_id, token = secrets.token_urlsafe(16), secrets.token_urlsafe(32)
        session = SharedRemoteSession(
            url,
            server,
            tokens or _production_tokens(url, sign_in),
            client or _client_factory(url),
        )
        _SHARES[share_id] = _Share(session, _digest(token))
        _KEYS[key] = (share_id, token)
        return share_id, token


def admit(share_id: str, token: str) -> Optional[SharedRemoteSession]:
    """The share *share_id* names when *token* is its own, else ``None``."""
    share = _SHARES.get(share_id)
    if share is None or not hmac.compare_digest(share.token_digest, _digest(token)):
        return None
    return share.session


async def close_all() -> None:
    """End every share's upstream session (the gateway's ``on_cleanup``), so the
    server frees each slot at once instead of counting it until it expires."""
    shares = list(_SHARES.values())
    _SHARES.clear()
    _KEYS.clear()
    for share in shares:
        try:
            await asyncio.wait_for(share.session.close(), _CLOSE_TIMEOUT_SECS)
        except Exception:  # noqa: BLE001 - the server ends an idle session itself
            pass


def _production_tokens(url: str, sign_in: str) -> TokenReader:
    from kiro_crew.mcp_gateway.resource_holder_http import ProviderTokenReader

    return ProviderTokenReader(url, sign_in=sign_in)


def _client_factory(url: str) -> ClientFactory:
    async def make() -> Any:
        import aiohttp

        from kiro_crew.mcp_gateway.resource_holder_http import vetted_connector

        connector = (await vetted_connector(url, limit=_CONNECTIONS))()
        return aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=None, sock_read=READ_TIMEOUT_SECS),
        )

    return make


# -- the route ---------------------------------------------------------------


def _refuse(status: int, error: str) -> Any:
    from aiohttp import web

    return web.json_response({"error": error}, status=status, headers={REFUSAL_HEADER: "1"})


def _relay_refusal(exc: _Refused) -> Any:
    from aiohttp import web

    return web.Response(status=exc.status, body=exc.body, headers=exc.headers)


def _error(own_id: Any, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": own_id,
        "error": {"code": _JSONRPC_SERVER_ERROR, "message": message},
    }


async def handle(request: Any) -> Any:
    """``POST|DELETE /api/remote-mcp-share``: one share bridge message on the shared session."""
    from kiro_crew import platform_compat
    from kiro_crew.dashboard.origin import request_is_unix_socket

    if request.get("internal_auth") is not True or not (
        request_is_unix_socket(request) or platform_compat.IS_WINDOWS
    ):
        return _refuse(403, "internal unix-socket caller required")
    if not await _peer_is_owner(request):
        return _refuse(403, "caller is not the gateway owner")
    share = admit(
        request.headers.get(SHARE_HEADER, ""), request.headers.get(SHARE_TOKEN_HEADER, "")
    )
    if share is None:
        return _refuse(403, "this share bridge is not registered")
    return await serve(share, request)


async def _peer_is_owner(request: Any) -> bool:
    """True when the caller runs as the gateway's own OS user, the one person it signs in as.

    One gateway is one person: the share's bearer is that person's, so a process of
    any other principal is refused, whatever secret or share token it presents. On
    POSIX the kernel's peer credentials on the Unix socket must positively match.
    Windows has no such socket: the loopback TCP peer's pid comes from the kernel's
    table for this exact connection, and its owner SID must be this user's, as for
    the Connection proxy. An unreadable peer is refused on both.
    """
    from kiro_crew import platform_compat
    from kiro_crew.mcp_gateway.socketsec import PeerCredResult, check_peer_is_self

    if not platform_compat.IS_WINDOWS:
        return check_peer_is_self(getattr(request, "transport", None)) is PeerCredResult.MATCH
    from kiro_crew.member_memory_auth import _request_peer_pid

    def same_user() -> bool:
        pid = _request_peer_pid(request)
        me = platform_compat.current_user_sid()
        return pid is not None and me is not None and platform_compat.process_owner_sid(pid) == me

    try:
        return await asyncio.to_thread(same_user)
    except Exception:  # noqa: BLE001 - an unreadable peer is refused
        return False


async def serve(share: SharedRemoteSession, request: Any) -> Any:
    """Answer one admitted caller message (:func:`handle` after admission)."""
    from aiohttp import web

    from kiro_crew.mcp_gateway.resource_holder_http import _is_event_stream, _sse_messages

    sid = request.headers.get(_SESSION_HEADER, "")
    if request.method == "DELETE":
        share.forget(sid)
        return web.Response(status=204)
    body = await _read_all(request.content, MAX_MESSAGE_BYTES)
    if body is None:
        return _refuse(413, "message too large")
    try:
        msg = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return _refuse(400, "not JSON")
    if not isinstance(msg, dict):
        return _refuse(400, "one JSON-RPC message per request")
    method = msg.get("method")
    if method == "initialize" and "id" in msg:
        try:
            result, sid = await share.initialize(msg.get("params"))
        except _Refused as exc:
            return _relay_refusal(exc)
        except Exception as exc:  # noqa: BLE001 - the server could not be reached
            return web.json_response(_error(msg["id"], _unreachable(exc)))
        return web.json_response(
            {"jsonrpc": "2.0", "id": msg["id"], "result": result},
            headers={_SESSION_HEADER: sid},
        )
    caller = share.caller(sid)
    if caller is None:
        return _refuse(404, "session_not_found")
    if method == "notifications/initialized":
        return web.Response(status=202)
    progress: dict[str, Any] = {}
    request_id = msg.get("id") if method is not None and "id" in msg else None
    #: The upstream session *frame* belongs to, when it must not move to a new one.
    bound: Optional[str] = None
    if method == "notifications/cancelled":
        frame = _cancel_rewritten(msg, caller)
        if frame is None:
            return web.Response(status=202)
        bound = share.session_id
    elif request_id is not None:
        frame, progress = _rewritten(msg, share, caller)
    elif method is None and "id" in msg:
        # The answer to a server request: only from the caller it was delivered to, once,
        # and only on the session that asked it.
        key = _id_key(msg["id"])
        if key not in caller.asked:
            return _refuse(403, "no request of this session has that id")
        bound = caller.asked.pop(key)[0]
        frame = msg
    else:
        frame = msg  # another notification
    try:
        resp, sent_on = await share.post(frame, session=bound)
    except _Refused as exc:
        _drop(caller, frame)
        return _relay_refusal(exc)
    except Exception as exc:  # noqa: BLE001 - the server could not be reached
        _drop(caller, frame)
        if request_id is None:
            return _refuse(502, _unreachable(exc))
        return web.json_response(_error(request_id, _unreachable(exc)))
    call = object()  # this call, for the server requests its answer carries
    try:
        if request_id is None or resp.status in (202, 204):
            return web.Response(status=resp.status)
        if not _is_event_stream(resp.headers):
            out = [
                _mapped_back(m, caller, progress, call, sent_on) async for m in _messages(resp)
            ]
            if not out:
                return web.json_response(_error(request_id, "its answer was not JSON"))
            return web.json_response(out[0] if len(out) == 1 else out)
        stream = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await stream.prepare(request)
        writing = asyncio.Lock()
        # A long tool may send only heartbeats upstream, which the parser consumes;
        # the runtime's bridge would then read nothing and time out. A comment line
        # downstream keeps its read alive while the call runs.
        beat = asyncio.ensure_future(_keep_alive(stream, writing))
        try:
            async for item in _sse_messages(resp.content, limit=MAX_MESSAGE_BYTES):
                mapped = _mapped_back(item, caller, progress, call, sent_on)
                line = json.dumps(mapped, separators=(",", ":")).encode("utf-8")
                async with writing:
                    await stream.write(b"event: message\ndata: " + line + b"\n\n")
        finally:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)
        await stream.write_eof()
        return stream
    finally:
        share.release(resp)
        _drop(caller, frame)
        # A server request can be answered only while its call is open.
        for key in [k for k, (_, by) in caller.asked.items() if by is call]:
            del caller.asked[key]


async def _close_client(client: Any) -> None:
    try:
        await client.close()
    except Exception:  # noqa: BLE001 - closing a client that failed to connect
        pass


async def _keep_alive(stream: Any, writing: asyncio.Lock) -> None:
    """Write an SSE comment to *stream* every :data:`KEEPALIVE_SECS` until cancelled."""
    while True:
        await asyncio.sleep(KEEPALIVE_SECS)
        async with writing:
            await stream.write(b": keepalive\n\n")


def _drop(caller: _Caller, frame: dict[str, Any]) -> None:
    if "method" in frame and "id" in frame:
        caller.inflight.pop(frame["id"], None)


def _unreachable(exc: BaseException) -> str:
    return f"could not be reached ({type(exc).__name__})"
