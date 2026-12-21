"""Walk through the full "save a new address" flow against a running checkout service.

    python scripts/address_save_flow.py

Steps (see docs/ADDRESS_SAVE_FLOW.md):
  1. OTP send       POST /customers/otp/send
  2. Read OTP       GET  /dev/mock-otp/inbox          (local only, BSC_OTP_PROVIDER=mock)  -- or type it in
  3. OTP verify     POST /customers/otp/verify        -> customer session token
  4. List           GET  /address-fill/addresses      -> current_notice_version
  5. Save           POST /address-fill/addresses      -> 201 created
  6. Save again     POST /address-fill/addresses      -> 200 created=false (dedupe)
  7. Negative       consent=false -> 403, bad PIN -> 422
  8. List again     GET  /address-fill/addresses      -> the new address is listed

Env vars:
  BSC_API           service base URL, default http://localhost:8000
  BSC_STORE_TOKEN   connector access token of a connected store with ADDRESS_FILL active (required)
  BSC_SITE          that store's site URL, must match the token (required)
  BSC_PHONE         shopper phone, default +919876543210
  BSC_OTP_CODE      skip the mock inbox and use this code
"""

from __future__ import annotations

import json
import os
import secrets
import sys
from typing import Any

import httpx

BASE = os.environ.get("BSC_API", "http://localhost:8000").rstrip("/")
API = f"{BASE}/api/v1"
TOKEN = os.environ.get("BSC_STORE_TOKEN", "")
SITE = os.environ.get("BSC_SITE", "")
PHONE = os.environ.get("BSC_PHONE", "+919876543210")

ADDRESS = {
    "first_name": "Rahul", "last_name": "Sharma", "phone": PHONE,
    "line1": "12 MG Road", "line2": "Flat 4B", "landmark": "Near City Mall",
    "city": "Mumbai", "state": "Maharashtra", "pincode": "400001", "country": "IN", "label": "Home",
}


def show(step: str, r: httpx.Response, expect: int | tuple[int, ...]) -> dict[str, Any]:
    ok = r.status_code in ((expect,) if isinstance(expect, int) else expect)
    body: Any = r.json() if r.content and r.headers.get("content-type", "").startswith("application/json") else r.text
    print(f"\n{'OK ' if ok else 'FAIL'} [{r.status_code}] {step}")
    print(json.dumps(body, indent=2, default=str)[:1500])
    if not ok:
        sys.exit(1)
    return body if isinstance(body, dict) else {}


def main() -> None:
    if not TOKEN or not SITE:
        sys.exit("Set BSC_STORE_TOKEN and BSC_SITE (a connected store with ADDRESS_FILL active).")
    store_h = {"Authorization": f"Bearer {TOKEN}", "X-BigShip-Site": SITE}
    checkout = secrets.token_urlsafe(24)  # 16-128 chars of [A-Za-z0-9_-]

    with httpx.Client(timeout=20) as c:
        # 1-3. Shopper login by OTP -> trusted customer session bound to this store
        r = c.post(f"{API}/customers/otp/send", headers=store_h, json={"phone": PHONE, "checkout_session": checkout, "purpose": "login"})
        challenge = show("1. OTP send", r, 202)["challenge_id"]

        code = os.environ.get("BSC_OTP_CODE")
        if not code:
            r = c.get(f"{BASE}/dev/mock-otp/inbox", params={"phone": PHONE})
            code = show("2. Mock OTP inbox", r, 200)["code"] if r.status_code == 200 else input("OTP code: ").strip()

        r = c.post(f"{API}/customers/otp/verify", headers=store_h, json={"challenge_id": challenge, "code": code, "checkout_session": checkout})
        session_token = show("3. OTP verify", r, 200)["session_token"]
        h = {**store_h, "X-BigShip-Customer-Session": session_token}

        # 4. Current notice version (the consent text the checkbox showed)
        before = show("4. List addresses (before)", c.get(f"{API}/address-fill/addresses", headers=h), 200)
        notice = before["current_notice_version"]
        print(f"   saved={len(before['items'])}/{before['max_addresses']}  notice_version={notice}")

        payload = {"address": ADDRESS, "consent": {"address_save": True, "notice_version": notice}, "make_default": True}

        # 5. Save -> 201 (or 200 if this exact address was saved on an earlier run)
        saved = show("5. Save new address", c.post(f"{API}/address-fill/addresses", headers=h, json=payload), (200, 201))
        address_id = saved["address"]["id"]

        # 6. Same address, different spacing/case -> dedupe hash matches -> 200, created=false
        again = {**payload, "address": {**ADDRESS, "line1": "  12 mg  ROAD ", "city": "mumbai"}}
        dup = show("6. Save same address again (dedupe)", c.post(f"{API}/address-fill/addresses", headers=h, json=again), 200)
        assert dup["created"] is False and dup["address"]["id"] == address_id, "dedupe did not match"

        # 7. Negative cases
        no_consent = {**payload, "consent": {"address_save": False, "notice_version": notice}}
        show("7a. Save without consent", c.post(f"{API}/address-fill/addresses", headers=h, json=no_consent), 403)
        bad_pin = {**payload, "address": {**ADDRESS, "pincode": "12AB"}}
        show("7b. Save with invalid PIN", c.post(f"{API}/address-fill/addresses", headers=h, json=bad_pin), 422)
        old_notice = {**payload, "consent": {"address_save": True, "notice_version": "old-v0"}}
        show("7c. Save with outdated notice", c.post(f"{API}/address-fill/addresses", headers=h, json=old_notice), 422)

        # 8. Listed at this store
        after = show("8. List addresses (after)", c.get(f"{API}/address-fill/addresses", headers=h), 200)
        assert any(i["id"] == address_id for i in after["items"]), "saved address not listed"

    print(f"\nDone. Address {address_id} saved and listed.")


if __name__ == "__main__":
    main()
