"""A sign-in the provider refused leaves no new connection behind.

A Connect on a card that was never set up is two requests: the page adds the
provider's MCP entry, then starts the sign-in for it. The entry has to come first,
because the sign-in runs on it. When the provider refuses the sign-in (the user
pressed Deny on its consent page), an entry left in place would be a server in every
new chat that cannot work, on a card with no way out.

So this module remembers which entry a Connect wrote
(:func:`note_added`, then :func:`begin`), and when that sign-in ends refused it takes
the entry out again (:func:`undo_refused_connects`), before the refusal is reported.
The card then reads as it did before Connect; only the mint row the waiting page
polls still says why.

What it never removes:

* an entry that was there before the Connect: a refused Reconnect keeps it;
* an entry that differs from what the Connect wrote, since the user changed it;
* an entry whose provider may hold a sign-in, or where that could not be read;
* anything after a sign-in that expired or failed for another reason, which says
  nothing about the user's choice. Disconnect removes those.

The memory is this process's own. After a restart nothing is known to be new, so
nothing is removed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from typing import Any

from kiro_crew.connections.registry import Provider, get_provider, is_visible

logger = logging.getLogger(__name__)

#: How long after its add an entry still counts as the coming Connect's own. The page
#: sends the two requests back to back; an entry older than this was added by hand.
_ADDED_WINDOW_SECS = 60.0
#: What Connect writes. An entry with anything else in it was written by a person.
_CONNECT_KEYS = frozenset({"url", "scopes"})
#: The mint row states no sign-in is running in.
_ENDED_STATES = frozenset({"granted", "failed", "expired"})

#: slug -> (entry, monotonic time) of an add no sign-in has followed yet.
_added: dict[str, tuple[dict[str, Any], float]] = {}
#: slug -> (entry its Connect wrote, token of the mint row that had ended before the
#: sign-in started), until the provider grants a sign-in. The token keeps an earlier
#: refusal, still in the table while the new sign-in starts, from being read as this one's.
_created: dict[str, tuple[dict[str, Any], str]] = {}
#: slug -> token of the mint row whose connection was taken out.
_undone: dict[str, str] = {}


def note_added(entries: Mapping[str, Mapping[str, Any]]) -> None:
    """Remember the entries just added to ``mcp.json`` that a card's Connect would write."""
    for name, entry in entries.items():
        provider = get_provider(name)
        if (
            provider is not None
            and is_visible(provider)
            and entry.get("url") == provider["mcp_url"]
            and _CONNECT_KEYS.issuperset(entry)
        ):
            _added[name] = (dict(entry), time.monotonic())


def begin(slug: str) -> None:
    """A sign-in for *slug* starts: an entry added just before it is that Connect's own."""
    from kiro_crew.connections.mint import _mints

    noted = _added.pop(slug, None)
    entry = _created[slug][0] if slug in _created else None
    if noted is not None and time.monotonic() - noted[1] <= _ADDED_WINDOW_SECS:
        entry = noted[0]
    if entry is None:
        return
    row = _mints.get(slug, {})
    ended = row.get("state") in _ENDED_STATES
    _created[slug] = (entry, str(row.get("token") or "") if ended else "")


def undone(slug: str, token: str) -> bool:
    """Whether the attempt *token* names was refused and its connection taken out again."""
    return bool(token) and _undone.get(slug) == token


def _refused_by_provider(row: Mapping[str, Any]) -> bool:
    """Whether this mint row ended because the provider said no."""
    from kiro_crew.connections.crew_oauth import CALLBACK_ERROR_CODES, CALLBACK_REFUSED

    if row.get("state") != "failed":
        return False
    codes = {*CALLBACK_ERROR_CODES.values(), CALLBACK_REFUSED}
    reason = str(row.get("reason") or "")
    return reason == "mint_sign_in_rejected" or reason in {f"crew_oauth_{c}" for c in codes}


def _confirmed_unsigned(provider: Provider) -> bool:
    """Whether every place a sign-in is kept was read and holds none. Blocking."""
    from kiro_crew.connections import crew_oauth
    from kiro_crew.connections.status import grant_presence_map

    slug = str(provider["slug"])
    return (
        grant_presence_map([provider]).get(slug) is False
        and crew_oauth.holds_grant(slug) is not True
    )


async def undo_refused_connects() -> None:
    """Take out each entry whose first sign-in the provider refused.

    Called before the mint row or the status feed is served, so neither reports a
    refusal while the entry is still there. Costs nothing when no Connect is open.
    """
    from kiro_crew.connections.mint import _mints

    for slug in list(_created):
        row = _mints.get(slug)
        if row is None or str(row.get("token") or "") == _created[slug][1]:
            continue
        if row.get("state") == "granted":
            _created.pop(slug, None)
        elif _refused_by_provider(row):
            # Shielded: a poll the browser drops must not stop between the config
            # write and the rebuild that follows it.
            await asyncio.shield(_undo(slug, str(row.get("token") or "")))


async def _undo(slug: str, token: str) -> None:
    from kiro_crew.connections.mint import _mints
    from kiro_crew.dashboard.handlers import mcp
    from kiro_crew.dashboard.handlers._shared import rebuild_agent_spec
    from kiro_crew.mcp_discovery import SCOPE_KIROCREW
    from kiro_crew.sel import sel

    provider = get_provider(slug)
    outcome = "ok"
    async with mcp._get_mcp_lock():
        # Read again under the lock: a second poll may have done this already, and a
        # newer Connect owns the row and the entry from here on.
        noted = _created.get(slug)
        if noted is None or provider is None or token == noted[1]:
            return
        if _mints.get(slug, {}).get("token") != token:
            return
        entry = _created.pop(slug)[0]

        def _entry_is_unchanged() -> bool:
            servers = mcp._load_json_or_empty(mcp._kirocrew_mcp_json()).get("mcpServers", {})
            return mcp._config_entry_for(servers, slug) == entry

        if not await asyncio.to_thread(_entry_is_unchanged):
            return
        if not await asyncio.to_thread(_confirmed_unsigned, provider):
            return
        try:
            await mcp._offload_config_write(
                mcp._purge_server_config, slug, scopes=(SCOPE_KIROCREW,)
            )
            _undone[slug] = token
        except Exception as exc:  # noqa: BLE001 -- the card keeps its entry and its Disconnect
            logger.warning("could not take out the refused %s entry (%s)", slug, type(exc).__name__)
            outcome = "error"
        else:
            await asyncio.to_thread(rebuild_agent_spec, "a refused sign-in")
    if outcome == "ok":
        await mcp._forget_owner_servers([slug])
        logger.info("%s refused the sign-in; the connection it was for is removed", slug)
    sel().log_api_access(
        caller="dashboard",
        operation="connections_connect_undone",
        outcome=outcome,
        source="dashboard",
        resources=f"provider:{slug} reason=sign_in_refused",
    )
