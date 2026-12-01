# Requirements — BigShip Checkout Service

Sources:
1. The project brief (the authoritative scope).
2. The prototype `docs/reference/prototype-bigship-checkout-platform.html`. Its markup and its ~100 KB of rendering script were both reviewed. The two downloaded
   copies (`… Platform.html`, `… Platform (1).html`) are byte-identical.

Where the two disagree, the **brief wins**, and the prototype item is listed in §4 for confirmation.

## 1. Target scope (three products)

| Product code | Name in prototype | Core promise | Paid entitlement gates |
|---|---|---|---|
| `ADDRESS_FILL` | Address Fill (Module 1) | Phone + OTP recognition, trusted sessions, consented saved-address retrieval and autofill, suggestions, manual fallback | OTP login, recognition, SSO, saved-address retrieval, suggestions, inline verification |
| `ADDRESS_INTELLIGENCE` | Address Intelligence (Module 2) | 0–100 quality score with reasons, PIN/city/state consistency, completeness, merchant review queue, correction requests | Scoring API, review workflow, analytics |
| `CX_RISK` | CX Risk (Module 3) | LOW / MEDIUM / HIGH / INSUFFICIENT_DATA with explainable indicators, merchant COD/prepaid policy, override | Evaluation, checkout decision, policies, override |

The only integration is WooCommerce: Classic Checkout **and** Checkout Blocks, with HPOS compatibility.
The prototype treats Shopify, custom sites and mobile SDKs as "Phase 2+" that cannot be purchased.

## 2. Functional requirements extracted from the prototype

### Merchant journey (VaaS, in the prototype's onboarding stepper)
- R-M1: Two entry paths. An existing BigShip merchant logs in and the existing Merchant ID and KYC state carry over ("no duplicate KYC"). A new merchant registers in VaaS.
- R-M2: KYC states shown in the prototype are `Not Started`, `In Progress`, `Verified` and `Action Required`. They are owned by BigShip identity, and this service only reads them.
- R-M3: Onboarding steps: Business profile → Product & plan → Connector → Configure → Verify & test → Go live.
- R-M4: "Verify & test" checklist: account ready, module purchased, connector downloaded, store authorised,
  subscription and entitlement verified, modules configured, test completed. The backend must be able to compute every item;
  `GET /stores/{id}/activation-checklist` is added in `API_CONTRACTS.md`.
- R-M5: A merchant can have multiple stores. Each store can be disconnected, which revokes its credentials.
- R-M6: Sandbox and production environments. Prices are never shown outside VaaS checkout.

### Address Fill
- R-AF1: Flow: phone → OTP *or* an active trusted session → safe recognition → eligibility and consent → eligible
  retrieval → customer selection or edit → populate WooCommerce fields. No eligible match means manual entry.
- R-AF2: Merchant toggles from the prototype's `af` and `feat` config: otp, recognition, trusted sessions, SSO, require consent for cross-store reuse,
  retrieve, select, edit, save-with-consent, autocomplete, suggest across fields, verify, show corrections, require customer
  confirmation, manual fallback.
- R-AF3: Identity settings: OTP resend on/off, OTP length (prototype offers 4 or 6; **6 is the minimum we will
  accept**, see §4), trusted-session duration (prototype offers 7/30/90 days; the brief sets 30 by default and a configurable *maximum*).
- R-AF4: Verification states shown to customers are `Verified`, `Needs Attention` and `Unable to verify`. Corrections are suggested, never applied
  silently. The customer always confirms.
- R-AF5: Session management lets a merchant revoke all trusted sessions for their store.
- R-AF6: "Data isolation: customer identity is centralised, merchant data stays isolated. SSO and address sharing are
  separate permissions."

### Address Intelligence
- R-AI1: Score 0–100 in three buckets: High, Needs attention, Incomplete.
- R-AI2: Reason categories from the prototype: missing flat/house number, PIN–city mismatch, no landmark/locality, incomplete
  street, invalid PIN format.
