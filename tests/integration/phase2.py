"""Phase 2 integration harness: a real app against real PostgreSQL (runtime role, RLS enforced) and Redis.

VaaS identity and subscriptions are the development mocks; every helper says so in its name.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import secrets
import uuid
import zipfile
from dataclasses import dataclass, field
from typing import Any

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from app.core.security import pkce_challenge, sign_webhook
from app.integrations.bigship_vaas.mock_subscriptions import subscription_event
from app.modules.plugin_management.service import ReleaseService, ReleaseSpec
from app.modules.plugin_management.signing import public_key_b64

V1 = "/api/v1"


def make_signing_key() -> tuple[str, str]:
    key = ed25519.Ed25519PrivateKey.generate()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    return pem, public_key_b64(key)


def plugin_zip(version: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("bigship-checkout/bigship-checkout.php", f"<?php\n/**\n * Plugin Name: BigShip Checkout\n * Version: {version}\n */\n")
        z.writestr("bigship-checkout/readme.txt", "=== BigShip Checkout ===\n")
    return buf.getvalue()


def mock_merchant(ref: str, roles: str | None = None) -> dict[str, str]:
    return {"Authorization": f"Bearer mock-merchant:{ref}" + (f":{roles}" if roles else "")}


@dataclass
class Connection:
    store_id: str
    access_token: str
    refresh_token: str
    installation_uid: str
    site_url: str
    webhook_secret: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.access_token}", "X-BigShip-Site": self.site_url}


class Harness:
    def __init__(self, client: httpx.AsyncClient, container: Any, webhook_secret: str, signing_pem: str, signing_pub: str) -> None:
        self.c = client
        self.container = container
        self.webhook_secret = webhook_secret
        self.signing_pem = signing_pem
        self.signing_pub = signing_pub

    async def publish(self, version: str = "0.1.0", min_supported: str = "0.1.0", channel: str = "dev") -> Any:
        """Publish once per version: tests share one database, and releases are immutable (unique version)."""
        from app.core.exceptions import NotFound

        async with self.container.session_factory() as s, s.begin():
            svc = ReleaseService(s, self.container.artifact_store)
            try:
                existing = await svc.by_version(version)
                self.container.artifact_store.put(existing.artifact_key, plugin_zip(version))  # fresh tmp dir per test
                return existing
            except NotFound:
                pass
            return await svc.publish(
                ReleaseSpec(version=version, min_wp="6.2", min_php="7.4", min_wc="8.0", min_supported_connector_version=min_supported,
                            channel=channel, tested_wp="6.7"),
                plugin_zip(version), signing_key_pem=self.signing_pem, signing_key_id="test-key",
            )

    async def mock_vaas_subscription(self, merchant_ref: str, product: str, status: str = "active", **kw: Any) -> httpx.Response:
        event = subscription_event(merchant_ref=merchant_ref, product_code=product, status=status, **kw)
        return await self.post_vaas_webhook(event)

    async def post_vaas_webhook(self, event: dict[str, Any], *, secret: str | None = None, timestamp: int | None = None) -> httpx.Response:
        body = json.dumps(event, separators=(",", ":")).encode()
        sig = sign_webhook(body, (secret or self.webhook_secret).encode(), timestamp=timestamp)
        return await self.c.post(f"{V1}/webhooks/vaas", content=body, headers={"X-BSC-Signature": sig, "Content-Type": "application/json"})

    async def register(self, uid: str, site: str, **over: Any) -> httpx.Response:
        body = {
            "installation_uid": uid, "site_url": site, "environment": "sandbox", "plugin_version": "0.1.0",
            "wp_version": "6.7.1", "wc_version": "9.4.2", "php_version": "8.2.12",
            "capabilities": {"classic_checkout": True, "checkout_blocks": True, "hpos": True}, **over,
        }
        return await self.c.post(f"{V1}/plugins/installations", json=body)

    async def initiate(self, uid: str, site: str, verifier: str, state: str, redirect_uri: str | None = None) -> httpx.Response:
        return await self.c.post(f"{V1}/connect/initiate", json={
            "installation_uid": uid, "site_url": site,
            "redirect_uri": redirect_uri or f"{site}/wp-admin/admin.php?page=bigship-checkout",
            "code_challenge": pkce_challenge(verifier), "code_challenge_method": "S256", "state": state, "environment": "sandbox",
        })

    async def approve(self, merchant_ref: str, request_id: str, decision: str = "approve") -> httpx.Response:
        return await self.c.post(f"{V1}/connect/authorize", headers=mock_merchant(merchant_ref),
                                 json={"connect_request_id": request_id, "decision": decision, "store_name": "Test store"})

    async def exchange(self, code: str, verifier: str, uid: str, site: str) -> httpx.Response:
        return await self.c.post(f"{V1}/connect/token", json={
            "grant_type": "authorization_code", "code": code, "code_verifier": verifier, "installation_uid": uid,
            "redirect_uri": f"{site}/wp-admin/admin.php?page=bigship-checkout",
        })

    async def authorize_code(self, merchant_ref: str, site: str, uid: str | None = None) -> dict[str, str]:
        uid = uid or str(uuid.uuid4())
        assert (await self.register(uid, site)).status_code == 201
        verifier, state = secrets.token_urlsafe(48), secrets.token_urlsafe(24)
        init = await self.initiate(uid, site, verifier, state)
        assert init.status_code == 201, init.text
        req_id = init.json()["connect_request_id"]
        appr = await self.approve(merchant_ref, req_id)
        assert appr.status_code == 200, appr.text
        q = dict(httpx.URL(appr.json()["redirect_to"]).params)
        assert q["state"] == state
        return {"code": q["code"], "verifier": verifier, "uid": uid, "request_id": req_id}

    async def connect(self, merchant_ref: str, site: str | None = None) -> Connection:
        site = site or f"https://{secrets.token_hex(4)}.shop.example.in"
        g = await self.authorize_code(merchant_ref, site)
        tok = await self.exchange(g["code"], g["verifier"], g["uid"], site)
        assert tok.status_code == 200, tok.text
        t = tok.json()
        return Connection(t["store_id"], t["access_token"], t["refresh_token"], g["uid"], site, t.get("webhook_secret"),
                          extra={"code": g["code"], "verifier": g["verifier"]})

    async def refresh(self, conn: Connection, refresh_token: str | None = None, site: str | None = None) -> httpx.Response:
        return await self.c.post(f"{V1}/connect/refresh", json={
            "grant_type": "refresh_token", "refresh_token": refresh_token or conn.refresh_token,
            "installation_uid": conn.installation_uid, "site_url": site or conn.site_url,
        })

    async def heartbeat(self, conn: Connection, **over: Any) -> httpx.Response:
        body = {"plugin_version": "0.1.0", "wp_version": "6.7.1", "wc_version": "9.4.2", "php_version": "8.2.12", "config_revision": None,
                "capabilities": {"classic_checkout": True, "checkout_blocks": True, "hpos": True}, "operational_status": "ok", **over}
        return await self.c.post(f"{V1}/plugins/heartbeat", json=body, headers=conn.headers)

    async def activate(self, conn: Connection, **override: bool) -> httpx.Response:
        checks = {k: True for k in ("php_compatible", "wordpress_compatible", "woocommerce_active", "credentials_valid",
                                    "entitlements_synced", "configuration_synced", "heartbeat_sent", "checkout_unaffected")}
        checks.update(override)
        return await self.c.post(f"{V1}/plugins/activation", json={"checks": checks}, headers=conn.headers)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()
