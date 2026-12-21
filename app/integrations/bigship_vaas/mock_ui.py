"""MOCK VaaS screens: development only.

Stands in for the real VaaS consent screen and subscription purchase so a real local WordPress can complete the
connect flow. It is mounted only when ``BSC_IDENTITY_PROVIDER=mock`` *and* the environment is local/test, and
``Settings`` already refuses the mock provider elsewhere. There is no real login: the merchant reference typed into
the form becomes a ``mock-merchant:<REF>`` identity. Every page carries a "MOCK" banner.

Forms use a double-submit CSRF token (SameSite=Strict cookie plus hidden field).
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import secrets
import uuid
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.core.dependencies import ContainerDep, SessionDep
from app.core.exceptions import AppError, BadRequest, Forbidden
from app.core.security import constant_time_equals
from app.integrations.bigship_vaas.mock_subscriptions import subscription_event
from app.modules.authentication.service import ConnectService
from app.modules.merchant.service import authenticate_merchant
from app.modules.webhooks.service import VaasEnvelope, WebhookService

router = APIRouter(prefix="/dev/mock-vaas", include_in_schema=False)
_REF_RE = re.compile(r"^[A-Za-z0-9_-]{2,64}$")
_CSRF_COOKIE = "bsc_mock_csrf"
_STYLE = """body{font-family:system-ui,sans-serif;max-width:720px;margin:24px auto;padding:0 16px;color:#13223a}
.mock{background:#b42318;color:#fff;padding:10px 14px;border-radius:8px;font-weight:700}
.card{border:1px solid #d6dbe4;border-radius:10px;padding:16px;margin:16px 0}
label{display:block;margin:10px 0 4px;font-weight:600}input,select{padding:8px;width:100%;box-sizing:border-box}
button{padding:10px 16px;margin:12px 8px 0 0;border-radius:8px;border:0;cursor:pointer}
.ok{background:#0b6bcb;color:#fff}.no{background:#e4e7ec}dt{font-weight:600}dd{margin:0 0 8px}"""
_BANNER = '<div class="mock">MOCK VaaS: local development only. This is not BigShip VaaS and performs no real login.</div>'


def _page(title: str, body: str, csrf: str | None = None) -> HTMLResponse:
    doc = f"<!doctype html><html><head><meta charset=utf-8><title>{html.escape(title)}</title><style>{_STYLE}</style></head><body>{_BANNER}{body}</body></html>"
    resp = HTMLResponse(doc, headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                      "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self' http: https:; frame-ancestors 'none'"})
    if csrf:
        resp.set_cookie(_CSRF_COOKIE, csrf, httponly=True, samesite="strict", max_age=900, path="/dev/mock-vaas")
    return resp


async def _form(request: Request) -> dict[str, str]:
    raw = await request.body()
    if len(raw) > 4096:
        raise BadRequest()
    data = {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True).items()}
    cookie = request.cookies.get(_CSRF_COOKIE, "")
    if not cookie or not constant_time_equals(cookie, data.get("csrf", "")):
        raise Forbidden(code="csrf_failed", message="Form expired. Reload the page.")
    return data


@router.get("/connect", response_class=HTMLResponse)
async def connect_page(connect_request_id: uuid.UUID, session: SessionDep, c: ContainerDep) -> HTMLResponse:
    try:
        req, inst = await ConnectService(session, c).describe(connect_request_id)
    except AppError as exc:
        return _page("Connect", f"<div class=card><h2>Cannot continue</h2><p>{html.escape(exc.message)}</p></div>")
    csrf = secrets.token_urlsafe(24)
    e = html.escape
    if inst.platform == "bagisto":
        platform_name, runtime = "Bagisto", f"Bagisto {e(inst.platform_version or '?')}"
    elif inst.platform == "laravel":
        platform_name, runtime = "Laravel", f"Laravel {e(inst.platform_version or '?')}"
    elif inst.platform == "php":
        platform_name, runtime = "PHP", "Plain PHP site"
    else:
        platform_name, runtime = "WooCommerce", f"WordPress {e(inst.wp_version or '?')} · WooCommerce {e(inst.wc_version or '?')}"
    body = f"""<h1>Connect a {platform_name} store</h1>
<div class=card><dl><dt>Store</dt><dd>{e(req.site_url)}</dd><dt>Environment</dt><dd>{e(req.environment)}</dd>
<dt>Connector</dt><dd>v{e(inst.plugin_version)} · {runtime} · PHP {e(inst.php_version or '?')}</dd>
<dt>Requested access</dt><dd>connector (store configuration, entitlements, heartbeat)</dd></dl></div>
<form method=post action="/dev/mock-vaas/connect" class=card>
<input type=hidden name=csrf value="{csrf}"><input type=hidden name=connect_request_id value="{e(str(req.id))}">
<label for=ref>Mock merchant reference</label><input id=ref name=merchant_ref value="DEMO001" pattern="[A-Za-z0-9_-]{{2,64}}" required>
<label for=sn>Store name</label><input id=sn name=store_name value="Local {platform_name}" maxlength=200>
<button class=ok name=decision value=approve>Authorize store</button><button class=no name=decision value=deny>Deny</button></form>"""
    return _page("Connect store (MOCK VaaS)", body, csrf)


@router.post("/connect")
async def connect_submit(request: Request, session: SessionDep, c: ContainerDep) -> RedirectResponse:
    form = await _form(request)
    ref = form.get("merchant_ref", "")
    if not _REF_RE.match(ref) or form.get("decision") not in ("approve", "deny"):
        raise BadRequest()
    principal = await authenticate_merchant(
        session, c.redis, c.identity_provider, f"mock-merchant:{ref}", pepper=c.pepper, cache_ttl_s=0
    )
    redirect_to = await ConnectService(session, c).decide(
        request_id=uuid.UUID(form["connect_request_id"]), approve=form["decision"] == "approve",
        principal=principal, store_name=form.get("store_name") or None,
    )
    return RedirectResponse(redirect_to, status_code=303)


@router.get("/", response_class=HTMLResponse)
async def subscriptions_page() -> HTMLResponse:
    csrf = secrets.token_urlsafe(24)
    options = "".join(f"<option>{p}</option>" for p in ("ADDRESS_FILL", "ADDRESS_INTELLIGENCE", "CX_RISK"))
    body = f"""<h1>Mock subscriptions</h1><p>Sends a mock <code>subscription.updated</code> event through the same processing path as a signed VaaS webhook.</p>
<form method=post action="/dev/mock-vaas/subscriptions" class=card><input type=hidden name=csrf value="{csrf}">
<label>Merchant reference</label><input name=merchant_ref value="DEMO001" required>
<label>Product</label><select name=product_code>{options}</select>
<label>Status</label><select name=status><option>active</option><option>expired</option><option>cancelled</option><option>suspended</option></select>
<label>Environment</label><select name=environment><option>sandbox</option><option>production</option></select>
<button class=ok>Apply</button></form>"""
    return _page("Mock subscriptions", body, csrf)


@router.post("/subscriptions", response_class=HTMLResponse)
async def subscriptions_submit(request: Request, session: SessionDep, c: ContainerDep) -> HTMLResponse:
    form = await _form(request)
    if not _REF_RE.match(form.get("merchant_ref", "")):
        raise BadRequest()
    event = subscription_event(merchant_ref=form["merchant_ref"], product_code=form.get("product_code", ""),
                               status=form.get("status", ""), environment=form.get("environment", "sandbox"))
    body = json.dumps(event).encode()
    outcome = await WebhookService(session, c).process(
        VaasEnvelope.model_validate(event), body_sha256=hashlib.sha256(body).hexdigest(),
        signed_at=int(event["data"]["version"] // 1_000_000), source_label="mock",
    )
    return _page("Applied", f"<div class=card><p>Mock event {html.escape(outcome)}: {html.escape(form['product_code'])} → {html.escape(form['status'])} for {html.escape(form['merchant_ref'])}.</p><a href='/dev/mock-vaas/'>Back</a></div>")
