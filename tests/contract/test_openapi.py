"""Contract guards. Each phase extends ``EXPECTED_ROUTES`` deliberately; an unplanned route fails this test."""

from tests.conftest import build_settings, staging_overrides

V1 = "/api/v1"
EXPECTED_ROUTES = {
    ("GET", "/health/live"),
    ("GET", "/health/ready"),
    # Phase 2: platform and plugin management
    ("GET", f"{V1}/merchants/me"),
    ("GET", f"{V1}/merchants/me/profile"),
    ("GET", f"{V1}/stores"),
    ("GET", f"{V1}/stores/{{store_id}}"),
    ("POST", f"{V1}/stores/{{store_id}}/disconnect"),
    ("GET", f"{V1}/stores/{{store_id}}/activation-checklist"),
    ("GET", f"{V1}/stores/{{store_id}}/config"),
    ("PATCH", f"{V1}/stores/{{store_id}}/config"),
    ("GET", f"{V1}/stores/{{store_id}}/entitlements"),
    ("GET", f"{V1}/plugins/releases"),
    ("GET", f"{V1}/plugins/releases/latest"),
    ("POST", f"{V1}/plugins/download-token"),
    ("GET", f"{V1}/plugins/download/{{token}}"),
    ("POST", f"{V1}/plugins/installations"),
    ("GET", f"{V1}/plugins/installations"),
    ("POST", f"{V1}/plugins/heartbeat"),
    ("POST", f"{V1}/plugins/activation"),
    ("POST", f"{V1}/plugins/deactivation"),
    ("GET", f"{V1}/plugins/update-check"),
    ("POST", f"{V1}/connect/initiate"),
    ("GET", f"{V1}/connect/authorize"),
    ("POST", f"{V1}/connect/authorize"),
    ("POST", f"{V1}/connect/token"),
    ("POST", f"{V1}/connect/refresh"),
    ("POST", f"{V1}/connect/revoke"),
    ("POST", f"{V1}/webhooks/vaas"),
    # Phase 3A-3C: customer identity, OTP, trusted sessions
    ("POST", f"{V1}/customers/otp/send"),
    ("POST", f"{V1}/customers/otp/verify"),
    ("GET", f"{V1}/customers/session"),
    ("POST", f"{V1}/customers/session/refresh"),
    ("POST", f"{V1}/customers/session/revoke"),
    ("POST", f"{V1}/stores/{{store_id}}/customer-sessions/revoke"),
    # Phase 3D-3E: consent, address vault, Address Fill
    ("GET", f"{V1}/address-fill/addresses"),
    ("POST", f"{V1}/address-fill/addresses"),
    ("POST", f"{V1}/address-fill/addresses/{{address_id}}/select"),
    ("PATCH", f"{V1}/address-fill/addresses/{{address_id}}"),
    ("DELETE", f"{V1}/address-fill/addresses/{{address_id}}"),
    ("POST", f"{V1}/address-fill/addresses/{{address_id}}/default"),
    ("POST", f"{V1}/address-fill/assist"),
    ("GET", f"{V1}/address-fill/activity"),
    ("POST", f"{V1}/address-fill/confirm"),
    ("POST", f"{V1}/consents"),
    ("GET", f"{V1}/consents"),
    ("DELETE", f"{V1}/consents/{{consent_id}}"),
    # Phase 3F: usage metering
    ("GET", f"{V1}/stores/{{store_id}}/usage"),
    ("GET", f"{V1}/usage"),
    # Phase 4G: Address Intelligence
    ("GET", f"{V1}/address-intelligence/status"),
    ("POST", f"{V1}/address-intelligence/verify"),
    ("POST", f"{V1}/address-intelligence/normalize"),
    ("POST", f"{V1}/address-intelligence/suggest"),
    ("POST", f"{V1}/address-intelligence/score"),
    ("POST", f"{V1}/address-intelligence/orders/assess"),
    ("GET", f"{V1}/address-intelligence/orders/{{order_ref}}"),
    ("GET", f"{V1}/address-intelligence/assessments"),
    ("GET", f"{V1}/address-intelligence/assessments/{{assessment_id}}"),
    ("POST", f"{V1}/address-intelligence/assessments/{{assessment_id}}/suggestion-outcome"),
    ("GET", f"{V1}/address-intelligence/reviews"),
    ("GET", f"{V1}/address-intelligence/reviews/{{review_id}}"),
    ("POST", f"{V1}/address-intelligence/reviews/{{review_id}}/actions"),
    # Phase 4I: Address Intelligence analytics (merchant)
    ("GET", f"{V1}/address-intelligence/analytics/overview"),
    ("GET", f"{V1}/address-intelligence/analytics/daily"),
    ("POST", f"{V1}/cx-risk/evaluate"),
    ("POST", f"{V1}/cx-risk/orders/events"),
    ("GET", f"{V1}/cx-risk/policy"),
    ("GET", f"{V1}/plans"),
    ("POST", f"{V1}/plans/{{plan_id}}/purchase"),
    ("GET", f"{V1}/onboarding/status"),
    ("POST", f"{V1}/auth/login"),
    ("POST", f"{V1}/auth/signup"),
    ("POST", f"{V1}/auth/login/mfa/send"),
    ("POST", f"{V1}/auth/login/mfa/verify"),
    ("POST", f"{V1}/cx-risk/logistics/events"),
    ("GET", f"{V1}/cx-risk/analytics/overview"),
}


