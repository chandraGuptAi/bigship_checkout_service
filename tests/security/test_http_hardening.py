import secrets

from tests.conftest import build_settings, staging_overrides
from tests.unit.test_app_http import add_test_routes

SPOOFED = {
    "X-Consumer-ID": "merchant-of-someone-else",
    "X-Authenticated-Merchant": "m-999",
    "X-Merchant-Id": "m-999",
    "X-Store-Id": "s-999",
    "X-Request-ID": "trace-12345678",
}


async def test_security_headers_present(client_factory) -> None:
    c = await client_factory()
    r = await c.get("/health/live")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-frame-options"] == "DENY"
    assert "default-src 'none'" in r.headers["content-security-policy"]
    assert "strict-transport-security" not in r.headers  # only production-like


async def test_hsts_in_production_like_env(client_factory) -> None:
    c = await client_factory(build_settings(**staging_overrides()))
    r = await c.get("/health/live")
    assert r.headers["strict-transport-security"].startswith("max-age=")


async def test_docs_hidden_outside_local(client_factory) -> None:
    c = await client_factory(build_settings(**staging_overrides()))
    assert (await c.get("/docs")).status_code == 404
    assert (await c.get("/openapi.json")).status_code == 404


async def test_identity_headers_stripped_without_trusted_gateway(client_factory) -> None:
    c = await client_factory(configure=add_test_routes)
    r = await c.get("/_t/headers", headers=SPOOFED)
    body = r.json()
    assert body["gateway_verified"] is False
    assert set(body["headers"]) == {"x-request-id"}


async def test_identity_headers_require_valid_gateway_secret(client_factory) -> None:
    secret = secrets.token_urlsafe(48)
    s = build_settings(trusted_gateway_enabled=True, trusted_gateway_secret=secret)
    c = await client_factory(s, configure=add_test_routes)

    wrong = (await c.get("/_t/headers", headers={**SPOOFED, "X-BSC-Gateway-Auth": "nope"})).json()
    assert wrong["gateway_verified"] is False and "x-merchant-id" not in wrong["headers"]

    ok = (await c.get("/_t/headers", headers={**SPOOFED, "X-BSC-Gateway-Auth": secret})).json()
    assert ok["gateway_verified"] is True
    assert ok["headers"]["x-merchant-id"] == "m-999"
    assert "x-bsc-gateway-auth" not in ok["headers"]  # the credential never reaches handlers


async def test_non_numeric_content_length_rejected(client_factory) -> None:
    c = await client_factory(configure=add_test_routes)
    r = await c.post("/_t/echo", content=b"{}", headers={"content-type": "application/json", "content-length": "-1"})
    assert r.status_code in (400, 413)
