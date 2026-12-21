# New Address Save — Full Process

How a shopper's new address gets saved to the Address Vault, end to end.
Runnable walkthrough: [`scripts/address_save_flow.py`](../scripts/address_save_flow.py).

Code:
- Route: `POST /api/v1/address-fill/addresses` → [app/modules/address_fill/router.py](../app/modules/address_fill/router.py) `save_address`
- Logic: `AddressVault.save` → [app/modules/address_fill/service.py](../app/modules/address_fill/service.py)
- Validation/normalisation: `assess` → [app/modules/address_fill/assist.py](../app/modules/address_fill/assist.py)
- Consent + grants: `ConsentService.give / grant` → [app/modules/consent/service.py](../app/modules/consent/service.py)

---

## 1. Prerequisites (before the save call)

| # | What | How |
|---|------|-----|
| 1 | Store is connected | WordPress plugin holds a connector access token (`aud=bsc-connector`) |
| 2 | `ADDRESS_FILL` entitlement active | `require_product("ADDRESS_FILL")` on the router |
| 3 | `saved_address_retrieval` setting ON for the store | `_require_retrieval` → else `FeatureDisabled` |
| 4 | Shopper verified by OTP | `POST /customers/otp/send` → `POST /customers/otp/verify` → `session_token` |

Headers on every save call (WordPress → service, server-to-server):

```
Authorization: Bearer <store access token>
X-BigShip-Site: https://shop.example.in          # must match the token's site claim (clone protection)
X-BigShip-Customer-Session: <session_token>      # from otp/verify, bound to this store
```

---

## 2. Sequence diagram

```mermaid
sequenceDiagram
    autonumber
    actor Shopper
    participant WP as WordPress plugin
    participant API as Checkout Service (FastAPI)
    participant OTP as OTP provider
    participant DB as PostgreSQL (RLS)

    Note over Shopper,DB: A. Login (once per trusted session)
    Shopper->>WP: enters phone at checkout
    WP->>API: POST /customers/otp/send {phone, checkout_session}
    API->>OTP: send code
    API-->>WP: 202 {challenge_id}
    Shopper->>WP: enters 6-digit code
    WP->>API: POST /customers/otp/verify {challenge_id, code, checkout_session}
    API->>DB: find_or_create customer, issue session
    API-->>WP: {session_token, returning_customer}

    Note over Shopper,DB: B. Read current notice version (shown in the consent checkbox)
    WP->>API: GET /address-fill/addresses
    API-->>WP: {items, max_addresses, current_notice_version, consent}

    Note over Shopper,DB: C. Save new address
    Shopper->>WP: fills address + ticks "Save this address"
    WP->>API: POST /address-fill/addresses {address, consent, make_default}
    API->>API: auth store token + site, resolve customer session
    API->>API: entitlement + saved_address_retrieval check
    API->>API: consent.address_save == true? notice_version current?
    API->>API: assess(): normalise + validate (incomplete → 422)
    API->>API: normalise phone (E.164)
    API->>DB: ConsentService.give() → customer_consents (reuse / supersede / insert)
    API->>DB: SELECT by normalized_hash (dedupe)
    alt same address already saved
        API->>DB: grant (if missing)
        API-->>WP: 200 {created:false}
    else new address
        API->>DB: COUNT active ≥ max_saved_addresses? → 409
        API->>DB: INSERT customer_addresses (PII encrypted per field)
        API->>DB: INSERT address_grants (address ↔ store ↔ consent)
        API->>DB: set_default (if asked or first address)
        API-->>WP: 201 {address: masked preview, created:true, consent}
    end
    API->>DB: audit_log "address.saved"
```

---

## 3. Decision flowchart (inside the save call)

```mermaid
flowchart TD
    A[POST /address-fill/addresses] --> B{Store token valid<br/>+ site header matches?}
    B -- no --> E401[401 / 403 site_mismatch]
    B -- yes --> C{ADDRESS_FILL entitlement?}
    C -- no --> E403a[403 entitlement_required]
    C -- yes --> D{Customer session valid<br/>for this store?}
    D -- no --> E401b[401 customer_session_invalid]
    D -- yes --> F{saved_address_retrieval ON?}
    F -- no --> E403b[403 feature_disabled]
    F -- yes --> G{consent.address_save = true?}
    G -- no --> E403c[403 consent_required]
    G -- yes --> H{notice_version == current?}
    H -- no --> E422a[422 notice_outdated]
    H -- yes --> I[assess: normalise + validate]
    I --> J{status == incomplete?}
    J -- yes --> E422b[422 required / too_short /<br/>invalid_format / unknown_state]
    J -- no --> K{phone valid?}
    K -- no --> E422c[422 address.phone]
    K -- yes --> L[Consent give:<br/>reuse / supersede / insert]
    L --> M[dedupe hash =<br/>HMAC pepper, customer_id + normalised fields]
    M --> N{Active row with same hash?}
    N -- yes --> O[grant to this store if missing] --> R200[200 created=false]
    N -- no --> P{active count ≥ max 10?}
    P -- yes --> E409[409 address_limit_reached]
    P -- no --> Q[INSERT encrypted row<br/>+ grant<br/>+ default if first / asked]
    Q --> R201[201 created=true]
```

---

## 4. Step-by-step (what the code does)

