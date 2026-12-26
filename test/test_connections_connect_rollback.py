"""A sign-in declined at the provider leaves the card as it was before Connect.

Driven through the routes the page uses, on real files: the add, the mint, the two
polls. Only the engine is a stand-in, since every engine ends the same way, with a
mint row that says why.
"""

from __future__ import annotations

import asyncio

import pytest
from connections_card_helpers import (
    CardHome,
    add_and_connect,
    card_client,
    card_entry,
    card_home,
    connect,
    status_row,
)

from kiro_crew.connections import connect_rollback, crew_oauth, mint, status

_ = card_home

SLUG = "linear"
#: Every reason an engine gives a row when the provider said no.
REFUSALS = sorted(
    {"mint_sign_in_rejected"}
    | {f"crew_oauth_{code}" for code in crew_oauth.CALLBACK_ERROR_CODES.values()}
    | {f"crew_oauth_{crew_oauth.CALLBACK_REFUSED}"}
)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", REFUSALS)
async def test_a_declined_first_connect_leaves_the_card_as_before(card_home: CardHome, reason):
    client = await card_client()
    try:
        before = await status_row(client, SLUG)
        await add_and_connect(client, SLUG)
        assert card_home.servers() == {SLUG: card_entry(SLUG)}
        card_home.end(SLUG, "failed", reason)
        rebuilt = card_home.rebuilds

        polled = await (await client.get("/api/connections/mint", params={"slug": SLUG})).json()
        after = await status_row(client, SLUG)
    finally:
        await client.close()

    # The waiting page still learns why, once; the card itself is back to the start.
    assert (polled["state"], polled["reason"]) == ("failed", reason)
    assert after == before
    assert card_home.servers() == {}
    assert card_home.rebuilds == rebuilt + 1, "new chats must not load the removed server"
    assert ("connections_connect_undone", "ok") in card_home.operations()


@pytest.mark.asyncio
async def test_the_status_feed_alone_undoes_it_too(card_home: CardHome):
    # The page that started the sign-in may be closed by then.
    client = await card_client()
    try:
        before = await status_row(client, SLUG)
        await add_and_connect(client, SLUG)
        card_home.end(SLUG, "failed", "mint_sign_in_rejected")
        assert await status_row(client, SLUG) == before
    finally:
        await client.close()
    assert card_home.servers() == {}


@pytest.mark.asyncio
async def test_a_declined_reconnect_keeps_the_entry_that_was_there(card_home: CardHome):
    card_home.write({SLUG: card_entry(SLUG)})
    client = await card_client()
    try:
        await connect(client, SLUG)
        card_home.end(SLUG, "failed", "mint_sign_in_rejected")
        row = await status_row(client, SLUG)
    finally:
        await client.close()
    assert card_home.servers() == {SLUG: card_entry(SLUG)}
    assert row["mintFailure"] == "mint_sign_in_rejected"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("expired", ""),
        ("expired", "mint_process_gone"),
        ("failed", "mint_no_url"),
        ("failed", "crew_oauth_callback_port_busy"),
        ("waiting", ""),
    ],
)
async def test_any_other_end_keeps_the_entry(card_home: CardHome, state, reason):
    client = await card_client()
    try:
        await add_and_connect(client, SLUG)
        mint._mints[SLUG]["generation"] = 1 if state == "waiting" else None
        if state != "waiting":
            card_home.end(SLUG, state, reason)
        await connect_rollback.undo_refused_connects()
    finally:
        await client.close()
    assert card_home.servers() == {SLUG: card_entry(SLUG)}


@pytest.mark.asyncio
async def test_an_entry_the_user_changed_meanwhile_is_kept(card_home: CardHome):
    client = await card_client()
    try:
        await add_and_connect(client, SLUG)
        changed = {**card_entry(SLUG), "disabledTools": ["create_issue"]}
        card_home.write({SLUG: changed})
        card_home.end(SLUG, "failed", "mint_sign_in_rejected")
        row = await status_row(client, SLUG)
    finally:
        await client.close()
    assert card_home.servers() == {SLUG: changed}
    assert row["mintFailure"] == "mint_sign_in_rejected"


@pytest.mark.asyncio
@pytest.mark.parametrize("presence", [True, None])
async def test_an_entry_that_may_hold_a_sign_in_is_kept(card_home: CardHome, monkeypatch, presence):
    client = await card_client()
    try:
        await add_and_connect(client, SLUG)
        card_home.end(SLUG, "failed", "mint_sign_in_rejected")
        monkeypatch.setattr(status, "grant_presence_map", lambda _p: {SLUG: presence})
        await connect_rollback.undo_refused_connects()
    finally:
        await client.close()
    assert card_home.servers() == {SLUG: card_entry(SLUG)}


