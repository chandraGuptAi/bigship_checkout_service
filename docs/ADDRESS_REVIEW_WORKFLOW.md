# Address review workflow (Phase 4F)

A review is a merchant's record of looking at one order address that was not `HIGH_QUALITY`. It is advisory: no step changes a
WooCommerce order or a saved customer address, and none sends a message.

## States and transitions

```
PENDING_REVIEW --confirm--> CONFIRMED --resolve--> RESOLVED
PENDING_REVIEW --request_improvement--> IMPROVEMENT_REQUESTED --record_correction--> CORRECTED --resolve--> RESOLVED
any open state --cancel--> CANCELLED          any open state --override--> RESOLVED (reason, owner/admin only)
```

| From | Allowed actions |
|---|---|
| `PENDING_REVIEW` | `confirm`, `request_improvement`, `record_correction`, `reassess`, `cancel`, `override` |
| `CONFIRMED` | `resolve`, `request_improvement`, `record_correction`, `reassess`, `cancel`, `override` |
| `IMPROVEMENT_REQUESTED` | `confirm`, `record_correction`, `reassess`, `cancel`, `override` |
| `CORRECTED` | `confirm`, `resolve`, `request_improvement`, `reassess`, `cancel`, `override` |
| `RESOLVED`, `CANCELLED` | none (terminal) |

`close` is accepted as an alias of `resolve`. `reassess` re-runs the stored address against the current dataset and rules and keeps the state.

## Action semantics

* **request_improvement** records that the merchant wants more detail. The history row has `notification_status = "not_sent"`
  because no SMS, e-mail or WhatsApp integration exists. The UI says so; nothing claims delivery.
* **record_correction** needs `corrected_address` and `customer_confirmed: true` (the merchant attests the customer confirmed it).
  The corrected address is assessed as a new assessment linked to the previous one (`supersedes_id`); the order is not edited by BigShip.
* **override** closes the review as `RESOLVED` with a mandatory reason (>= 10 characters). Only a merchant user with role `owner` or `admin` may do
  it; a store connector credential and `staff` users get `403 role_required`.
* **reassess** and **record_correction** need a retained snapshot (or a supplied address). After the retention purge, `reassess` fails
  with `409 snapshot_purged`.

## Guarantees

| Property | How |
|---|---|
| Valid transitions only | `TRANSITIONS` table; otherwise `409 invalid_state_transition` |
| Concurrent updates | The review row is locked (`SELECT ... FOR UPDATE`) and carries a `version`. `If-Match: W/"rv-<n>"` or `expected_version` gives `412` when stale. Two simultaneous actions: one wins, the other gets `412` |
| Idempotent actions | `Idempotency-Key` per action. Same key and parameters returns the stored result (`replayed: true`) with no second transition; same key with other parameters is `409 idempotency_key_reused` |
| One open review per order | Partial unique index on `(store_id, order_ref)` for open states; re-sending an order event reuses it |
| History | `address_review_actions` is append-only (DB trigger). Fields: action, from/to state, actor type and reference, encrypted note, new assessment, notification status, correction source |
| Audit | One PII-free audit record per transition (`address_review.<action>`), written in the same transaction |
| Privacy | Notes are envelope-encrypted and bound to their row; audit metadata carries states and ids only |
| Tenant isolation | Forced RLS; the store must belong to the merchant (trigger); other tenants get `404` |

## When a review is opened

On `POST /address-intelligence/orders/assess` when the assessment is not `HIGH_QUALITY` and the merchant has `flag_low_quality_addresses` on
(default). Re-assessing the same order address replays the assessment and reuses the review.

## WooCommerce order screen

The BigShip panel offers the actions allowed for the current state. Requests need the `edit_shop_orders` capability and a per-action nonce,
send the review version (`If-Match`) and an idempotency key, and the note names the WordPress user id. Owner/admin-only `override` is available
through the API with a BigShip merchant credential, not from the order screen.
