"""A sign-in the vendor refused on the KAS engine ends with the reason, not as a timeout.

The harness is ``test_connections_mint_kas``'s; this adds the engine's own account of a
failed server, which its session report carries beside the server's state.
"""

from __future__ import annotations

from typing import Any

import pytest
from test_connections_mint_kas import _kas_chats  # noqa: F401 -- autouse
from test_connections_mint_kas import (
    _SERVER,
    _Engine,
    _Handle,
    _saved_tokens,
    _sign_in,
    _until_state,
)


def _engine_says(monkeypatch: pytest.MonkeyPatch, failures: Any) -> None:
    buckets = _Handle.payload

    def _payload(self: _Handle) -> dict[str, Any]:
        return {**buckets(self), "failures": failures}

    monkeypatch.setattr(_Handle, "payload", _payload)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "OAuth authorization failed: access_denied - The user denied",
        "OAuth authorization failed: invalid_scope",
    ],
)
async def test_a_declined_sign_in_ends_refused(monkeypatch, caplog, text):
    _engine_says(monkeypatch, {_SERVER: text})
    with caplog.at_level("INFO"):
        await _sign_in()
        await _until_state("waiting")
        _Engine.instances[0].give_up()
        row = await _until_state("failed", "expired", "granted")

    # The reason a kiro-cli sign-in gives for the same end, and none of the vendor's text.
    assert row == {"state": "failed", "reason": "mint_sign_in_rejected", "token": row["token"]}
    assert text not in caplog.text
    assert _saved_tokens() is None
    assert _Engine.instances[0].kills == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failures",
    [
        {_SERVER: "OAuth callback timed out"},
        {_SERVER: "OAuth callback missing authorization code or state"},
        {_SERVER: None},
        {"another": "OAuth authorization failed: access_denied"},
        None,
    ],
)
async def test_any_other_failure_still_reads_as_the_window_running_out(monkeypatch, failures):
    _engine_says(monkeypatch, failures)
    await _sign_in()
    await _until_state("waiting")
    _Engine.instances[0].give_up()
    row = await _until_state("expired", "failed", "granted")
    assert row == {"state": "expired", "token": row["token"]}