- R-AI3: Merchant config: `autoFlag` (surface low-quality orders) and `blockIncomplete` (hold before fulfilment; "recommended
  off at launch").
- R-AI4: Review actions are *Confirm address* and *Request improvement*. The customer's entry is never changed silently.
- R-AI5: "Does not guarantee deliverability." This is fixed in the API as `deliverability_guaranteed: false`.

### CX Risk
- R-CX1: Prototype policy options per risk level: `both` (COD and prepaid), `both_incentive` (both, plus a prepaid incentive),
  `verify` (prepaid plus additional verification), `cod_off` (COD restricted). Defaults are low=`both`,
  medium=`both_incentive`, high=`cod_off`.
- R-CX2: A master switch, `codRestrict` ("risk-based COD controls"), must be on before any COD restriction takes effect. When it is off, `cod_off`
  degrades to `both`. The prototype shows this explicitly.
- R-CX3: Example indicators: prior RTO on COD, first-time COD customer, high-value COD order, low address quality,
  multiple recent cancellations.
- R-CX4: New customers are handled neutrally, and the backend computes the decision. If BigShip is unavailable, checkout continues according to the fallback
  policy.
- R-CX5: Review actions are *Apply policy* and *Override*. An override is recorded and needs authorisation.

### Connector
- R-W1: A paid ZIP sold only through VaaS, never the WordPress.org directory. Installed with Upload Plugin, then the merchant
  connects the BigShip account and authorises the store, and BigShip verifies the entitlement.
- R-W2: Classic Checkout and Checkout Blocks are implemented separately in the connector.

## 3. Non-functional requirements

Taken from the brief and expanded in SECURITY_MODEL, DATABASE_DESIGN and GATEWAY_INTEGRATION:
- NFR-1: Checkout calls must never block checkout. They degrade to the normal WooCommerce flow on timeout or error.
- NFR-2: Entitlements are enforced on the backend for every protected call. The connector is never the source of truth.
- NFR-3: PII is never written to logs. Sensitive fields are encrypted at rest with rotatable keys.
- NFR-4: Tenant isolation is enforced in both the application and the database (RLS).
- NFR-5: Latency budgets are **targets, not claims**. They are unverified until Phase 6 benchmarks: p95 < 300 ms for
  `checkout-decision` and address scoring with warm caches, excluding OTP delivery.
- NFR-6: India's DPDP Act 2023 applies to customer personal data. Consent must be purpose-specific, revocable and recorded.
  **Legal review is required** before cross-merchant address sharing or cross-merchant risk signals go live.

## 4. Contradictions and legacy content in the prototype

| # | Prototype says | Conflict | Proposed resolution (needs confirmation) |
|---|---|---|---|
| C1 | Resources page: "the BigShip platform and its **four** modules: Address Fill, Smart COD (soon), Prepaid Offers (soon), Customer Engagement (soon)". The How-it-works step 3 lists the same chips. | The target scope is three modules: Address Fill, Address Intelligence, CX Risk. | Treat as legacy. Smart COD and Prepaid Offers overlap with CX Risk policy actions. Customer Engagement is out of scope. |
| C2 | Seven "NOT COVERED" competitor-benchmark tiles exist in code (Ads, Smart Cart, Returns, AI Popups, …). | Not part of the product. | Ignore. They are internal benchmarking content and must not appear in public APIs or docs. |
| C3 | Onboarding says "Phase 1 offers **Address Fill** for WooCommerce", the footer says "© BigShip Address Fill" and the connector ZIP is named `bigship-address-fill.zip`. Elsewhere all three modules are "LIVE" and purchasable. | Is Phase 1 one product or three? | Build for three (per the brief). Name the connector `bigship-checkout` (slug `bigship-checkout`). **Confirm the product naming.** |
| C4 | Address Fill's "Address Intelligence" trio (autofill, suggestions, verification) uses the same name as the paid Module 2. | Name collision, and it is unclear whether inline verification in Address Fill needs the Module 2 entitlement. | Separate them: Address Fill gets *basic assistance* (format/PIN checks and suggestions) under `ADDRESS_FILL`. Scoring, reasons analytics and the review queue need `ADDRESS_INTELLIGENCE`. **Confirm with product.** |
| C5 | Developers page: JS, Android, iOS, React Native and Flutter SDKs, `pk_`/`sk_` publishable and secret keys, `api.bigship.demo/v1/address/verify`. | Not in Phase 1. The keys conflict with "no manual copying of backend secrets". | Out of scope. The WooCommerce connector uses the OAuth-style connect flow. Merchant-held API keys are deferred to the custom-integration phase. |
| C6 | Dashboard wizard step for WooCommerce: "Enter / connect your BigShip account credentials". | Conflicts with "do not require merchant to copy secret keys". | Replace with the redirect-based connect flow (WOOCOMMERCE_INTEGRATION §3). |
| C7 | Marketing claims "Cross-store address retrieval" and "30-day trusted session — no repeated OTP" across stores. | Browsers block third-party cookies, so a session on store A cannot be silently recognised on store B. There is also a privacy rule that SSO grants no address access. | A trusted session is per (customer, store, device). At a *new* store the customer verifies with OTP once. After that, addresses are shared only through explicit cross-store consent. "SSO" means one BigShip customer identity, not a silent cross-site login. **Confirm product messaging.** |
| C8 | "Anonymous Visitor Identification — recognise eligible returning visitors without requiring them to log in." | Unclear mechanism. Device fingerprinting would need DPDP review and is not compatible with the rule that OTP proves only phone control. | Limit it to the first-party trusted-session cookie on that store. No fingerprinting. **Needs product and legal decision.** |
| C9 | OTP length selectable as 4 or 6 digits. | 4 digits (10⁴) is weak against guessing under attempt limits. | Minimum 6. The option is not exposed. |
| C10 | Trusted session selectable as 7 / 30 / 90 days. | The brief says default 30 and a configurable maximum. | The platform maximum is set by BigShip config (default 30). Merchants may choose ≤ the maximum. 90 is not offered unless BigShip raises the maximum. |
| C11 | Webhook event names `address.verified`, `customer.recognised`, `session.created` with a signature in the body. | The brief's event list differs, and a signature belongs in a header, not the body. | Use the brief's event catalogue. Signatures go in headers (SECURITY_MODEL §6). |
| C12 | Policy option `both_incentive` ("prepaid incentive"). | Who funds the incentive, and what it is (discount or cashback), is undefined. The service can only *recommend*. | The decision returns `recommend_prepaid_incentive: true`. The incentive amount and mechanics are merchant/WooCommerce configuration, which is an open question. |
| C13 | "Hold incomplete addresses" (Address Intelligence `blockIncomplete`). | Holding means changing the WooCommerce order status. That is the connector's action, not the backend's. | The backend returns `suggested_action: hold_for_review`. The connector sets a custom order status only when the merchant enabled the option. |
| C14 | Dashboard KPIs (login %, OTP success, 48.2K orders, …). | Sample data. | Analytics APIs return only computed values, with `null` when there is no data. |
| C15 | Billing screen shows only "Address Fill subscription". | Three products are purchasable. | Show per-product subscriptions. |

## 5. Open questions (blocking for the phase shown)

| # | Question | Owner | Blocks |
|---|---|---|---|
| Q1 | VaaS ↔ this service contract: webhook events for purchase, renewal, cancel and expiry, signing scheme, and a reconciliation API. | VaaS team | Phase 2 (real entitlements; mock until then) |
| Q2 | How the merchant's browser reaches the connect-consent screen. Does VaaS host it, or does this service render it? Token type and header (the existing panel uses `X-Shipment-Authorization: Bearer <Sanctum token>`). | VaaS/identity | Phase 2 |
| Q3 | Mapping between the BigShip `cust_id` / Merchant ID and VaaS accounts, and sub-user permissions for checkout administration. | Identity | Phase 2 |
| Q4 | OTP/SMS provider, DLT template registration (TRAI), sender ID, cost per OTP and who pays. | Ops/Finance | Phase 3 (mock until then) |
| Q5 | Is there any intent to seed the address vault from historical BigShip shipment addresses? **We recommend not doing this** (consent, DPDP). | Product/Legal | Phase 3 |
| Q6 | Is CX Risk history merchant-only or network-wide (other merchants' delivery and RTO outcomes for the same phone)? Network-wide needs a legal basis and customer notice. | Product/Legal | Phase 5 |
| Q7 | BigShip ERP shipment event contract: delivered, RTO and cancelled statuses, identifiers, delivery mechanism. | ERP team | Phase 5 |
| Q8 | PIN directory source and refresh cadence. The existing `Address_Subscription_api` imports the India Post CSV. Should we reuse its data, call its API, or keep a separate copy? | Address team | Phase 4 (**🔒 unresolved production dependency**: no official dataset is bundled; local development and tests use a clearly labelled synthetic fixture that staging and production ignore. See `PIN_DATASET_MANAGEMENT.md`) |
| Q9 | AI provider for ambiguous addresses. The existing service uses Gemini, with the note "addresses leave BigShip infrastructure". DPA status? | Legal/Address team | Phase 4 (**🔒 unresolved**: every external provider is disabled and the Address Intelligence switch is rejected outside local/test; deterministic-only until approved. Requirements checklist in `ADDRESS_INTELLIGENCE.md` §6) |
| Q10 | Plugin release signing key custody (HSM/KMS) and artifact storage (S3 bucket?). | Platform/Security | Phase 2 (local key until then) |
| Q11 | Production KMS (AWS KMS? GCP? Vault?). | Platform/Security | Production readiness |
| Q12 | Usage-quota model per product: per order, per OTP, per score? What happens when a quota is exhausted: hard stop or soft overage? | Product/VaaS | Phase 2 (entitlement schema supports both) |
| Q13 | Data retention periods for OTP logs, events, assessments and audit logs. | Legal | Phase 6 |

## 6. External dependencies

| Dependency | Status | Adapter in this repo |
|---|---|---|
| BigShip identity (Sanctum `GET /api/get-user-profile`, `/api/sub-users/my-permissions`) | The contract is known from `Address_Subscription_api` and still needs confirming for VaaS | `integrations/bigship_vaas` (mock first) |
| VaaS subscriptions and entitlements | No contract | `integrations/bigship_vaas` (mock) |
| BigShip ERP shipment events | No contract | `integrations/bigship_erp` (mock) |
| OTP/SMS provider | Not selected | `integrations/otp_provider` (mock that never logs codes) |
| Address verification (`Address_Subscription_api`, PIN directory) | Exists; integration contract not agreed | `integrations/address_provider` |
| KMS | Not selected | `core/encryption.KmsKeyProvider` (adapter over an injected client) |
| Object storage for plugin ZIPs | Not selected | Local filesystem adapter (Phase 2) |
| Kong gateway | Exists; not modified | Docs only (`GATEWAY_INTEGRATION.md`) |

## 7. Register update (Phase 2, 2026-11-26)

### Contradictions resolved by approved technical decisions (ARCHITECTURE §11)
| # | Resolution |
|---|---|
| C1, C2, C5, C15 | Legacy modules, competitor tiles, SDKs and `pk_`/`sk_` keys are out of scope (D1, D2). Billing shows per-product subscriptions (the entitlements API reports each product) |
| C3 | Three products. Connector slug is `bigship-checkout`. *Product naming still needs product sign-off* |
| C4 | Basic assistance is part of Address Fill; Address Intelligence is separate (D3) |
| C6 | Replaced by the redirect connect flow. No credentials are typed into WordPress |
| C7 | OTP at each new store; future SSO via a first-party redirect (D7). *Marketing copy still needs product sign-off* |
| C9 | Minimum 6 digits (D5) |
| C10 | Platform maximum 30 days, merchant ≤ maximum (D6; validated on config PATCH) |
| C8, C11, C12, C13, C14 | Unchanged: designed but not yet implemented (Phases 3–6) |

### Open questions: status
Q1–Q13 all remain **open**. Phase 2 runs against mocks for Q1–Q3 (VaaS identity and subscriptions). The proposed
contracts the mocks implement are in API_CONTRACTS §2 (VaaS webhook envelope) and `integrations/bigship_vaas`.
Q6 is answered for now by D8: cross-merchant history stays disabled pending legal and security approval.

### New items discovered in Phase 2
| # | Item | Owner | Blocks |
|---|---|---|---|
| N1 | The current WooCommerce (11.3.1) requires WordPress ≥ 7.0. Phase 2 was verified on WP 7.1.5 / WC 11.3.1 / PHP 8.2 only. Older stacks the plugin header still allows (WP 6.2+, WC 8.0+) are **not tested** | Platform | Release |
| N2 | The heartbeat relies on WP-Cron, which needs site traffic. Low-traffic stores will look "stale". Recommend documenting a real cron for merchants | Product | — |
| N3 | The connector must serialise refresh (implemented with a DB lock), because the backend treats concurrent refresh as reuse and revokes. Merchants on multi-server WordPress with separate databases are unsupported | Platform | — |
| N4 | Mock VaaS consent defaults to merchant `DEMO001`. Real VaaS must bind the logged-in merchant, never a typed reference | VaaS | Q2 |
| N5 | Production release signing key custody (HSM/KMS) | Security | Q10 |
| N6 | Release `production_ready` is never set automatically. A human release process (approval, staged rollout) is needed | Product/Platform | Release |

## 8. Register update (Phase 3, 2026-11-30)

| # | Item | Owner | Blocks |
|---|---|---|---|
| Q5 | Answered for Phase 3 by design: nothing is imported from historical shipment or order addresses. The vault holds only customer-saved, consented addresses | Product/Legal (confirm) | — |
| N7 | `Address_Subscription_api` has no PIN-lookup endpoint. Its `/api/v1/address/verify` needs a seller's BigShip token (no service credential exists) and forwards address text to Gemini, Ola Maps and Photon. Reuse needs (a) a service-to-service credential, (b) a rules-only or no-external-AI mode or a DPA (Q9), and ideally (c) a cheap PIN-lookup endpoint | Address team / Legal | Provider-backed assistance (adapter built, disabled) |
| N8 | Notice text for `address_save` consent (version `2026-11-v1`) needs legal wording | Legal | Production |
| N9 | Customer-initiated "delete my data" across all stores of a merchant (DPDP erasure request) is not exposed yet; per-address delete and consent revocation exist | Product/Legal | Production |
