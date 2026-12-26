"""Where the MCP page looks for servers: the built-in registries and a person's own.

A SOURCE is one catalog of servers. Three are built in (the official MCP registry,
GitHub's, and Docker's catalog); the edition can bring more; and the owner can add any
registry that serves the v0.1 registry API. This module owns the list and its state:

* ``mcp-sources.json`` in the data home holds each added source (id, name, address,
  whether it needs a key) and which sources are switched off. It never holds a key.
* A source's key is in the gateway's MCP sign-in vault, the store an MCP client secret
  uses (:mod:`kiro_crew.mcp_client_secret_store`). It is filed under the source id AND
  the address's scheme, host and port, so an edited file cannot send a key to another
  host. No function here returns a key except :func:`read_key`, for the request itself.

Whether the composed platform admits a source (``admits_registry``) is asked where the
registry is built and where the list is shown (``dashboard.handlers``), not here.

Everything that touches the file or the vault blocks: call it off the event loop.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from kiro_crew.atomic_write import atomic_write
from kiro_crew.bounded_read import bounded_read
from kiro_crew.config.paths import data_home
from kiro_crew.mcp_providers.base import McpProvider
from kiro_crew.mcp_providers.custom import CustomRegistryProvider, SourceRefusal
from kiro_crew.mcp_providers.docker_catalog import DockerCatalogProvider
from kiro_crew.mcp_providers.official import GitHubRegistryProvider, OfficialRegistryProvider

logger = logging.getLogger(__name__)

STORE_FILENAME = "mcp-sources.json"
_STORE_MAX_BYTES = 256 * 1024
_CUSTOM_PREFIX = "custom-"
_KEY_PREFIX = "crew.mcp.source-key."
MAX_SOURCES = 50
MAX_NAME_CHARS = 60
MAX_URL_CHARS = 2000
MAX_KEY_CHARS = 4096

#: The sources every build has, in the order they are listed and searched.
BUILTIN_SOURCES: tuple[Callable[[], McpProvider], ...] = (
    OfficialRegistryProvider,
    GitHubRegistryProvider,
    DockerCatalogProvider,
)

# One writer at a time. Every caller is a dashboard route in the gateway process.
_WRITE_LOCK = threading.Lock()


class SourcesUnreadable(Exception):
    """``mcp-sources.json`` exists but cannot be read, so nothing may be written over it."""


@dataclass(frozen=True)
class CustomSource:
    """One registry a person added."""

    id: str
    name: str
    url: str
    key_required: bool = False


@dataclass(frozen=True)
class SourceState:
    """What ``mcp-sources.json`` holds."""

    custom: tuple[CustomSource, ...] = ()
    off: frozenset[str] = frozenset()

    def find(self, source_id: str) -> CustomSource | None:
        return next((s for s in self.custom if s.id == source_id), None)


def _path() -> Path:
    return data_home() / STORE_FILENAME


def _source_of(row: Any) -> CustomSource | None:
    """One saved row as a source, or ``None`` for a row this module did not write."""
    if not isinstance(row, dict):
        return None
    ident, name, url = row.get("id"), row.get("name"), row.get("url")
    if not (isinstance(ident, str) and isinstance(name, str) and isinstance(url, str)):
        return None
    if not ident.startswith(_CUSTOM_PREFIX) or not ident[len(_CUSTOM_PREFIX) :].isalnum():
        return None
    try:
        return CustomSource(ident, clean_name(name), clean_url(url), row.get("keyRequired") is True)
    except SourceRefusal:
        return None


def _read() -> SourceState:
    """The saved state. Raises :class:`SourcesUnreadable`; a missing file is the empty state."""
    try:
        with _path().open("rb") as fh:
            raw = bounded_read(fh, _STORE_MAX_BYTES + 1)
    except FileNotFoundError:
        return SourceState()
    except OSError as exc:
        raise SourcesUnreadable(type(exc).__name__) from exc
    try:
        doc = json.loads(raw.decode("utf-8")) if len(raw) <= _STORE_MAX_BYTES else None
    except (ValueError, RecursionError):
        doc = None
    if not isinstance(doc, dict):
        raise SourcesUnreadable("not a JSON object")
    rows, off = doc.get("sources"), doc.get("off")
    found = [_source_of(row) for row in rows] if isinstance(rows, list) else []
    custom = {s.id: s for s in found if s is not None}
    return SourceState(
        tuple(custom.values()),
        frozenset(i for i in off if isinstance(i, str)) if isinstance(off, list) else frozenset(),
    )


def load() -> SourceState:
    """The saved state, or the empty one with a warning when the file cannot be read."""
    try:
        return _read()
    except SourcesUnreadable as exc:
        logger.warning("%s is not readable (%s); using the built-in sources", STORE_FILENAME, exc)
        return SourceState()


def _write(state: SourceState) -> None:
    doc = {
        "version": 1,
        "off": sorted(state.off),
        "sources": [
            {"id": s.id, "name": s.name, "url": s.url, "keyRequired": s.key_required}
            for s in state.custom
        ],
    }
    atomic_write(_path(), json.dumps(doc, indent=2, ensure_ascii=False) + "\n", mode=0o600)


def _change(edit: Callable[[SourceState], SourceState]) -> SourceState:
    """Read, *edit*, write, as one step. Raises :class:`SourcesUnreadable` or ``OSError``."""
    with _WRITE_LOCK:
        state = edit(_read())
        _write(state)
    return state


def clean_name(name: str) -> str:
    """*name* on one line, cut to :data:`MAX_NAME_CHARS`."""
    return " ".join("".join(c if c.isprintable() else " " for c in name).split())[:MAX_NAME_CHARS]


def clean_url(url: str) -> str:
    """The registry's base address from what a person pasted.

    ``registry.example.com``, a trailing slash, and the API path a guide shows
    (``…/v0.1/servers``) all name the same registry. Raises :class:`SourceRefusal`.
    """
    text = url.strip()
    if text and "://" not in text:
        text = f"https://{text}"
    bad = SourceRefusal("invalid_url", "This is not a valid web address.")
    if not text or len(text) > MAX_URL_CHARS or any(c.isspace() for c in text):
        raise bad
    try:
        parts = urllib.parse.urlsplit(text)
        host, port = (parts.hostname or "").rstrip("."), parts.port
    except ValueError:
        raise bad from None
    if parts.scheme.lower() not in ("http", "https") or not host:
        raise bad
    if parts.username or parts.password:
        raise SourceRefusal("invalid_url", "Put the key in its own field, not in the address.")
    if parts.query or parts.fragment:
        raise SourceRefusal("invalid_url", "Enter the address without the part after ? or #.")
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and (parts.scheme.lower(), port) not in (("http", 80), ("https", 443)):
        netloc = f"{netloc}:{port}"
    path = parts.path.rstrip("/")
    for tail in ("/servers", "/v0.1"):
        path = path.removesuffix(tail).rstrip("/")
    return f"{parts.scheme.lower()}://{netloc}{path}"


def _origin(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _key_name(source: CustomSource) -> str:
    digest = hashlib.sha256(f"{source.id}\0{_origin(source.url)}".encode()).hexdigest()
    return _KEY_PREFIX + digest


def _vault() -> Any:
    """The MCP sign-in vault, refused while one of its directories is a link."""
    from kiro_crew import mcp_client_secret_store

    mcp_client_secret_store._refuse_linked(None)
    return mcp_client_secret_store._vault(None)


def read_key(source: CustomSource) -> str:
    """The key saved for *source*, or ``""``. Raises ``OSError`` or ``ValueError``."""
    found = _vault().get(_key_name(source))
    return found.reveal() if found is not None else ""


def saved_key_names() -> frozenset[str]:
    """The vault names of every saved source key, read without decrypting one."""
    try:
        return frozenset(n for n in _vault().list_names() if n.startswith(_KEY_PREFIX))
    except (OSError, ValueError) as exc:
        # nosemgrep: python.lang.security.audit.logging.logger-credential-leak.python-logger-credential-disclosure - logs the error class only, never a key
        logger.warning("MCP source keys could not be listed (%s)", type(exc).__name__)
        return frozenset()


def has_key(source: CustomSource, names: frozenset[str]) -> bool:
    """Whether *names* (:func:`saved_key_names`) hold a key for *source*."""
    return _key_name(source) in names


def _forget_key(source: CustomSource) -> None:
    _vault().delete_sync(_key_name(source))


def new_source(name: str, url: str, *, key_required: bool) -> CustomSource:
    """A source with a fresh id. *url* comes from :func:`clean_url`."""
    ident = _CUSTOM_PREFIX + secrets.token_hex(4)
    return CustomSource(ident, name or _origin(url).split("://", 1)[1], url, key_required)


def _gone() -> SourceRefusal:
    return SourceRefusal("not_found", "This source is not in the list any more.")


def add(source: CustomSource, key: str) -> None:
    """Save *source* and its *key*. The key first, so a listed source has it.

    Raises :class:`SourceRefusal` (``duplicate``) for an address or name in the list.
    """

    def _append(state: SourceState) -> SourceState:
        refuse_duplicate(state, source)
        if len(state.custom) >= MAX_SOURCES:
            raise SourceRefusal("too_many", f"There are {MAX_SOURCES} sources already.")
        if key:
            _vault().set_sync(_key_name(source), key)
        return replace(state, custom=(*state.custom, source))

    _change(_append)


def update(source: CustomSource, *, key: str | None) -> None:
    """Replace the saved source of this id. *key* ``None`` keeps the saved one.

    A key belongs to its host: an address on another host starts without one.
    """

    def _replace(state: SourceState) -> SourceState:
        old = state.find(source.id)
        if old is None:
            raise _gone()
        refuse_duplicate(state, source)
        if key:
            _vault().set_sync(_key_name(source), key)
        if _key_name(old) != _key_name(source) or key == "":
            _forget_key(old)
        return replace(
            state, custom=tuple(source if s.id == source.id else s for s in state.custom)
        )

    _change(_replace)


def remove(source_id: str) -> None:
    """Remove an added source and its key."""

    def _drop(state: SourceState) -> SourceState:
        old = state.find(source_id)
        if old is None:
            raise _gone()
        _forget_key(old)
        return SourceState(
            tuple(s for s in state.custom if s.id != source_id), state.off - {source_id}
        )

    _change(_drop)


def set_enabled(source_id: str, enabled: bool) -> None:
    """Switch the source on or off. The caller checks that it is one."""
    _change(
        lambda state: replace(
            state, off=state.off - {source_id} if enabled else state.off | {source_id}
        )
    )


def refuse_duplicate(state: SourceState, source: CustomSource) -> None:
    """Raise :class:`SourceRefusal` when another source has *source*'s address or name."""
    others = [(p.display_name, getattr(p, "api_base", "")) for p in builtin_providers()]
    others += [(s.name, s.url) for s in state.custom if s.id != source.id]
    for name, url in others:
        if url == source.url:
            raise SourceRefusal("duplicate", f"This source is already in the list as {name}.")
        if name.casefold() == source.name.casefold():
            raise SourceRefusal("duplicate", f"Another source is already named {name}.")


def builtin_providers() -> list[McpProvider]:
    """A provider for each built-in source, switched off or not."""
    return [make() for make in BUILTIN_SOURCES]


def custom_provider(source: CustomSource) -> CustomRegistryProvider:
    """The provider that reads *source*."""
    return CustomRegistryProvider(source.id, source.name, source.url, lambda: read_key(source))
