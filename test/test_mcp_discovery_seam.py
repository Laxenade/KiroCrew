"""The ``mcp_discovery`` seam: MCP catalogs the edition contributes.

The twin of ``test_skill_discovery_seam.py`` for ``McpDiscoveryProvider.mcp_providers()``,
read by ``handlers/mcp_discover.edition_providers``: the public default contributes
nothing; a contributed provider is searched after the built-in and added sources, asked
``admits_registry`` like every source, listed and switchable in ``/api/mcp/sources``, and
never replaces another source; and a raising adapter costs no built-in source.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from kiro_crew import mcp_store_sources as store
from kiro_crew.config.loader import KiroCrewConfig
from kiro_crew.dashboard.handlers import mcp_discover, mcp_sources
from kiro_crew.platform import context as ctx_mod
from kiro_crew.platform.bootstrap import build_default_context
from kiro_crew.platform.defaults import DefaultMcpDiscoveryProvider

_BUILTIN = ["official", "github", "docker"]
_BASE = "https://catalog.example.test"


class _Fake:
    """Minimal structural match for the ``McpProvider`` protocol."""

    display_name = "Edition Fake"

    def __init__(self, name: Any = "edition-fake", api_base: str = _BASE) -> None:
        self.name = name
        self.api_base = api_base

    async def search(self, query: str, *, limit: int = 20) -> list:
        return []

    async def fetch_detail(self, server_id: str) -> None:
        return None

    def is_available(self) -> bool:
        return True


class _Raising(_Fake):
    """A provider whose name cannot be read."""

    def __init__(self) -> None:
        self.api_base = _BASE

    @property
    def name(self) -> str:  # type: ignore[override]
        raise RuntimeError("boom")


class _Source:
    def __init__(self, *providers: Any) -> None:
        self._providers = providers

    def mcp_providers(self) -> list:
        return list(self._providers)


class _Boom:
    def mcp_providers(self) -> list:
        raise RuntimeError("adapter exploded")


class _AllowOnly:
    def __init__(self, allowed: str) -> None:
        self.allowed = allowed
        self.seen: list[tuple[str, str, str]] = []

    def admits_registry(self, kind: str, name: str, api_base: str) -> bool:
        self.seen.append((kind, name, api_base))
        return api_base.startswith(self.allowed)

    def admits_cloud_deployment(self, target: str) -> bool:
        return True


@pytest.fixture(autouse=True)
def _fresh(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("KIROCREW_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.setattr(mcp_sources, "_checks", {})
    mcp_discover.reset_registry()
    yield
    mcp_discover.reset_registry()


def _names(monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> list[str]:
    """The sources registered under a composition, without the package manager's slot."""
    base = build_default_context(KiroCrewConfig())
    monkeypatch.setattr(ctx_mod, "current_context", lambda: dataclasses.replace(base, **overrides))
    return [n for n in mcp_discover._build_registry().provider_names if n != "capability"]


def test_the_public_default_contributes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    assert DefaultMcpDiscoveryProvider().mcp_providers() == []
    assert _names(monkeypatch) == _BUILTIN


def test_a_contributed_provider_comes_last_and_keeps_its_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    added = store.new_source("Team", "https://team.example.com", key_required=False)
    store.add(added, "")
    policy = _AllowOnly("https://")
    names = _names(monkeypatch, mcp_discovery=_Source(_Fake()), external_access=policy)
    assert names == [*_BUILTIN, added.id, "edition-fake"]
    assert ("mcp", "edition-fake", _BASE) in policy.seen


def test_an_allowlist_can_leave_only_the_edition_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    policy = _AllowOnly(_BASE)
    assert _names(monkeypatch, mcp_discovery=_Source(_Fake()), external_access=policy) == [
        "edition-fake"
    ]


def test_a_provider_without_an_address_is_judged_on_an_empty_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy = _AllowOnly("https://")
    bare = _Fake("edition-bare")
    del bare.api_base
    assert _names(monkeypatch, mcp_discovery=_Source(bare), external_access=policy) == _BUILTIN
    assert ("mcp", "edition-bare", "") in policy.seen


@pytest.mark.parametrize(
    "bad",
    [
        *(_Fake("official"), _Fake("capability"), _Fake("custom-1a2b")),
        *(_Fake("../x"), _Fake("a/b"), _Fake(""), _Raising(), object()),
    ],
    ids=["builtin", "manager", "custom", "path", "slash", "empty", "raising", "shapeless"],
)
def test_a_bad_provider_is_skipped_and_costs_no_other(
    monkeypatch: pytest.MonkeyPatch, bad: Any
) -> None:
    names = _names(monkeypatch, mcp_discovery=_Source(bad, _Fake()))
    assert names == [*_BUILTIN, "edition-fake"]


def test_a_raising_adapter_leaves_the_built_in_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _names(monkeypatch, mcp_discovery=_Boom()) == _BUILTIN


@pytest.mark.asyncio
async def test_it_is_listed_as_the_editions_and_can_be_switched_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(store, "BUILTIN_SOURCES", ())
    assert _names(monkeypatch, mcp_discovery=_Source(_Fake())) == ["edition-fake"]
    row = next(r for r in await mcp_sources._rows() if r["id"] == "edition-fake")
    assert (row["kind"], row["url"], row["status"]) == ("edition", _BASE, "ok")
    assert (row["editable"], row["removable"]) == (False, False)
    store.set_enabled("edition-fake", False)
    assert _names(monkeypatch, mcp_discovery=_Source(_Fake())) == []
