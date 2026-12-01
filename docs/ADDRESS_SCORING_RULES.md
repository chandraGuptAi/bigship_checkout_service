# Address scoring rules (rule set 1.0.0)

Rule sets are versioned and immutable once released (`address_scoring_rules`, read-only reference data seeded by migration `0007`;
`BSC_ADDRESS_SCORING_RULE_VERSION` selects the version and is validated at startup). Every assessment stores the version it used.
A change needs a new version, never an edit.

> **The weights are proposals, not a calibrated model.** There is no delivery-outcome data yet. The score estimates *address
> completeness and internal consistency*. It is not a delivery probability, and a high score does not guarantee delivery.

## Dimensions and weights

| Dimension | Weight | Evidence |
|---|---|---|
| `pin` | 20 | PIN format, and presence in the postal reference |
| `city_state` | 20 | State known; city and state against **every** post office of the PIN (one PIN, many offices); PIN zone vs state |
| `house` | 20 | Flat/house/plot or building identified; rural addresses may use village + post office/landmark instead |
| `street_locality` | 20 | Street/road and locality, or a locality the reference lists for the PIN |
| `context` | 10 | Landmark (optional: not required when house and street/locality are complete) |
| `format` | 10 | Placeholder text, very short lines, a different PIN inside the address, city placeholders |

Per dimension: `PASS` earns the full weight, `PARTIAL` earns 50 %, `FAIL` and `MISSING` earn 0. `NOT_APPLICABLE` and `UNAVAILABLE`
(no usable reference evidence) are **removed from the denominator**: missing reference data lowers confidence, never the score.

`score = round(100 * earned / applicable_weight)`. If the applicable weight is below 50 the result is `UNABLE_TO_ASSESS` with no score.

## Categories

| Category | Rule |
|---|---|
| `HIGH_QUALITY` | score >= 80, no confirmed critical inconsistency, nothing required missing |
| `NEEDS_ATTENTION` | score 50-79, or a confirmed critical inconsistency (score capped at 59) |
| `INCOMPLETE` | a required field (PIN, city/state, address line) is missing, or score < 50 |
| `UNABLE_TO_ASSESS` | non-Indian address, or too little applicable evidence |

Recommended action: `NONE`, `REVIEW`, `REQUEST_IMPROVEMENT`, `MANUAL_CHECK` respectively.

## Separate signals

* **Completeness** (0-1): share of PIN, city, state, address line, house/building and street/locality that are present.
* **Consistency**: `INCONSISTENT` (critical inconsistency or a failed city/state check), `CONSISTENT` (found PIN and passing city/state),
  else `UNVERIFIED`.
* **Evidence confidence**: `HIGH` only with an *official* dataset and no unavailable dimension; `MEDIUM` with an available dataset
  (including the synthetic fixture); `LOW` when the reference is unavailable. External provider evidence is shown but does not change any of these in 1.0.0.

## Evidence states

`VALID`, `INVALID`, `MISSING_INFORMATION`, `AMBIGUOUS`, `REFERENCE_UNAVAILABLE`, `UNSUPPORTED_COUNTRY`, `PROVIDER_FAILURE`, `NOT_APPLICABLE`.
Only `VALID` and `INVALID` are confirmations. Severities: `INFO`, `WARNING`, `CRITICAL`; only a `CRITICAL` + `INVALID` check is a
"confirmed critical inconsistency" (for example `PIN_FORMAT_INVALID`, `PIN_STATE_MISMATCH`, `PLACEHOLDER_TEXT`).

Reason messages are fixed text per code and never contain the customer's input.

## Suggestions

A suggestion is a field, the current value, the suggested value, a reason, an evidence source (`normalisation` or the postal reference)
and a confidence. They are produced only from evidence (standard state name, PIN whitespace, a city spelling close to a recorded
post-office/district name). With no evidence the list is empty; nothing is invented. Every suggestion has
`requires_customer_confirmation: true`: the connector applies one only when the shopper clicks it.

## Changing the rules

1. Add a new `RuleSet` in `rules.py` and a new migration seeding it into `address_scoring_rules` (never edit `1.0.0`).
2. Add tests with fixed expected scores. 3. Set `BSC_ADDRESS_SCORING_RULE_VERSION` per environment. Existing assessments keep their
version, and the order screen marks an assessment "stale" when its rule or dataset version is no longer current.
