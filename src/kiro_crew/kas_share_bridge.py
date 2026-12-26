"""The stdio MCP server KAS runs for a remote server the gateway shares across runtimes.

Started by :mod:`kiro_crew.kas_env_shim` from a launch snapshot that names a
``share``. It is :class:`kiro_crew.kas_http_bridge.Bridge` with one change: every
message goes to the gateway (``/api/remote-mcp-share``), which relays it over the one
upstream session it keeps for that server (:mod:`kiro_crew.mcp_gateway.remote_share`)
and adds the bearer there. This process holds no token.

The peer must be this user's recorded gateway before any byte is sent (the owner-only
dashboard Unix socket on POSIX, verified loopback TCP on Windows), as for a Crew-owned
Connection bridge (:mod:`kiro_crew.kas_connection_bridge`). Where the internal secret
cannot be read here (an enforced harness's credential mask hides it), the snapshot's
own url and ``headersHelper`` are used instead: the server is then reached directly,
with a session of this runtime's own, as before sharing existed.

One of these runs per engine process per server, so it imports only leaf modules.
"""

from __future__ import annotations

import http.client
import json
import sys
import urllib.error
from typing import Any, Callable, Optional

from kiro_crew.kas_http_bridge import Bridge, _moves_to_sse, _NoAnswer

SHARE_PATH = "/api/remote-mcp-share"
#: Same names as in ``mcp_gateway.remote_share``; spelled here so the bridge does
#: not import the gateway module.
SHARE_HEADER = "X-Crew-Share"
SHARE_TOKEN_HEADER = "X-Crew-Share-Token"
REFUSAL_HEADER = "X-Crew-Share-Refusal"


class _UseDirect(Exception):
    """The server refused ``initialize`` as a legacy ``sse`` server does."""


_GATEWAY_REFUSED = "was refused by Kiro Crew"


class ShareBridge(Bridge):
    """A :class:`Bridge` whose far end is the gateway's shared session.

    The share speaks Streamable HTTP only. When the server refuses ``initialize``
    the way a legacy ``sse`` server does (a 4xx :func:`_moves_to_sse` names, not the
    gateway's own refusal), this runtime goes to the server directly through
    *direct*, a bridge of its own that falls back to ``sse`` as before sharing.
    """

    #: Not over the share: :meth:`send` hands such a server to *direct* instead.
    falls_back_to_sse = False

    def __init__(
        self, *args: Any, direct: Optional[Callable[[], Bridge]] = None, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self._make_direct = direct
        self._direct: Optional[Bridge] = None

    def send(self, line: bytes) -> None:
        direct = self._direct
        if direct is None:
            try:
                super().send(line)
                return
            except _UseDirect:
                direct = self._direct = self._make_direct()  # type: ignore[misc]
        direct.send(line)

    def _post(self, body: bytes, *, retry_forgotten: bool) -> tuple[Any, str | None]:
        try:
            return super()._post(body, retry_forgotten=retry_forgotten)
        except _NoAnswer as exc:
            if (
                self._make_direct is not None
                and _moves_to_sse(exc.status or 0)
                and not exc.reason.startswith(_GATEWAY_REFUSED)
                and _is_initialize(body)
            ):
                raise _UseDirect() from None
            raise

    def close(self) -> None:
        direct = self._direct
        if direct is not None:
            if direct._sse is not None:
                direct._sse.drain()
            direct._stop_helpers()
            direct.close()
        super().close()

    def _http_error_reason(self, exc: urllib.error.HTTPError, sent: bytes | None = None) -> str:
        # Only an answer the gateway marked as its own is Kiro Crew's; any other
        # status is the remote server's, reported as the direct bridge reports it.
        if not (exc.headers and exc.headers.get(REFUSAL_HEADER)):
            return super()._http_error_reason(exc, sent)
        try:
            detail = json.loads(exc.read() or b"{}").get("error")
        except (ValueError, AttributeError, OSError, RecursionError, http.client.HTTPException):
            detail = None
        if isinstance(detail, str) and detail:
            return f"{_GATEWAY_REFUSED}: {detail[:200]}"
        return f"{_GATEWAY_REFUSED} (HTTP {exc.code})"


def _is_initialize(body: bytes) -> bool:
    try:
        msg = json.loads(body)
    except ValueError:
        return False
    return isinstance(msg, dict) and msg.get("method") == "initialize"


def build_bridge(doc: dict[str, Any], *, server: str, out: Any, err: Any) -> Bridge:
    """The bridge a verified ``share`` snapshot describes."""
    from kiro_crew.config.loader_locations import read_local_secret

    port = int(doc["port"])
    helper = doc.get("headers_helper")

    def direct() -> Bridge:
        """The server reached directly with this runtime's own session, as before sharing."""
        return Bridge(
            str(doc["url"]),
            {},
            server=server,
            out=out,
            err=err,
            headers_helper=list(helper) if isinstance(helper, list) else None,
        )

    secret = read_local_secret(port)
    if not secret:
        return direct()
    from kiro_crew.kas_connection_bridge import _GatewayOpener

    headers = {
        "X-Internal-Secret": secret,
        SHARE_HEADER: str(doc["share"]),
        SHARE_TOKEN_HEADER: str(doc["share_token"]),
    }
    return ShareBridge(
        f"http://127.0.0.1:{port}{SHARE_PATH}",
        headers,
        server=server,
        out=out,
        err=err,
        opener=_GatewayOpener(port),  # type: ignore[arg-type]
        direct=direct,
    )


def run_share_bridge(doc: dict[str, Any], *, server: str) -> int:
    """Serve the engine on this process's stdio; the exit status."""
    bridge = build_bridge(doc, server=server, out=sys.stdout.buffer, err=sys.stderr)
    return bridge.serve(sys.stdin.buffer)
