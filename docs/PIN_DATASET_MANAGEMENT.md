# PIN dataset management (Phase 4B)

The PIN directory is **public reference data** shared by all tenants (no `merchant_id`). Tenants can read it; only the named
maintenance bypass (`system_context`) can write, so request code can never alter it.

**Q8 (unresolved production dependency): no official India Post dataset is bundled or approved.** Obtain a licence-checked
copy (for example data.gov.in "All India Pincode Directory", Government Open Data License - India), review the licence for this
use, and import it with `--kind official`. Until then production reports the reference as unavailable.

## Datasets and lifecycle

`postal_datasets` rows have a unique `version`, a `kind` (`official` | `synthetic_fixture`), a `status`
(`staged` -> `active` -> `retired`, or `failed`), the file's SHA-256 (unique: the same file cannot be imported twice), record and
PIN counts, the rejected-row count, source, licence and effective date. At most one dataset is `active` (partial unique index).
`postal_records` holds one row per post office, so one PIN maps to many records and is **never** assumed to be one city.

| Step | Command | Notes |
|---|---|---|
| Import (staged) | `python -m scripts.postal_dataset import FILE --version V --kind official --source "..." --license "..."` | Both published layouts, case-insensitive aliases; required-column check; per-row validation (6 digits, not starting with 0, non-empty office/district/state, lengths); duplicates merged; > 5 % rejected rows marks it `failed` (configurable `max_reject_ratio`). Prints counts only |
| Activate | `python -m scripts.postal_dataset activate V` | Atomic: previous active -> retired in the same transaction. A `failed` dataset cannot be activated |
| Roll back | `python -m scripts.postal_dataset rollback` | Re-activates the most recently retired dataset |
| Health | `python -m scripts.postal_dataset health` | Includes `production_reference_available` (true only for an active `official` dataset) |

Lookups are indexed on `(dataset_id, pincode)` with a bounded in-process cache keyed by the active dataset id; the active dataset
is re-read at most every 30 s, so another API instance sees an activation within 30 s.

## Evidence rules

* No active dataset -> `REFERENCE_UNAVAILABLE` and the PIN dimension is **excluded from the score's denominator**. The customer is never
  told the PIN is invalid.
* A well-formed PIN missing from an available dataset -> `AMBIGUOUS` ("may be new or the reference incomplete"), never `INVALID`.
* Only a malformed PIN (not 6 digits / leading 0), or a state contradicting a *found* PIN, is a confirmed failure.
* In staging and production a `synthetic_fixture` dataset is **ignored** by assessments (reported unavailable), even if someone
  activates it. Locally and in tests it is used and every response says `reference_is_test_data: true`.

## Synthetic fixture

`tests/fixtures/postal/synthetic_pin_directory.csv` (see its README) is invented data with "Fixture" office names, several offices
per PIN and a duplicate row. It is imported by tests and may be imported locally with `--kind synthetic_fixture`. It must never be
imported as `official`.

## Operations checklist for the official dataset (when Q8 is resolved)

1. Confirm the licence and the attribution it requires; record `--source`, `--source-url`, `--license`, `--effective-date`.
2. Import into staging, read the report (rejected count by reason), compare PIN and record counts with the previous version.
3. Activate in staging, run the Address Intelligence tests and a sample of known addresses, then activate in production.
4. Keep the previous version for `rollback`. Schedule a refresh (India Post updates the directory regularly).
