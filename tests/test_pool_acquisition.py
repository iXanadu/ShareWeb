"""Regression coverage for pool contention on request paths."""

import asyncio
from unittest.mock import AsyncMock

import asyncpg
import pytest

from tests.test_artifacts import _post_hello


@pytest.fixture
def limit_pool_to_two(monkeypatch):
    create_pool = asyncpg.create_pool

    def create_small_pool(**kwargs):
        return create_pool(**(kwargs | {"min_size": 2, "max_size": 2}))

    monkeypatch.setattr(asyncpg, "create_pool", create_small_pool)


async def _create_link(client, *, password=False, ttl="14d"):
    response = await client.post(
        "/api/v1/artifacts/hello/links",
        json={"ttl": ttl, "password": password},
    )
    assert response.status_code == 201, response.text
    link = response.json()
    token = link["url"].rstrip("/").rsplit("/s/", 1)[-1]
    return f"/s/{token}/", link.get("password")


@pytest.mark.parametrize("password", [False, True], ids=["public-link", "password-link"])
async def test_parallel_share_requests(limit_pool_to_two, client, root_user, db_pool, password):
    assert db_pool.get_max_size() == 2
    _, expected = await _post_hello(client, root_user["headers"])
    client.cookies.set("share_s", root_user["session"])
    path, plaintext = await _create_link(client, password=password)
    client.cookies.clear()
    if password:
        unlock = await client.post(f"{path}unlock", data={"password": plaintext})
        assert unlock.status_code == 303, unlock.text

    responses = await asyncio.wait_for(
        asyncio.gather(*(client.get(f"{path}index.html") for _ in range(20))),
        timeout=3,
    )

    assert [response.status_code for response in responses] == [200] * 20
    assert all(response.content == expected for response in responses)


async def test_starved_pool_returns_503(limit_pool_to_two, client, root_user, db_pool):
    assert db_pool.get_max_size() == 2
    await _post_hello(client, root_user["headers"])
    client.cookies.set("share_s", root_user["session"])
    live, _ = await _create_link(client)
    expired, _ = await _create_link(client, ttl="-1m")
    locked, _ = await _create_link(client, password=True)
    client.cookies.clear()
    unknown = "/s/notarealtokenvaluezzzz/"
    owner_headers = {"Cookie": f"share_s={root_user['session']}"}
    async with db_pool.acquire(), db_pool.acquire():
        assert db_pool.get_idle_size() == 0
        async with asyncio.timeout(8):
            *artifacts, api, ready = await asyncio.gather(
                client.get(live),
                client.get(expired),
                client.get(locked),
                client.get(unknown),
                client.get(live, headers=owner_headers),
                client.get("/hello", headers=owner_headers),
                client.get("/unknown-artifact", headers=owner_headers),
                client.get("/internal/authorize", headers={"X-Original-URI": live}),
                client.get("/internal/authorize", headers={"X-Original-URI": unknown}),
                client.post(f"{locked}unlock", data={"password": "wrong"}),
                client.get("/api/v1/me", headers=root_user["headers"]),
                client.get("/internal/ready"),
            )

    assert {response.status_code for response in artifacts} == {503}
    assert {response.content for response in artifacts} == {artifacts[0].content}
    assert all(response.headers["cache-control"] == "no-store" for response in artifacts)
    assert api.status_code == 503
    assert api.headers["cache-control"] == "no-store"
    assert api.json()["error"]["code"] == "service_unavailable"
    assert ready.status_code == 503
    assert ready.headers["cache-control"] == "no-store"
    assert ready.json()["status"] == "degraded"
    assert "Timed out" in ready.json()["checks"]["postgres"]
    assert (await client.get(live)).status_code == 200


async def test_owner_lookup_timeout_is_not_swallowed(client, root_user, monkeypatch):
    from server import auth, db

    await _post_hello(client, root_user["headers"])
    client.cookies.set("share_s", root_user["session"])
    lookup = AsyncMock(side_effect=db.PoolAcquireTimeoutError)
    monkeypatch.setattr(auth, "_lookup_session", lookup)

    response = await client.get("/hello")

    lookup.assert_awaited_once_with(root_user["session"])
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"


async def test_inactive_share_links_return_the_same_404(client, root_user, db_pool):
    await _post_hello(client, root_user["headers"])
    client.cookies.set("share_s", root_user["session"])
    live, _ = await _create_link(client)
    expired, _ = await _create_link(client, ttl="-1m")
    client.cookies.clear()
    unknown = await client.get("/s/notarealtokenvaluezzzz/")
    assert unknown.status_code == 404
    assert (await client.get(live)).status_code == 200
    responses = [await client.get(expired)]

    for query in (
        "UPDATE artifact SET trashed_at = now() WHERE name = 'hello'",
        "UPDATE artifact SET trashed_at = NULL, deleted_at = now() WHERE name = 'hello'",
    ):
        async with db_pool.acquire() as conn:
            await conn.execute(query)
        responses.append(await client.get(live))
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE artifact SET deleted_at = NULL WHERE name = 'hello'")
        await conn.execute("UPDATE share_link SET revoked_at = now()")
    responses.append(await client.get(live))

    for response in responses:
        assert response.status_code == 404
        assert response.content == unknown.content
        assert response.headers["cache-control"] == unknown.headers["cache-control"]


async def test_password_gate_requires_a_live_session_for_the_same_link(client, root_user, db_pool):
    from server.services.sharing import cookie_name, parse_recipient_cookie

    await _post_hello(client, root_user["headers"])
    client.cookies.set("share_s", root_user["session"])
    first, plaintext = await _create_link(client, password=True)
    second, _ = await _create_link(client, password=True)
    client.cookies.clear()
    unlock = await client.post(f"{first}unlock", data={"password": plaintext})
    assert unlock.status_code == 303, unlock.text
    assert (await client.get(first)).status_code == 200

    cookie = client.cookies.get(cookie_name(first.split("/")[2]))
    other_cookie_name = cookie_name(second.split("/")[2])
    wrong_link = await client.get(second, headers={"Cookie": f"{other_cookie_name}={cookie}"})
    assert wrong_link.status_code == 401

    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE recipient_session SET revoked_at = now() WHERE id = $1",
            parse_recipient_cookie(cookie),
        )
    assert (await client.get(first)).status_code == 401
