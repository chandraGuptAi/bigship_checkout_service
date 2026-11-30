# Address Vault Security (Phase 3D–3E)

The vault holds addresses that customers chose to save at a store, with explicit consent. This document covers
what is stored, who can read it and how it is erased. Consent rules: `CONSENT_MANAGEMENT.md`. Tests:
`tests/integration/test_phase3_address_fill.py`.

## 1. What is stored

Table `customer_addresses`, merchant-scoped, forced RLS (ADR-010).

| Field | Storage |
|---|---|
| first/last name, phone, company, line1, line2, landmark | `*_enc`: envelope encryption (AES-256-GCM, fresh data key per value, KEK-wrapped). AAD = `customer_addresses.<field>_enc|<row id>`, so a ciphertext copied to another row or column fails to decrypt |
| city, state code (WooCommerce code, e.g. `MH`), PIN, country | Plain, for validation (DATABASE_DESIGN §3). Wiped on deletion too |
| `normalized_hash` | `HMAC(pepper, "address-dedupe|<customer_id>" ‖ canonical address)`. Used only to dedupe within one customer, so it cannot correlate customers |
| label | Restricted charset `[\w .'-]{1,32}` |

**Not stored:** historical ERP or order addresses. Nothing is imported (Q5). The vault only contains what a customer saved
through `POST /address-fill/addresses` with `consent.address_save = true`.

## 2. Who can read an address

`GET /address-fill/addresses` and `POST /address-fill/addresses/{id}/select` return an address only if **all** of these hold:

1. A valid store credential (JWT, site binding, not revoked) and an operational `ADDRESS_FILL` entitlement.
2. A trusted session **for that store** (`X-BigShip-Customer-Session`), created by an OTP verified at that store.
3. The address belongs to the session's customer (`customer_id`) within the merchant (RLS).
4. An **active grant** for (address, store) exists under an **active consent** of that customer.

If any of these fails, the response is `404`, the same as for a random id. This holds for select, edit, delete,
make-default and confirm, so there is no IDOR or existence oracle. Ownership is checked before the re-authentication check
for the same reason.

Consequences (all tested):
- Verifying the same phone at another store of the same merchant shows **no** addresses (no grant there).
  Cross-store reuse needs a separate `cross_store_address_reuse` consent, which is pinned off (D8).
- Another merchant never sees the customer at all (separate customer, different blind index, RLS).
- A store-A session is rejected at store B (`401`).

Listing returns **masked previews** (`name_preview` like `A•• V••`, `line1_preview` with the first 4 characters).
Full fields are returned only by `select`, after the customer picks an address. Each select updates
`last_used_at` and writes an audit record (no PII).

## 3. Writes

| Operation | Rule |
|---|---|
| Save | Explicit `consent.address_save=true` with the **current** notice version (`BSC_ADDRESS_SAVE_NOTICE_VERSION`), otherwise `403 consent_required` / `422 notice_outdated`. Hard validation (required fields, PIN format, known state) → `422` with field paths only. The first address becomes the default. The same address saved again (case, space and punctuation insensitive) returns `200 created:false`. Limit `BSC_MAX_SAVED_ADDRESSES` (10) → `409 address_limit_reached` |
| Edit | Owner + grant, then a **fresh OTP** (≤ `BSC_CUSTOMER_REAUTH_WINDOW_S`, 15 min), otherwise `403 reauthentication_required` (step-up in CUSTOMER_AUTHENTICATION §4). A duplicate of another saved address → `409 duplicate_address` |
| Delete | Owner + grant + fresh OTP. **Erasure**: every `*_enc` column, city, state, PIN, hash and label set to NULL. Status `deleted`, all grants revoked. A database CHECK (`deleted_is_erased`) makes it impossible to keep data in a deleted row |
| Default | Owner + grant. At most one default per customer (partial unique index) |

## 4. Retention (provisional until Q13)

`python -m scripts.customer_data_maintenance purge` (named `system_context`, idempotent):

| Data | Rule |
|---|---|
| Saved addresses unused for `BSC_ADDRESS_RETENTION_DAYS` (365) | Erased as above, grants revoked |
| Address tombstones | Deleted 30 days after erasure |
| OTP challenges | Deleted 1 day after expiry |
| Trusted sessions | Deleted 30 days after expiry or revocation |
| Address confirmations (PII-free) | Deleted after 180 days |

## 5. Key rotation

- **KEK**: add a KEK, make it active, keep the old one decrypt-only. Reads keep working immediately (tested).
  `python -m scripts.customer_data_maintenance rewrap [--merchant <id>]` re-wraps data keys only. Ciphertexts are not
  re-encrypted. Tokens that cannot be unwrapped are counted and skipped, never logged. `count-old-kek` must report 0 before the old KEK
  is retired.
- **Blind index**: add an index-key version and make it active. Lookups try every live version and upgrade a hit in place,
  so returning customers are still recognised (tested).

## 6. Basic assistance and the provider adapter

`POST /address-fill/assist` and `POST /address-fill/confirm` use deterministic local rules only (`assist.py`):
- whitespace and control-character cleanup
- PIN digits
- state name and alias → WooCommerce code
- required fields
- a soft PIN-prefix ↔ state check against the public India Post zone layout

A mismatch returns `needs_attention` and is **never corrected silently**. The customer's version wins (R-AF4), and
`deliverability_guaranteed` is always `false`. Scoring belongs to Address Intelligence (Phase 4).

**`Address_Subscription_api` adapter** (`app/integrations/address_provider/address_subscription_api.py`). The service
itself is unmodified (D4). The contract was inspected read-only on 2026-11-30:
- It has **no PIN-lookup endpoint**. Its only address endpoint is `POST /api/v1/address/verify`.
- Every call requires a **seller's BigShip token** (or that service's own JWT). There is no service-to-service credential for this
  service to use.
- When configured, it sends address text to **Gemini, Ola Maps and Photon**. There is no per-request way to switch that off.

The adapter is therefore **disabled by default** (`BSC_ADDRESS_PROVIDER=none` → status `unavailable`). Configuration
refuses to enable it unless `BSC_ADDRESS_PROVIDER_EXTERNAL_AI_APPROVED=true` is set deliberately after the DPA
question (Q9) is resolved. A service credential also has to be agreed (new item N7). When enabled, it maps
`VERIFIED`/`LIKELY_VALID` → `verified` and `NEEDS_REVIEW`/`INVALID` → `needs_attention`. It passes through only suggestions
the service marked `is_corrected`, and turns any error or timeout into `unavailable`.

## 7. Output handling (XSS)

The API stores shopper text as text and returns JSON only (`Content-Type: application/json`, `nosniff`,
`default-src 'none'`). Markup is returned unchanged, and **the connector must escape on output**. The plugin fills
form fields via `.value` / the Blocks data store, never `innerHTML`. See WOOCOMMERCE_ADDRESS_FILL.md.
