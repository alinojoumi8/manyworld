# Semantics 24: housing and physical construction

Semantics 24 (schema 33, hash-contract-v14) extends the existing urban city
construction-economy lifecycle, permit clerk and project escrow. It does not
rewrite a run recorded under Semantics 1–23. The older independent SimCity
commercial parcel/workplace contract remains a historical benchmark, not a
material-backed claim.

## Project and payment contract

1. Propose a project through `propose_construction`. The existing exclusive
   regional site key and owner/type rules still apply.
2. The authorized controller fixes the physical material contract before
   applying for the existing construction permit:

   ```json
   {"type":"specify_construction_materials","project_id":1,"product_key":"materials_good","units_per_work":2,"daily_rent_cents":300,"dedupe_key":"terms-0001"}
   ```

   Omit `daily_rent_cents` for a non-rental project. Only an agent-owned
   private home with a living sole original owner may be offered for rent.
   Workplaces and public facilities cannot carry rental terms.
3. Apply, receive permit approval and contribute the project funding through
   the existing commands. Work starts only after full funding.
4. Perform construction work with a registered local supplier and the exact
   current unit-price times the physical quantity. For example:

   ```json
   {"type":"perform_construction_work","project_id":1,"work_units":2,"wage_cents":500,"supplier_firm_id":1,"procurement_cents":3196,"dedupe_key":"work-0001"}
   ```

   The example assumes four units at 799 cents each. Wages and procurement are
   paid from escrow in the same savepoint as delivered construction time,
   supplier stock decrement, consumed-material receipt and work contribution.
   A missing/wrong supplier, stale quote, stockout, excessive work, insufficient
   budget or nonlocal worker cannot create work, wages, materials or a place.
5. Completion creates the actual operational place at the approved project
   coordinates, and refunds unused escrow by the existing contribution rules.
   Cancellation refunds the remaining escrow; previously consumed materials
   remain consumed. School-shaped public facilities are **not** schools unless
   the separate W6 institutional school contract is satisfied.

## Rental and occupancy

A completed rental offer represents **one household-day**, not a measured
floor area, person capacity or market value. A living local adult household
member can choose to fund that day from their own checking account, with no
automatic renewal, debt, or charge to other members:

```json
{"type":"rent_construction_home","project_id":1,"quoted_rent_cents":300,"dedupe_key":"rent-0001"}
```

In Participant Mode, a living sole original owner specifying a private home
can leave the daily-rent field blank for owner occupancy, or enter a positive
whole-cent rental quote. The prepared material terms and project identity remain
fixed to the catalog offer.

Only one booking per project, household and payer each day can settle. The
recorded sole original owner receives the rent via balanced ledger transfer.
Owner households cannot rent their own offered home. If title becomes shared
or passes into estate custody, new bookings refuse; no automatic heir consent,
rent distribution, or conversion of a rental-designated home to owner occupancy
is inferred. Routine evening residence refreshes to the
paid home before EVENING conversation planning, then settles at FINALIZE after
household reconciliation for that day only; already delivered morning, work
and travel presence are not rewritten. Unbooked households use existing
residential district anchors;
those anchors do not become market-priced dwellings. Paid and actually
occupied homes remain distinct if membership changes after booking.

This does not introduce an eviction policy, market-clearing rent, housing
quality, transport or time savings. Daily travel and labor time remain the
same contract.

## Observer and scientific evidence

The City List shows a keyboard-accessible, historical regional rental supply
table: completed rental homes, paid days, actual evening occupancy, unbooked
homes and settled rent in explicit currency cents. The authorized project
inspector shows physical units required/consumed, supplier payment and the
quoted rent. Private peripheral projects retain regional aggregation; public map presence
omits peripheral tenants’ exact named rental-home locations.
The new rental supply totals do not contain tenant, household, account or
transaction identifiers. Actor decision contexts offer only feasible local
quotes, and public decision receipts omit private terms and payment references.
The authorized participant receives their own action results.

`construction_material_terms`, `construction_material_deliveries` and
`housing_rent_days` plus `housing_rent_settlements` are additive immutable journals. The engine reconciles
work, funding/refund receipts, supplier payments, finished inventory, escrow,
place creation and paid occupancy. The immutable evening settlement freezes eligible local members and their effective presence so a later move cannot change a historical audit. V14 exports classify all four journals;
older hash contracts accept only empty extensions and omit the schema-33
receipt. Research exports are pseudonymous/partially redacted, not anonymous
public data.

## Provider-free paired acceptance

```bash
python -m pytest -q tests/test_housing_contract.py tests/test_semantics24_housing.py
python -m research.housing_construction_experiment --output reports/out/new-housing-study
```

The rehearsal uses one synthetic seed and the same four declared local
households. Control funds one home; treatment funds two. Both demand two
household bookings on each of two days at the same fixed rent. The test
requires completion and material payments, observed booked/unmet demand,
ledger and production reconciliation, interruption/resume before work and after rent EXECUTION before evening settlement,
exact provider-free replay, unchanged source SHA-256 and validated v14
exports. It is an allocation comparison under fixed terms, not an empirical
rent elasticity, full disposable income, or welfare estimate.