@pytest.mark.asyncio
async def test_a_second_connect_is_not_undone_by_the_first_ones_refusal(card_home: CardHome):
    # The refused row stays in the table until the new sign-in takes its place, and
    # the page polls the whole time.
    client = await card_client()
    try:
        await add_and_connect(client, SLUG)
        card_home.end(SLUG, "failed", "mint_sign_in_rejected")
        await status_row(client, SLUG)
        added = await client.post(
            "/api/mcp/custom", json={"servers": {SLUG: card_entry(SLUG)}, "enable": True}
        )
        assert added.status == 200
        connect_rollback.begin(SLUG)
        await status_row(client, SLUG)
        assert card_home.servers() == {SLUG: card_entry(SLUG)}

        await connect(client, SLUG)
        await status_row(client, SLUG)
        assert card_home.servers() == {SLUG: card_entry(SLUG)}

        card_home.end(SLUG, "failed", "mint_sign_in_rejected")
        assert "mintFailure" not in await status_row(client, SLUG)
    finally:
        await client.close()
    assert card_home.servers() == {}


@pytest.mark.asyncio
async def test_a_retry_after_a_timeout_that_is_then_declined_is_undone(card_home: CardHome):
    client = await card_client()
    try:
        await add_and_connect(client, SLUG)
        card_home.end(SLUG, "expired")
        await status_row(client, SLUG)
        await connect(client, SLUG)
        card_home.end(SLUG, "failed", "mint_sign_in_rejected")
        await status_row(client, SLUG)
    finally:
        await client.close()
    assert card_home.servers() == {}


@pytest.mark.asyncio
async def test_once_granted_a_later_refusal_keeps_the_entry(card_home: CardHome):
    client = await card_client()
    try:
        await add_and_connect(client, SLUG)
        card_home.end(SLUG, "granted")
        await status_row(client, SLUG)
        await connect(client, SLUG)
        card_home.end(SLUG, "failed", "mint_sign_in_rejected")
        await status_row(client, SLUG)
    finally:
        await client.close()
    assert card_home.servers() == {SLUG: card_entry(SLUG)}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "entry", "enable"),
    [
        (SLUG, {"url": "https://mcp.example.com/mcp"}, True),
        (SLUG, {**card_entry(SLUG), "headers": {"X-Team": "docs"}}, True),
        (SLUG, card_entry(SLUG), False),
        ("my-server", card_entry(SLUG), True),
    ],
    ids=["other url", "own header", "added off", "other name"],
)
async def test_only_what_a_card_writes_is_remembered(card_home: CardHome, name, entry, enable):
    client = await card_client()
    try:
        resp = await client.post(
            "/api/mcp/custom", json={"servers": {name: entry}, "enable": enable}
        )
        assert resp.status == 200, await resp.text()
    finally:
        await client.close()
    assert connect_rollback._added == {}


@pytest.mark.asyncio
async def test_a_server_added_long_before_the_sign_in_is_the_users_own(
    card_home: CardHome, monkeypatch
):
    connect_rollback.note_added({SLUG: card_entry(SLUG)})
    entry, noted = connect_rollback._added[SLUG]
    connect_rollback._added[SLUG] = (entry, noted - connect_rollback._ADDED_WINDOW_SECS - 1)
    connect_rollback.begin(SLUG)
    assert connect_rollback._created == {}


@pytest.mark.asyncio
async def test_a_failed_removal_is_reported_and_not_repeated(card_home: CardHome, monkeypatch):
    from kiro_crew.dashboard.handlers import mcp

    calls: list[str] = []

    def _refuse(name: str, **_k: object) -> None:
        calls.append(name)
        raise OSError("read-only file system")

    client = await card_client()
    try:
        await add_and_connect(client, SLUG)
        monkeypatch.setattr(mcp, "_purge_server_config", _refuse)
        card_home.end(SLUG, "failed", "mint_sign_in_rejected")
        first = await status_row(client, SLUG)
        await status_row(client, SLUG)
    finally:
        await client.close()
    assert calls == [SLUG]
    # The card keeps its reason, so it is not shown as never set up.
    assert first["mintFailure"] == "mint_sign_in_rejected"
    assert ("connections_connect_undone", "error") in card_home.operations()


@pytest.mark.asyncio
async def test_two_polls_at_once_undo_it_once(card_home: CardHome):
    client = await card_client()
    try:
        await add_and_connect(client, SLUG)
        card_home.end(SLUG, "failed", "mint_sign_in_rejected")
        await asyncio.gather(*(status_row(client, SLUG) for _n in range(4)))
    finally:
        await client.close()
    assert card_home.operations().count(("connections_connect_undone", "ok")) == 1


# ── Disconnect, from every state ──


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("failed", "mint_no_url"),
        ("failed", "mint_sign_in_rejected"),
        ("expired", ""),
        ("waiting", ""),
        (None, ""),
    ],
)
async def test_disconnect_works_from_every_state(card_home: CardHome, state, reason):
    card_home.write({SLUG: card_entry(SLUG)})
    client = await card_client()
    try:
        if state is not None:
            await connect(client, SLUG)
            card_home.end(SLUG, state, reason)
        resp = await client.post("/api/connections/disconnect", json={"slug": SLUG})
        body = await resp.json()
        row = await status_row(client, SLUG)
    finally:
        await client.close()
    assert resp.status == 200 and body["ok"] is True and body["entryRemoved"] is True
    assert body["grantSurviving"] == []
    assert card_home.servers() == {}
    assert (row["status"], row["reason"]) == ("not_connected", "no_grant")
    assert "mintFailure" not in row