async def test_route_inventory_matches_phase(client_factory) -> None:
    c = await client_factory(build_settings())
    spec = (await c.get("/openapi.json")).json()
    routes = {(m.upper(), p) for p, ops in spec["paths"].items() for m in ops}
    assert routes == EXPECTED_ROUTES


async def test_openapi_metadata_and_root_path(client_factory) -> None:
    c = await client_factory(build_settings(root_path="/checkout"))
    spec = (await c.get("/openapi.json")).json()
    assert spec["info"]["title"] == "BigShip Checkout Service"
    assert spec["servers"] == [{"url": "/checkout"}]
    assert spec["paths"]["/health/ready"]["get"]["tags"] == ["platform"]


async def test_mock_vaas_pages_mounted_only_in_local_test(client_factory) -> None:
    local = await client_factory(build_settings())
    assert (await local.get("/dev/mock-vaas/")).status_code == 200
    staging = await client_factory(build_settings(**staging_overrides()))
    assert (await staging.get("/dev/mock-vaas/")).status_code == 404


async def test_error_schema_is_consistent_for_auth_failures(client_factory) -> None:
    c = await client_factory(build_settings())
    for method, path in [("GET", f"{V1}/merchants/me"), ("GET", f"{V1}/stores"), ("POST", f"{V1}/plugins/heartbeat")]:
        r = await c.request(method, path, json={} if method == "POST" else None)
        assert r.status_code in (401, 422), (path, r.status_code)
        assert set(r.json()["error"]) >= {"code", "message", "request_id"}


async def test_address_intelligence_contract_is_advisory(client_factory) -> None:
    c = await client_factory(build_settings())
    spec = (await c.get("/openapi.json")).json()
    schemas = spec["components"]["schemas"]
    for name in ("AssessmentOut", "VerifyOut"):
        assert schemas[name]["properties"]["deliverability_guaranteed"]["const"] is False
    assert "quality_score" not in schemas["VerifyOut"]["properties"]  # verify: status and reasons, no score
    assert schemas["StatusOut"]["properties"]["advisory_only"]["const"] is True
    actions = schemas["ReviewActionIn"]["properties"]["action"]["enum"]
    assert set(actions) == {"confirm", "request_improvement", "record_correction", "reassess", "resolve", "close", "cancel", "override"}
