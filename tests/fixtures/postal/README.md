# Synthetic PIN directory fixture: NOT postal reference data

`synthetic_pin_directory.csv` uses the column layout of the data.gov.in "All India Pincode Directory" so the
importer can be tested end to end. **Every row is synthetic.**

- Post-office names are invented. The circle, region and division columns all read `Fixture …`.
- PIN → district/state pairs were chosen to be plausible for tests only. They are not verified against India Post
  and must not be used for real validation.
- One PIN (`400050`) has three offices, and one row is a deliberate duplicate. `700091` lists two districts. Together
  they exercise multi-office, duplicate and ambiguous-district handling.

Imports must use `kind=synthetic_fixture`. The service then reports `production_reference_available: false` and
caps evidence confidence, so results computed from this file are never presented as production validation.
See `docs/PIN_DATASET_MANAGEMENT.md` for the official-dataset procedure.
