"""The internal file authorization endpoint conceals inaccessible artifacts."""

from unittest.mock import AsyncMock, Mock

import pytest
from httpx import ASGITransport, AsyncClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from server import auth
from server.main import app
from server.services import authorize, sharing
from tests.test_artifacts import _post_hello

AUTHORIZE = "/internal/authorize"
UNKNOWN = "/s/notarealtokenvaluezzzz/"


def assert_same_404(response, unknown):
    assert response.status_code == unknown.status_code == 404
    assert response.content == unknown.content
    assert sorted(
        (name, value)
        for name, value in response.headers.multi_items()
        if name != "x-share-request-id"
    ) == sorted(
        (name, value)
        for name, value in unknown.headers.multi_items()
        if name != "x-share-request-id"
    )


async def test_internal_authorize_conceals_password_gate(client, root_user, db_pool):
    await _post_hello(client, root_user["headers"])
    client.cookies.set("share_s", root_user["session"])
    created = await client.post("/api/v1/artifacts/hello/links", json={"password": True})
    assert created.status_code == 201, created.text
    link = created.json()
    token = link["url"].rsplit("/", 1)[-1]
    path = f"/s/{token}/"
    client.cookies.clear()

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as internal_client:
        unknown = await internal_client.get(AUTHORIZE, headers={"X-Original-URI": UNKNOWN})
        headers = {"X-Original-URI": path}
        assert_same_404(await internal_client.get(AUTHORIZE, headers=headers), unknown)

        cookie_name = sharing.cookie_name(token)
        headers["Cookie"] = f"{cookie_name}=invalid"
        assert_same_404(await internal_client.get(AUTHORIZE, headers=headers), unknown)

        unlocked = await client.post(f"{path}unlock", data={"password": link["password"]})
        assert unlocked.status_code == 303
        cookie = client.cookies[cookie_name]
        headers["Cookie"] = f"{cookie_name}={cookie}"
        authorized = await internal_client.get(AUTHORIZE, headers=headers)
        assert authorized.status_code == 200
        assert authorized.headers["x-share-file"]

        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE recipient_session SET revoked_at = now() WHERE id = $1",
                sharing.parse_recipient_cookie(cookie),
            )
        assert_same_404(await internal_client.get(AUTHORIZE, headers=headers), unknown)


@pytest.mark.parametrize("proxied", [False, True], ids=["direct", "forwarded"])
async def test_internal_authorize_rejects_remote_clients_before_database(
    client, root_user, monkeypatch, proxied
):
    await _post_hello(client, root_user["headers"])
    owner_cookie = {"Cookie": f"share_s={root_user['session']}"}
    artifact = {"X-Forwarded-URI": "/hello"}
    allowed = await client.get(AUTHORIZE, headers=artifact | owner_cookie)
    assert allowed.status_code == 200
    unknown = {
        method: await client.request(method, AUTHORIZE, headers={"X-Forwarded-URI": UNKNOWN})
        for method in ("GET", "HEAD")
    }

    acquire = Mock(wraps=authorize.acquire_connection)
    lookup = AsyncMock(wraps=auth._lookup_session)
    monkeypatch.setattr(authorize, "acquire_connection", acquire)
    monkeypatch.setattr(auth, "_lookup_session", lookup)
    remote_ip = "198.51.100.23"
    app_for_request = ProxyHeadersMiddleware(app, trusted_hosts="127.0.0.1") if proxied else app
    peer = "127.0.0.1" if proxied else remote_ip
    forwarded = {"X-Forwarded-For": remote_ip} if proxied else {}
    transport = ASGITransport(app=app_for_request, client=(peer, 12345))

    async with AsyncClient(transport=transport, base_url="http://test") as remote:
        for method in ("GET", "HEAD"):
            for headers in (artifact | owner_cookie, artifact, {"X-Forwarded-URI": UNKNOWN}):
                blocked = await remote.request(method, AUTHORIZE, headers=headers | forwarded)
                assert_same_404(blocked, unknown[method])

    acquire.assert_not_called()
    lookup.assert_not_awaited()
