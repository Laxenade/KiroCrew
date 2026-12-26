"""An OAuth app Kiro Crew ships itself: a registry ``client_id`` + ``client_secret`` pair.

No entry ships one today, so every test here either gives a copied entry a made-up
pair or proves that the committed registry resolves exactly as it did before the
field existed.
"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from dashboard_owner_helpers import as_owner

from kiro_crew.connections import RegistryValidationError, get_all_registry_providers, get_provider
from kiro_crew.connections.oauth_clients import (
    CONFIG_CLIENTS_KEY,
    CONFIG_ROOT_KEY,
    apply_preregistered_oauth_client,
    client_id_env_name,
    client_secret_env_name,
    client_secret_name,
    oauth_client_view,
    resolve_oauth_client,
)
from kiro_crew.connections.registry import _load_registry, get_preregistered_providers

SHIPPED_ID = "shipped-test-client-id"
SHIPPED_SECRET = "shipped-test-client-secret"
ENV_ID = client_id_env_name("github")
ENV_SECRET = client_secret_env_name("github")
VAULT_NAME = client_secret_name("github")


class _Held:
    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value


class _Vault:
    def __init__(self, **entries: str) -> None:
        self.entries = entries

    def get(self, name: str):
        value = self.entries.get(name)
        return _Held(value) if value is not None else None


def _github(*, client_id: str | None = SHIPPED_ID, secret: str | None = SHIPPED_SECRET):
    item = deepcopy(get_provider("github"))
    assert item is not None
    if client_id is not None:
        item["client_id"] = client_id
    if secret is not None:
        item["client_secret"] = secret
    return item


def _config(client_id: str) -> dict:
    return {CONFIG_ROOT_KEY: {CONFIG_CLIENTS_KEY: {"github": {"client_id": client_id}}}}


def _resolve(provider, *, config=None, vault=None, environ=None):
    return resolve_oauth_client(
        provider, config=config or {}, vault=vault or _Vault(), environ=environ or {}
    )


# ── the committed registry ──


def test_no_committed_entry_ships_an_app():
    # An id or a secret here must be a real registered app, never a made-up value.
    for provider in get_all_registry_providers():
        assert "client_secret" not in provider, provider["slug"]
        assert "client_id" not in provider, provider["slug"]


@pytest.mark.parametrize("provider", get_preregistered_providers(), ids=lambda p: p["slug"])
def test_with_nothing_shipped_nothing_resolves_and_a_vault_secret_alone_is_not_enough(provider):
    slug = str(provider["slug"])
    vault = _Vault(**{client_secret_name(slug): "someones-secret"})
    assert _resolve(provider) is None
    assert _resolve(provider, vault=vault) is None
    view = oauth_client_view(provider, config={}, vault_names=frozenset(), environ={})
    assert view["configured"] is False
    assert view["client_id"] is None and view["client_id_source"] is None
    assert view["client_secret_set"] is False


# ── precedence: environment > the owner's own app > the shipped one ──


def test_the_shipped_pair_is_used_when_nothing_else_is_set():
    resolved = _resolve(_github())
    assert resolved is not None
    assert (resolved.client_id, resolved.client_id_source) == (SHIPPED_ID, "registry")
    assert (resolved.client_secret, resolved.client_secret_source) == (SHIPPED_SECRET, "registry")


def test_the_owners_saved_app_wins_over_the_shipped_one():
    resolved = _resolve(
        _github(), config=_config("own-id"), vault=_Vault(**{VAULT_NAME: "own-secret"})
    )
    assert resolved is not None
    assert (resolved.client_id, resolved.client_id_source) == ("own-id", "config")
    assert (resolved.client_secret, resolved.client_secret_source) == ("own-secret", "vault")


def test_the_environment_wins_over_both():
    resolved = _resolve(
        _github(),
        config=_config("own-id"),
        vault=_Vault(**{VAULT_NAME: "own-secret"}),
        environ={ENV_ID: "env-id", ENV_SECRET: "env-secret"},
    )
    assert resolved is not None
    assert (resolved.client_id, resolved.client_secret) == ("env-id", "env-secret")


@pytest.mark.parametrize(("config", "environ"), [(_config("own-id"), {}), ({}, {ENV_ID: "env-id"})])
def test_the_shipped_secret_never_goes_beside_another_apps_id(config, environ):
    # Another app's id with this secret is a pair no provider accepts; without a
    # secret of its own that app is simply not set up yet.
    assert _resolve(_github(), config=config, environ=environ) is None
    view = oauth_client_view(_github(), config=config, vault_names=frozenset(), environ=environ)
    assert view["configured"] is False and view["client_secret_set"] is False


def test_a_vault_secret_left_from_another_app_never_goes_beside_the_shipped_id():
    vault = _Vault(**{VAULT_NAME: "left-behind"})
    resolved = _resolve(_github(), vault=vault)
    assert resolved is not None and resolved.client_secret == SHIPPED_SECRET
    view = oauth_client_view(_github(), config={}, vault_names=frozenset({VAULT_NAME}), environ={})
    assert view["client_secret_source"] == "registry"


def test_a_shipped_id_without_a_secret_still_takes_the_vaults():
    # The behaviour before the secret field existed.
    resolved = _resolve(_github(secret=None), vault=_Vault(**{VAULT_NAME: "own-secret"}))
    assert resolved is not None
    assert (resolved.client_id_source, resolved.client_secret_source) == ("registry", "vault")


def test_the_view_names_the_registry_and_never_the_secret():
    view = oauth_client_view(_github(), config={}, vault_names=frozenset(), environ={})
    assert view["configured"] is True
    assert (view["client_id_source"], view["client_secret_source"]) == ("registry", "registry")
    assert SHIPPED_SECRET not in json.dumps(view)


def test_the_shipped_pair_reaches_the_entry_with_the_registered_callback():
    provider = _github()
    resolved = _resolve(provider)
    assert resolved is not None
    entry = apply_preregistered_oauth_client({"url": provider["mcp_url"]}, resolved)
    assert entry["oauth"]["clientId"] == SHIPPED_ID
    assert entry["oauth"]["clientSecret"] == SHIPPED_SECRET
    assert entry["oauth"]["redirectUri"] == "http://127.0.0.1:48101/callback"


# ── validation at load ──


def _load(tmp_path: Path, slug: str, **changes: object) -> dict:
    payload = get_all_registry_providers()
    target = next(p for p in payload if p["slug"] == slug)
    for key, value in changes.items():
        if value is None:
            target.pop(key, None)
        else:
            target[key] = value
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return next(dict(p) for p in _load_registry(path) if p["slug"] == slug)


def test_a_shipped_pair_loads(tmp_path):
    loaded = _load(tmp_path, "github", client_id=SHIPPED_ID, client_secret=SHIPPED_SECRET)
    assert (loaded["client_id"], loaded["client_secret"]) == (SHIPPED_ID, SHIPPED_SECRET)


@pytest.mark.parametrize("bad", ["", " ", "two words", "line\nbreak", "é", "x" * 513, 7, True])
def test_a_malformed_shipped_secret_is_refused_without_repeating_it(tmp_path, bad):
    with pytest.raises(RegistryValidationError, match="client_secret must be") as refused:
        _load(tmp_path, "github", client_id=SHIPPED_ID, client_secret=bad)
    if isinstance(bad, str) and len(bad.strip()) > 1:
        assert bad not in str(refused.value)


def test_a_shipped_secret_needs_its_own_id(tmp_path):
    with pytest.raises(RegistryValidationError, match="needs the client_id"):
        _load(tmp_path, "github", client_secret=SHIPPED_SECRET)


def test_a_shipped_secret_is_only_for_a_preregistered_app(tmp_path):
    with pytest.raises(RegistryValidationError, match="preregistered"):
        _load(tmp_path, "notion", client_id=SHIPPED_ID, client_secret=SHIPPED_SECRET)


def test_a_shipped_secret_needs_a_provider_that_checks_pkce(tmp_path):
    github = next(p for p in get_all_registry_providers() if p["slug"] == "github")
    without = {**github["l0_expectations"], "pkce": False}
    with pytest.raises(RegistryValidationError, match="PKCE") as refused:
        _load(
            tmp_path,
            "github",
            client_id=SHIPPED_ID,
            client_secret=SHIPPED_SECRET,
            l0_expectations=without,
        )
    assert SHIPPED_SECRET not in str(refused.value)


@pytest.mark.parametrize("bad", ["yes", 1, [], {}])
def test_access_token_supported_is_a_boolean(tmp_path, bad):
    with pytest.raises(RegistryValidationError, match="access_token_supported must be a boolean"):
        _load(tmp_path, "github", access_token_supported=bad)


# ── the route the page reads ──


@pytest.mark.asyncio
async def test_the_client_list_reports_the_shipped_app_as_ready(monkeypatch):
    from kiro_crew.connections import oauth_clients, registry
    from kiro_crew.dashboard.handlers import connections

    for name in (ENV_ID, ENV_SECRET):
        monkeypatch.delenv(name, raising=False)
    shipped = _github()
    for module in (registry, oauth_clients, connections):
        for name in ("get_preregistered_providers", "get_visible_providers"):
            if hasattr(module, name):
                monkeypatch.setattr(module, name, lambda: [shipped])
    app = web.Application()
    app.router.add_get("/c", connections.api_connections_oauth_clients)
    client = TestClient(TestServer(as_owner(app)))
    await client.start_server()
    try:
        resp = await client.get("/c")
        text = await resp.text()
    finally:
        await client.close()
    assert resp.status == 200 and SHIPPED_SECRET not in text
    [row] = json.loads(text)["clients"]
    assert row["slug"] == "github" and row["configured"] is True
    assert (row["client_id_source"], row["client_secret_source"]) == ("registry", "registry")