1. **Router guards** — `require_product("ADDRESS_FILL")`, `StoreDep` (JWT verify, Redis revocation check, `X-BigShip-Site` match, `tenant_scope` for RLS), `CustomerDep` (resolves `X-BigShip-Customer-Session` against this store).
2. **Feature flag** — `address_fill_settings(store).saved_address_retrieval` must be true.
3. **Consent check** — `consent.address_save` must be `true` (else `consent_required`), and `consent.notice_version` must equal `settings.address_save_notice_version` (default `2026-11-v1`; else `notice_outdated`).
4. **Validate** — `assess()`:
   - cleans text fields, normalises PIN to 6 digits, maps state name/alias → state code (e.g. `Maharashtra` → `MH`).
   - required: `first_name, line1, city, state, pincode`.
   - hard errors (→ 422): `required`, `too_short` (line1 < 3), `invalid_format` (PIN), `unknown_state`.
   - soft issue (still saved): `pincode_state_mismatch` → status `needs_attention`.
   - phone (optional) normalised to E.164 with allowed country codes.
5. **Consent record** — `ConsentService.give()`:
   - same active consent + same notice version → reused.
   - active consent with old version → marked `revoked/superseded`, new one inserted, existing grants moved to it.
   - none → new `customer_consents` row (evidence: channel, store_id, notice_version — no PII).
6. **Dedupe** — `normalized_hash = HMAC(pepper, "address-dedupe|<customer_id>", casefolded name+line1+line2+landmark+city+state+pin)`. Same address typed with different case/spaces/punctuation = same hash.
7. **New row** (if no match):
   - limit check: active addresses < `max_saved_addresses` (default 10).
   - `id = uuid7()`; `first_name, last_name, phone, company, line1, line2, landmark` encrypted individually with envelope cipher, context `customer_addresses.<field>_enc|<id>`.
   - `city, state_code, pincode, country=IN` stored in clear (for analytics / lookups).
   - first ever address becomes default automatically.
8. **Grant** — `address_grants` row links address ↔ store ↔ consent. This is what makes the address visible at *this* store (`eligible_address_ids`).
9. **Default** — if `make_default` (or first address): all others for the customer set `is_default=false`.
10. **Audit** — `audit_log` action `address.saved` with `created` flag (no address data).
11. **Response** — masked preview only (`line1_preview: "12 M••••••"`, `name_preview: "R• S•••"`), never the full address.

---

## 5. Tables touched

```mermaid
erDiagram
    customer_consents ||--o{ address_grants : "authorises"
    customer_addresses ||--o{ address_grants : "granted via"
    stores ||--o{ address_grants : "visible at"

    customer_consents {
        uuid id PK
        uuid merchant_id
        uuid store_id
        uuid customer_id
        string purpose "address_save"
        string notice_version
        string status "active | revoked"
        jsonb evidence "PII-free"
    }
    customer_addresses {
        uuid id PK "uuid7"
        uuid merchant_id
        uuid customer_id
        uuid origin_store_id
        string status "active | deleted"
        text first_name_enc
        text line1_enc
        text phone_enc
        string city
        string state_code
        string pincode
        string normalized_hash "dedupe"
        bool is_default
    }
    address_grants {
        uuid id PK
        uuid address_id
        uuid store_id
        uuid consent_id FK
        string status "active | revoked"
    }
```

Plus `audit_log` (`address.saved`). No usage is metered on save (usage is metered on `select` = retrieval and on `confirm`).

---

## 6. Request / response

**Request**

```http
POST /api/v1/address-fill/addresses
Authorization: Bearer eyJ...
X-BigShip-Site: https://shop.example.in
X-BigShip-Customer-Session: <session_token>
Content-Type: application/json

{
  "address": {
    "first_name": "Rahul", "last_name": "Sharma", "phone": "+919876543210",
    "line1": "12 MG Road", "line2": "Flat 4B", "landmark": "Near City Mall",
    "city": "Mumbai", "state": "Maharashtra", "pincode": "400001",
    "country": "IN", "label": "Home"
  },
  "consent": { "address_save": true, "notice_version": "2026-11-v1" },
  "make_default": true
}
```

Unknown fields are rejected (`extra="forbid"`).

**201 Created** (200 if the same address already existed)

```json
{
  "address": {
    "id": "0193...", "label": "Home", "is_default": true,
    "name_preview": "R•••• S•••••", "line1_preview": "12 M••••••",
    "city": "Mumbai", "state_code": "MH", "pincode": "400001", "country": "IN",
    "last_used_at": null
  },
  "created": true,
  "consent": { "id": "...", "purpose": "address_save", "notice_version": "2026-11-v1",
               "status": "active", "granted_at": "...", "revoked_at": null }
}
```

**Errors**

| HTTP | code | When |
|------|------|------|
| 401 | `invalid_token` / `token_revoked` | bad store token |
| 403 | `site_mismatch` | `X-BigShip-Site` ≠ token site |
| 403 | `entitlement_required` | `ADDRESS_FILL` not active for the store |
| 401 | `customer_session_invalid` | missing/expired customer session |
| 403 | `feature_disabled` | `saved_address_retrieval` off |
| 403 | `consent_required` | `address_save: false` |
| 422 | `validation_failed` | `notice_outdated`, `required`, `invalid_format`, `unknown_state`, `too_short`, phone |
| 409 | `address_limit_reached` | already 10 active addresses |

---

## 7. After save

- `GET /address-fill/addresses` lists it (eligible = active grant at this store + active consent).
- `POST /address-fill/addresses/{id}/select` reveals the full address at checkout (metered as `address_retrieval`).
- Edit / delete need a fresh OTP (`customer_reauth_window_s`, default 15 min).
- Revoking consent (`DELETE /consents/{id}`) erases addresses not granted to any other store.
