"""Which MCP servers governance lets a person add, install and run (``mcp_servers``).

The ``mcp`` scope judges a tool call by the server's name, which the person who adds
the server chooses. This module asks the ``mcp_servers`` scope about what the server
is instead (``platform.mcp_identity``: its address, its package or
its command), at every point where one is added or started:

* add, update and install refuse with 403 (:func:`policy_refusal_response`);
* a session start leaves a refused server out: the default agent's spec carries it
  switched off (``agent_materialization.mcp_sources``), and every path that reads the
  shared switches (``mcp_cleanup.mcp_scope_muted_aliases``) or builds a session array
  (``acp.session_mcp``) drops it;
* a probe does not start it;
* a tool call is refused at the PreToolUse gate (:func:`tool_call_refusal`), which
  covers a policy or an entry that changed after the session started.

Kiro Crew's own servers and those of an installed app are never refused here: the
first are the host's own processes and ``apps`` and ``app_versions`` answer for the
second. A policy that does not name the scope changes nothing, in every edition.

Reads files (the profile store, an entry's program on the search path), so an async
caller runs it off the event loop.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import shlex
import shutil
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from kiro_crew.platform.mcp_identity import COMMAND_PREFIX, mcp_server_identity

if TYPE_CHECKING:
    from aiohttp import web

    from kiro_crew.mcp_discovery_server_info import McpServerInfo
    from kiro_crew.platform.governance_parts.archetypes import Decision

logger = logging.getLogger(__name__)

MCP_SERVERS_SCOPE = "mcp_servers"

#: The wire code of a refused add, update or install.
BLOCKED_BY_POLICY = "blocked_by_policy"


def server_item(entry: Mapping[str, Any]) -> str:
    """The governed item for *entry*, with a bare program name found on the search path.

    A rebuilt agent spec holds the full path of a program a person named bare, so both
    spellings are judged as the full path.
    """
    command = entry.get("command")
    if isinstance(command, str) and command.strip() and not {"/", "\\"} & set(command):
        if mcp_server_identity(entry).startswith(COMMAND_PREFIX):
            from kiro_crew.env import mcp_search_path

            env = entry.get("env")
            declared = env.get("PATH") if isinstance(env, Mapping) else None
            path = mcp_search_path(declared if isinstance(declared, str) else "")
            found = shutil.which(command.strip(), path=path)
            if found:
                entry = {**entry, "command": found}
    return mcp_server_identity(entry)


def shown_item(item: str) -> str:
    """*item* as a person or a log may read it: no arguments and no address path.

    Both can hold a key (``--api-key …``, a per-user address).
    """
    if item.startswith(COMMAND_PREFIX):
        words = shlex.split(item[len(COMMAND_PREFIX) :])
        return COMMAND_PREFIX + (words[0] if words else "")
    scheme, sep, rest = item.partition("://")
    if sep:
        return f"{scheme}://{rest.split('/', 1)[0]}"
    return item if not item.startswith("url:") else "its address"


def _reason(item: str, decision: object) -> str:
    who = (
        "The active security profile"
        if getattr(decision, "layer", "") == "profile"
        else "Your organization's policy"
    )
    return f"{who} does not allow this MCP server ({shown_item(item)})."


def _named_by_policy_or_profile() -> bool:
    """Whether anything on this host constrains the scope; the common answer is no.

    A profile store another thread is still loading counts as naming nothing: read as a
    denial it would switch every server off for one start on a host that never named
    the scope. The tool call asks again.
    """
    from kiro_crew.platform import governance_profiles
    from kiro_crew.platform.context import current_context
    from kiro_crew.platform.governance import _ruleset_has_an_opinion, policy_level_control

    ceiling = getattr(current_context(), "governance", None)
    if _ruleset_has_an_opinion(policy_level_control(ceiling, MCP_SERVERS_SCOPE)):
        return True
    return (
        governance_profiles._store().resolved()
        and governance_profiles.any_configured_profile_constrains(MCP_SERVERS_SCOPE)
    )


def _exempt_names(servers: Mapping[str, Any]) -> frozenset[str]:
    """The names in *servers* that are Kiro Crew's own or an installed app's."""
    from kiro_crew.agent import _app_owned_mcp_server_apps, crew_owned_mcp_servers

    return frozenset((*crew_owned_mcp_servers(), *_app_owned_mcp_server_apps(servers)))


def refusals(
    servers: Mapping[str, Any], *, audit_as: str = "", new: bool = False
) -> dict[str, str]:
    """``{name: reason}`` for each server of *servers* that governance refuses.

    With *audit_as* every refusal is written to the SEL under that action. *new* is an
    entry a person is writing now: its name is theirs to choose, so no name exempts it. An
    evaluation error refuses nothing, logged and audited as ``governance_degraded``:
    the scope is open unless a policy names it. ``PlatformCompositionError`` propagates.
    """
    from kiro_crew.extension_governance import _audit_degraded
    from kiro_crew.platform.context import PlatformCompositionError

    try:
        if not _named_by_policy_or_profile():
            return {}
        from kiro_crew.platform.governance_profiles import (
            HOST_SESSION_KEY,
            governance_permits_each,
        )

        items = {n: server_item(e) for n, e in servers.items() if isinstance(e, Mapping)}
        items = {n: item for n, item in items.items() if item}
        decisions = governance_permits_each(
            MCP_SERVERS_SCOPE, items.values(), session_key=HOST_SESSION_KEY, log_warning=False
        )
        refused = {
            n: decisions[item]
            for n, item in items.items()
            if not getattr(decisions[item], "permitted", True)
        }
        if refused and not new:
            exempt = _exempt_names(servers)
            refused = {n: d for n, d in refused.items() if n not in exempt}
    except PlatformCompositionError:
        raise
    except Exception:  # noqa: BLE001 - an open scope that cannot be read narrows nothing
        _audit_degraded(audit_as or "mcp_server", MCP_SERVERS_SCOPE)
        return {}
    out = {n: _reason(items[n], d) for n, d in refused.items()}
    if audit_as:
        for name, decision in refused.items():
            _audit(audit_as, shown_item(items[name]), out[name], decision)
    return out


def refusal(name: str, entry: Mapping[str, Any], *, audit_as: str = "") -> str:
    """Why governance refuses the server *entry* named *name*, or ``""``."""
    return refusals({name: entry}, audit_as=audit_as).get(name, "")


def info_refusals(servers: "Sequence[McpServerInfo]") -> dict[str, str]:
    """:func:`refusals` for the rows of the MCP Servers list.

    A row carries no owner, so the default agent's spec answers which are an app's.
    """
    refused = refusals(
        {
            s.name: {"url": s.url, "command": s.command, "args": s.args, "env": s.env}
            for s in servers
        }
    )
    if not refused:
        return {}
    from kiro_crew.mcp_discovery_config import _load_agent_config

    config = _load_agent_config()
    spec = config.get("mcpServers") if isinstance(config, Mapping) else None
    exempt = _exempt_names(spec if isinstance(spec, Mapping) else {})
    return {name: reason for name, reason in refused.items() if name not in exempt}


def policy_refuses(server: "McpServerInfo") -> bool:
    """Whether governance refuses the one *server*, so a probe must not start it."""
    return bool(info_refusals([server]))


def annotate_rows(rows: list[dict[str, Any]], servers: "Sequence[McpServerInfo]") -> None:
    """Stamp ``policyBlocked`` (the reason) on the row of each refused server.

    Decided on every read, so a policy change shows without a probe. An allowed row has
    no such key.
    """
    refused = info_refusals(servers) if rows else {}
    for row in rows:
        row.pop("policyBlocked", None)
        reason = refused.get(str(row.get("name") or ""))
        if reason:
            row["policyBlocked"] = reason


def refused_aliases(by_source: Mapping[str, Any]) -> frozenset[str]:
    """The aliases of every refused server in the MCP config scopes *by_source*."""
    from kiro_crew.mcp_utils import mcp_server_alias

    return frozenset(
        mcp_server_alias(name)
        for servers in by_source.values()
        if isinstance(servers, Mapping)
        for name in refusals({n: e for n, e in servers.items() if isinstance(n, str)})
    )


def _audit(action: str, item: str, reason: str, decision: object) -> None:
    try:
        from kiro_crew.platform.governance_profiles import HOST_SESSION_KEY
        from kiro_crew.sel import sel

        sel().log_governance_decision(
            session_key=HOST_SESSION_KEY,
            tool_name=action,
            scope=MCP_SERVERS_SCOPE,
            item=item,
            outcome="denied",
            rule=getattr(decision, "rule", ""),
            layer=getattr(decision, "layer", ""),
            reason=reason,
        )
    except Exception:  # noqa: BLE001 - the refusal stands without its record
        logger.debug("%s governance audit failed", action, exc_info=True)


def _entry_behind(server: str, agent: str) -> tuple[str, Mapping[str, Any]] | None:
    """The entry the session's *server* was started from: the agent's own, else a scope's."""
    from kiro_crew.agent import AGENT_FILENAME, kiro_agents_dir_path
    from kiro_crew.mcp_discovery_config import _load_mcp_json_by_source
    from kiro_crew.mcp_utils import mcp_server_alias

    def _in(servers: object) -> tuple[str, Mapping[str, Any]] | None:
        for name, entry in servers.items() if isinstance(servers, Mapping) else ():
            if isinstance(entry, Mapping) and mcp_server_alias(str(name)) == alias:
                return str(name), entry
        return None

    alias = mcp_server_alias(server)
    stem = agent if agent and not {"/", "\\"} & set(agent) else AGENT_FILENAME[: -len(".json")]
    try:
        spec = json.loads((kiro_agents_dir_path() / f"{stem}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        spec = None
    found = _in(spec.get("mcpServers") if isinstance(spec, Mapping) else None)
    if found is not None:
        return found
    for servers in _load_mcp_json_by_source().values():
        found = _in(servers)
        if found is not None:
            return found
    return None


def tool_call_refusal(ceiling: Any, profile: Any, mcp_ref: str, agent: str) -> "Decision | None":
    """The refusal of a call to the server *mcp_ref* names, or ``None``.

    Asked by the PreToolUse gate on the ceiling and profile it already resolved, and
    reads nothing unless one of them names the scope. A server no config file holds (one
    a harness or a project file supplies itself) has no entry to judge and is left to
    the ``mcp`` scope.
    """
    from kiro_crew.platform.governance import (
        _ruleset_has_an_opinion,
        policy_level_control,
        resolve,
    )

    named = (
        policy_level_control(ceiling, MCP_SERVERS_SCOPE),
        profile.get(MCP_SERVERS_SCOPE) if profile is not None else None,
    )
    if not mcp_ref or not any(_ruleset_has_an_opinion(control) for control in named):
        return None
    found = _entry_behind(mcp_ref.lstrip("@").split("/", 1)[0], agent)
    if found is None:
        return None
    name, entry = found
    item = server_item(entry)
    if not item:
        return None
    decision = resolve(ceiling, profile, MCP_SERVERS_SCOPE, item)
    if decision.permitted or name in _exempt_names({name: entry}):
        return None
    return dataclasses.replace(decision, reason=_reason(item, decision), item=shown_item(item))


def policy_refusal_response(servers: Mapping[str, Any], *, action: str) -> "web.Response | None":
    """The 403 for an add, update or install of a refused server, or ``None``. Blocking."""
    from aiohttp import web

    refused = refusals(servers, audit_as=action, new=True)
    if not refused:
        return None
    name, reason = next(iter(refused.items()))
    text = reason if len(servers) == 1 else f"server '{name}': {reason}"
    return web.json_response({"error": text, "code": BLOCKED_BY_POLICY}, status=403)
