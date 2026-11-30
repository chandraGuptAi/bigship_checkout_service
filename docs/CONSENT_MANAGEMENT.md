# Consent Management (Phase 3D)

Consent is purpose-specific, versioned and revocable, recorded per customer **and** per store. This follows the DPDP Act 2023:
consent must be specific, informed and withdrawable (NFR-6). Code: `app/modules/consent`. Tests:
`tests/integration/test_phase3_address_fill.py`.

> Legal review of the notice text, the retention periods (Q13) and any cross-store or cross-merchant reuse is still
> required. These are technical controls, not a legal sign-off.

## 1. Purposes

| Purpose | Status | Meaning |
|---|---|---|
| `address_save` | ✅ | The customer agrees that this store may keep the addresses they save and offer them at future checkouts **at this store** |
| `cross_store_address_reuse` | ⛔ not available | Pinned off (`AddressFillSettings.cross_store_address_reuse: Literal[False]`, D8). The database CHECK only allows `address_save` |

## 2. Records

`customer_consents` (merchant-scoped, RLS):
- `customer_id`, `store_id`, `purpose`
- `notice_version`: the version of the notice the shopper saw
- `status` (`active` | `revoked`), `granted_at`, `revoked_at`, `revoked_reason` (`customer_revoked` | `superseded`)
- `evidence`: PII-free JSON (channel, notice version)

At most one `active` consent exists per (customer, store, purpose), enforced by a partial unique index.

`address_grants` links an address to a store under a consent (`consent_id`), with `status` active/revoked. At most
one active grant exists per (address, store).

## 3. Lifecycle

| Event | Effect |
|---|---|
| Save address with `consent: {address_save: true, notice_version: <current>}` | Creates the consent if needed, then a grant (address, this store) |
| `POST /consents {purpose: "address_save", notice_version}` | Records consent without saving an address (e.g. a separate checkbox) |
| Notice version bumped (`BSC_ADDRESS_SAVE_NOTICE_VERSION`) | Existing consents stay valid for **existing** grants, so already-saved addresses keep working. **New saves** require the current version (`422 notice_outdated`). When the customer accepts the new version, the old consent becomes `revoked/superseded` and its grants move to the new consent |
| `DELETE /consents/{id}` | Consent `revoked`, its grants revoked, and every address left without an active grant at any store is **erased** (CHECK-enforced wipe; ADDRESS_VAULT_SECURITY §3). Response: `{consent_id, addresses_erased}` |
| `GET /consents` | The customer's consents at this store, newest first (history included) |
| Store disconnect | Trusted sessions end. Consents and grants remain. The customer can still revoke after the store reconnects. Data is erased by revocation or by retention |

Only the consent's own customer, at the store where it was given, can see or revoke it. Anyone else gets `404`.

## 4. What consent never does

- Consent at store A grants nothing at store B, including stores of the same merchant (tested).
- OTP verification alone never selects addresses. It proves control of the phone. Addresses still need a grant.
- No address is created from order history or ERP data (Q5).

## 5. Connector requirements (WOOCOMMERCE_ADDRESS_FILL.md)

- The "save this address" checkbox is **unticked by default** and shows the notice text with its version.
- The notice version comes from the server (`current_notice_version` in the address list), so the connector never
  claims consent to a version the shopper did not see.
- A "forget my saved addresses" link calls `DELETE /consents/{id}`.
