"""The ``mcp_servers`` scope at every point where an MCP server is added or started.

A policy names servers by what they are (an address, a package, a command); the match
itself is ``test_mcp_identity.py``. Here: a policy that does not name the scope changes
nothing, a refusal reaches each start path, and it lifts when the policy does.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from dashboard_owner_helpers import owner_claims
from governance_chokepoints_helpers import _install, _isolate  # noqa: F401
from kas_agents_helpers import _spec

from kiro_crew import mcp_discovery_probe, mcp_provenance, mcp_server_policy
from kiro_crew.acp import kas_agents, session_mcp
from kiro_crew.acp.kas_agents_mcp_servers import spec_withheld_codes
from kiro_crew.agent_materialization import mcp_sources
from kiro_crew.hook_runtime.governance_gate import _governance_denial
from kiro_crew.mcp_cleanup import mcp_server_muted_in_any_store
from kiro_crew.mcp_discovery import McpServerInfo
from kiro_crew.mcp_gateway import rewriter
from kiro_crew.platform import context as ctx_mod
from kiro_crew.platform import governance_profiles as gp

GOOD: dict[str, Any] = {"command": "npx", "args": ["-y", "@acme/files@1.0.0"]}
BAD: dict[str, Any] = {"url": "https://bad.example.com/mcp"}
ALLOW = {"mode": "allow", "allow": ["npm:@acme/*"]}
DENY = {"mode": "deny", "deny": ["https://bad.example.com/*"]}


@pytest.fixture(autouse=True)
def audit(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    fake = MagicMock()
    monkeypatch.setattr("kiro_crew.sel.sel", lambda: fake)
    return fake


def _policy(rule: dict | None) -> None:
    _install({"version": 1, "boot": {}, **({"mcp_servers": rule} if rule else {})})


def _profile(tmp_path: Path, rule: dict) -> None:
    (tmp_path / "profiles" / "host.json").write_text(
        json.dumps(
            {
                "name": "host",
                "version": 1,
                "bind": {"type": "surface", "id": "host"},
                "mcp_servers": rule,
            }
        ),
        encoding="utf-8",
    )
    gp.reset_store()
    assert gp._store().resolved()


# ── the answer ──


@pytest.mark.parametrize("ceiling", ["none", "empty"])
def test_nothing_changes_while_no_policy_names_the_scope(
    ceiling: str, audit: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(None) if ceiling == "none" else _policy(None)
    asked = MagicMock(side_effect=AssertionError("no server is read for an unnamed scope"))
    monkeypatch.setattr(mcp_server_policy, "server_item", asked)
    assert mcp_server_policy.refusals({"a": GOOD, "b": BAD}, audit_as="x", new=True) == {}
    assert audit.mock_calls == []


@pytest.mark.parametrize("rule", [ALLOW, DENY])
def test_the_server_is_judged_by_what_it_is_not_by_its_name(rule: dict) -> None:
    _policy(rule)
    # Each name says the opposite of what the entry is.
    refused = mcp_server_policy.refusals({"bad": GOOD, "@acme/files": BAD}, new=True)
    assert refused == {
        "@acme/files": "Your organization's policy does not allow this MCP server "
        "(https://bad.example.com)."
    }


def test_a_refusal_is_audited_without_what_an_argument_or_a_path_may_hold(
    audit: MagicMock,
) -> None:
    _policy(ALLOW)
    launch = {"command": "/opt/tool", "args": ["--api-key", "not-for-the-log"]}
    remote = {"url": "https://mcp.example.com/u/not-for-the-log/mcp"}
    refused = mcp_server_policy.refusals({"a": launch, "b": remote}, audit_as="mcp_custom_add")
    rows = [c.kwargs for c in audit.log_governance_decision.call_args_list]
    assert [(r["scope"], r["tool_name"], r["outcome"]) for r in rows] == [
        ("mcp_servers", "mcp_custom_add", "denied")
    ] * 2
    assert [r["item"] for r in rows] == ["command:/opt/tool", "https://mcp.example.com"]
    assert "not-for-the-log" not in repr((refused, rows))


def test_a_profile_narrows_it_too(tmp_path: Path) -> None:
    _policy(None)
    _profile(tmp_path, DENY)
    assert mcp_server_policy.refusals({"a": GOOD, "b": BAD}) == {
        "b": "The active security profile does not allow this MCP server "
        "(https://bad.example.com)."
    }


def test_a_profile_store_still_loading_refuses_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    # Read as "named", one start would switch every server off on a host with no rule.
    _policy(None)
    monkeypatch.setattr(gp, "_store", lambda: SimpleNamespace(resolved=lambda: False))
    assert mcp_server_policy.refusals({"b": BAD}) == {}


def test_an_evaluation_error_refuses_nothing_and_is_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _policy(DENY)
    degraded = MagicMock()
    monkeypatch.setattr("kiro_crew.extension_governance._audit_degraded", degraded)
    monkeypatch.setattr(mcp_server_policy, "server_item", MagicMock(side_effect=OSError("disk")))
    assert mcp_server_policy.refusals({"b": BAD}, audit_as="mcp_custom_add") == {}
    degraded.assert_called_once_with("mcp_custom_add", "mcp_servers")


def test_crew_and_app_servers_are_not_judged_but_their_names_cannot_be_borrowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _policy(ALLOW)
    app = {**BAD, mcp_provenance.SOURCE_KEY: "notes:sync"}
    monkeypatch.setattr(mcp_sources, "_collect_app_mcp_servers", lambda audit: {"notes:sync": {}})
    servers = {"kirocrew-core": {"command": "/opt/kirocrew"}, "sync": app, "mine": BAD}
    assert set(mcp_server_policy.refusals(servers)) == {"mine"}
    # A person adding one picks its name, and may write the stamp by hand.
    assert set(mcp_server_policy.refusals(servers, new=True)) == set(servers)


# ── add, update, project file ──


def _request(body: dict, **match: str) -> Any:
    from aiohttp import web

    req = MagicMock(spec=web.Request)
    req.json = AsyncMock(return_value=body)
    req.match_info = match
    req.app = {"state": MagicMock(owner_id="")}
    return owner_claims(req)


@pytest.fixture
def crew_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from kiro_crew.dashboard.handlers import mcp as mcp_mod

    path = tmp_path / "crew.mcp.json"
    monkeypatch.setattr(mcp_mod, "_KIROCREW_MCP_JSON", path)
    monkeypatch.setattr(mcp_mod, "_GLOBAL_MCP_JSON", tmp_path / "kiro.mcp.json")
    monkeypatch.setattr(mcp_mod, "_MCP_LOCK_PATH", tmp_path / "mcp.lock")
    monkeypatch.setattr("kiro_crew.agent.rebuild_agent_config", lambda **_k: Path(os.devnull))
    return path


@pytest.mark.asyncio
async def test_add_and_update_answer_403_and_write_nothing(crew_store: Path) -> None:
    from kiro_crew.dashboard.handlers import mcp_custom

    _policy(DENY)
    # One refused server refuses the whole batch, and the text says which it is.
    resp = await mcp_custom.api_mcp_custom_add(_request({"servers": {"ok": GOOD, "docs": BAD}}))
    out = json.loads(resp.text)
    assert (resp.status, out["code"]) == (403, "blocked_by_policy")
    assert out["error"].startswith("server 'docs': Your organization's policy")
    assert not crew_store.exists()

    text = json.dumps({"mcpServers": {"docs": GOOD}})
    crew_store.write_text(text, encoding="utf-8")
    resp = await mcp_custom.api_mcp_custom_update(_request({"spec": BAD}, name="docs"))
    assert (resp.status, json.loads(resp.text)["code"]) == (403, "blocked_by_policy")
    assert crew_store.read_text(encoding="utf-8") == text


@pytest.mark.asyncio
async def test_registering_one_over_the_api_answers_403(
    crew_store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kiro_crew.dashboard.handlers import mcp as mcp_mod

    _policy({"mode": "deny", "deny": ["command:/opt/bad/*"]})
    body = {"command": "/opt/bad/server"}
    monkeypatch.setattr(mcp_mod, "read_bounded_json", AsyncMock(return_value=(body, None)))
    req = _request(body, name="docs")
    req.method = "PUT"
    resp = await mcp_mod.api_mcp_server_detail(req)
    assert (resp.status, json.loads(resp.text)["code"]) == (403, "blocked_by_policy")
    assert not (tmp_path / "kiro.mcp.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["gateway", "registry"])
async def test_an_agent_that_asks_for_one_is_told_before_a_card_shows_it(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    from kiro_crew.dashboard.handlers import mcp, mcp_discover, member_capability_catalog
    from kiro_crew.mate_capability_catalog import AdditionError

    found = {"gateway": BAD, "registry": None}[source]
    monkeypatch.setattr(mcp, "_find_server_spec_anywhere", lambda _name: found)
    monkeypatch.setattr(member_capability_catalog, "_switched_on", lambda _name: True)
    plan = AsyncMock(return_value=("docs", BAD, "url", []))
    monkeypatch.setattr(mcp_discover, "registry_install_plan", plan)

    async def _ask() -> tuple:
        return await member_capability_catalog.resolve_server(
            "docs", source, "com.example/docs", settings_hint=""
        )

    _policy(None)
    assert (await _ask())[0] == "docs"
    _policy(DENY)
    with pytest.raises(AdditionError) as refused:
        await _ask()
    assert refused.value.code == "blocked_by_policy"


@pytest.mark.asyncio
async def test_a_project_file_add_answers_403(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kiro_crew.dashboard.handlers import mcp_project_file

    _policy(DENY)
    monkeypatch.setattr(
        "kiro_crew.dashboard.handlers.change_cards.is_admitted_card_step", lambda _r: True
    )
    body = {"folder": str(tmp_path), "file": ".mcp.json", "name": "docs", "spec": BAD}
    monkeypatch.setattr(
        "kiro_crew.dashboard.handlers._shared.read_bounded_json",
        AsyncMock(return_value=(body, None)),
    )
    resp = await mcp_project_file.api_mcp_project_file(_request(body))
    assert (resp.status, json.loads(resp.text)["code"]) == (403, "blocked_by_policy")
    assert not (tmp_path / ".mcp.json").exists()


# ── the default agent's spec ──


def _rebuild(config: dict) -> dict:
    sources = mcp_sources.McpSources(
        kirocrew={}, kiro_global={}, provider_global={}, managed_names=set()
    )
    mcp_sources.resolve_mcp_servers(config, sources, lambda cmd, _env: (f"/opt/bin/{cmd}", ""))
    return config["mcpServers"]


def test_a_rebuild_switches_a_refused_server_off_and_on_again(
    monkeypatch: pytest.MonkeyPatch, audit: MagicMock
) -> None:
    monkeypatch.setattr(mcp_sources, "_app_owned_mcp_keys", dict)
    monkeypatch.setattr(mcp_sources, "_gateway_routed_names", frozenset)
    config = {
        "mcpServers": {"docs": {**BAD, "disabledTools": ["x"]}, "off": {**BAD, "disabled": True}}
    }
    _policy(DENY)
    entry = _rebuild(config)["docs"]
    # Kept, so what only this file holds is not lost.
    assert entry["disabledTools"] == ["x"] and entry["disabled"] is True
    assert entry[mcp_provenance.WITHHELD_KEY] == mcp_provenance.WITHHELD_BY_POLICY
    # The secret-reference mute is lifted by routing; this one must not be.
    assert mcp_provenance.is_rebuild_mute(entry) and not mcp_provenance.is_withheld_mute(entry)
    assert audit.log_governance_decision.called

    _policy(None)
    servers = _rebuild(config)
    assert "disabled" not in servers["docs"]
    assert mcp_provenance.WITHHELD_KEY not in servers["docs"]
    # What the person switched off stays off.
    assert servers["off"]["disabled"] is True


def test_switching_a_refused_server_on_writes_it_off() -> None:
    _policy(DENY)
    live = mcp_sources.entry_as_enabled("docs", {**BAD, "disabled": True})
    assert live["disabled"] is True
    assert live[mcp_provenance.WITHHELD_KEY] == mcp_provenance.WITHHELD_BY_POLICY
    assert mcp_sources.entry_as_enabled("files", {**GOOD, "disabled": True}) == GOOD


# ── the other starts ──


def test_a_session_array_leaves_it_out_and_says_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kiro_crew import agent as agent_mod

    agents = tmp_path / "agents"
    agents.mkdir()
    monkeypatch.setattr(agent_mod, "KIRO_AGENTS_DIR", agents)
    monkeypatch.setattr(agent_mod, "_KIRO_MCP_JSON", tmp_path / "settings-mcp.json")
    monkeypatch.setattr(session_mcp, "ensure_agent_materialized", lambda _a: True)
    monkeypatch.setattr(session_mcp, "managed_mcp_spec_entry", lambda _n: None)
    monkeypatch.setattr(session_mcp, "_mcp_registry_mode", lambda: False)
    spec = {"name": "w", "mcpServers": {"docs": BAD, "files": GOOD}, "tools": ["@docs", "@files"]}
    (agents / "w.json").write_text(json.dumps(spec), encoding="utf-8")
    _policy(DENY)
    held: dict[str, str] = {}
    names = [e["name"] for e in session_mcp.session_mcp_servers("w", withheld_out=held)]
    assert names == ["files"] and held == {"docs": "policy"}


def test_a_kas_agent_does_not_declare_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kas_agents, "_registry_governed", lambda: False)
    spec = _spec(
        tools=["@docs", "@files"], mcpServers={"docs": BAD, "files": {"command": "files-mcp"}}
    )
    _policy(DENY)
    assert spec_withheld_codes(spec, frozenset())["docs"] == "policy"
    assert set(kas_agents.to_client_custom_agent("w", spec, "p")["mcpServers"]) == {"files"}


def test_the_gateway_neither_wraps_nor_shares_it(tmp_path: Path) -> None:
    server = {"command": "/opt/bad/server", "args": []}
    _policy({"mode": "deny", "deny": ["command:/opt/bad/server"]})
    spec, wrapped = rewriter._rewrite_single_spec(
        {"name": "w", "mcpServers": {"docs": server}, "tools": ["*"]},
        stubs_dir=tmp_path / "stubs",
        socket_path=tmp_path / "gw.sock",
        work_dir=tmp_path / "wd",
        sandbox_mode="auto",
        approval_mode="interactive",
        stub_servers=frozenset({"docs"}),
    )
    assert wrapped == 0 and spec["mcpServers"]["docs"]["command"] == "/opt/bad/server"
    assert mcp_server_muted_in_any_store("docs", server, scope_muted=frozenset())


@pytest.mark.asyncio
async def test_a_probe_does_not_contact_it(monkeypatch: pytest.MonkeyPatch) -> None:
    contacted = AsyncMock(side_effect=lambda server: server)
    monkeypatch.setattr("kiro_crew.mcp_discovery._probe_remote", contacted)
    monkeypatch.setattr("kiro_crew.mcp_discovery._load_agent_config", dict)
    _policy(DENY)
    row = McpServerInfo(name="docs", url=BAD["url"])
    await mcp_discovery_probe.probe_server(row)
    assert row.status == "outdated" and not contacted.called
    _policy(None)
    await mcp_discovery_probe.probe_server(row)
    assert contacted.called


def test_the_row_carries_the_reason_only_while_it_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("kiro_crew.mcp_discovery._load_agent_config", dict)
    servers = [McpServerInfo(name="docs", url=BAD["url"]), McpServerInfo(name="f", **GOOD)]
    rows: list[dict] = [{"name": "docs"}, {"name": "f"}]
    _policy(DENY)
    mcp_server_policy.annotate_rows(rows, servers)
    assert rows[0]["policyBlocked"].startswith("Your organization's policy does not allow")
    assert rows[1] == {"name": "f"}
    _policy(None)
    mcp_server_policy.annotate_rows(rows, servers)
    assert rows == [{"name": "docs"}, {"name": "f"}]


# ── the tool call ──


@pytest.fixture
def running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An agent ``w`` whose session already runs ``docs``."""
    agents = tmp_path / "agents"
    agents.mkdir()
    monkeypatch.setattr("kiro_crew.agent.KIRO_AGENTS_DIR", agents)
    monkeypatch.setattr("kiro_crew.mcp_discovery._load_mcp_json_by_source", dict)
    spec = {"name": "w", "mcpServers": {"docs": BAD, "files": GOOD}}
    (agents / "w.json").write_text(json.dumps(spec), encoding="utf-8")
    return agents


def _call(server: str) -> str | None:
    return _governance_denial(
        ctx_mod.current_context(),
        f"@{server}/read",
        "dashboard:s",
        "w",
        "",
        mcp_ref=f"@{server}/read",
        mcp_identity_trusted=True,
    )


def test_a_call_to_a_server_refused_after_it_started_is_denied(running: Path) -> None:
    _policy(DENY)
    denied = _call("docs")
    assert denied and "does not allow this MCP server (https://bad.example.com)" in denied
    assert _call("files") is None
    # No file holds an entry to judge, so the ``mcp`` scope alone answers.
    assert _call("unknown") is None


def test_an_unnamed_scope_reads_no_entry_for_a_call(
    running: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _policy(None)
    read = MagicMock(side_effect=AssertionError("read an entry"))
    monkeypatch.setattr(mcp_server_policy, "_entry_behind", read)
    assert _call("docs") is None
