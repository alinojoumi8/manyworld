# World OS research bundles

`research.export_bundle.export_bundle` writes a content-addressed Parquet bundle.
The selected hash contract defines authoritative, derived and excluded storage.
Authoritative and derived tables are exported; explicitly excluded tables and
operational columns retain their existing treatment.

| Recorded engine semantics | Default canonical hash | Default export contract |
|---|---|---|
| 1-8 | v1 | v1 |
| 9-14 | v2 | v1, preserving the existing export format |
| 15-16 | v3 | v3 |
| 17 | v4 | v4 |
| 18 | v5 | v5 |
| 19 | v6 | v6 |
| 20 | v7 | v7 |
| 21, unregistered draft fixtures only | v8 | v8 |
| 22, prospective funded education | v12 | v12 |

An explicit `contract_path` can select the compatible v2 contract for an earlier
world. Semantics 15 and later require their own contract; downgrades are rejected.
Unknown tables/columns and populated household, time, estate or population or education journals
hidden behind an older contract
also cause rejection. The v1-v7 contract files remain unchanged.

The v8 label requires the maintained contract definitions. Modified classifications,
column exclusions, JSON treatment or privacy rules are rejected under that label.

The v8 contract includes residence history, the resident census, movements,
adult assents, commitment endings, the declared schedule and its input receipts.
These are authoritative records, including their structured JSON and event links.
Population Parquet retains simulated person IDs, household/care terms and request
identifiers for research audit. The existing default privacy profile redacts
private communication bodies, message-derived memory text and model payloads,
and pseudonymizes the specific communication columns listed in the contract.

Exporting v8 does not register schema 26 or enable Semantics 21 in normal runs.
See the [population evidence and admission boundary](../docs/plans/2026-09-09-open-population-boundary.md#population-research-exports).

Semantics 23 requires the exact maintained v13 classifications, including the eight physical production, supplier and capital journals. Arbitrary purchase and installation request keys are redacted; earlier hash contracts omit the additive schema-32 receipt and require empty production journals.

Semantics 24 requires maintained v14 classifications, including material terms, consumed deliveries, housing rent days and immutable evening settlement snapshots. Earlier contracts omit the schema-33 receipt and require empty housing journals. V14 redacts private evening member snapshots and rental settlement account and transaction links in the housing journals, and pseudonymizes renter/recipient/household identifiers in the rent journal. Other exported tables can retain corresponding action-result transaction identifiers and ledger/account links; the bundle is not a public anonymized dataset.

Semantics 22 requires the exact maintained v12 classifications. It covers the
eleven school, curriculum, enrollment, time, teaching, attendance, credential and
job-requirement journals, including the existing position, urban and constitutional
extensions. Earlier contract files and their historical hashes are unchanged.
Education research bundles contain simulated person/payer and account references
for reconciliation. Handle these as private research artifacts; public city
projections instead expose aggregate school statistics and adult-origin study.

The exporter bounds row batches, record size, DuckDB memory, disk work and elapsed
time through `ExportLimits`. It reads Parquet back against a single source
snapshot before publishing `manifest.json` last. The manifest binds canonical
hashes, file hashes, schema, row counts and privacy counts. Resource statistics
do not affect bundle identity. Use a closed immutable source when exporting a
completed research artifact:

```python
from contextlib import closing
from engine.store import open_read_only_connection
from research.export_bundle import export_bundle, validate_bundle

with closing(open_read_only_connection(source_path, require_closed=True)) as source:
    bundle = export_bundle(source, output_root)
    receipt = validate_bundle(bundle, database=source)
```

`validate_bundle(bundle)` checks archive consistency. Supplying `database=source`
also verifies canonical identity and each transformed source row; a rewritten
archive with recomputed checksums cannot pass that comparison.

Example DuckDB query for a population bundle:

```sql
SELECT tick, closing_residents, known_living_outside, total_known_living,
       departures, returns, resident_deaths
FROM read_parquet('bundle-*/population_resident_census.parquet')
ORDER BY tick;
```

### W5 closed-world cohort reconciliation (Semantics 15–20)

Use `research.cohort_report.cohort_report` to reconstruct a selected committed
day from the exported person origins, household membership and guardianship
intervals. It independently checks permanent person identity and birth
provenance against the exported agent records, the census counts, preceding closing
population, unique living membership and eligible same-household guardians.
An invalid or partial boundary is refused even if its archive hashes are valid.

```python
from contextlib import closing
from engine.store import open_read_only_connection
from research.cohort_report import cohort_report

with closing(open_read_only_connection(source_path, require_closed=True)) as source:
    report = cohort_report(bundle, tick=2, database=source)
```

The versioned readout (`w5-cohort-report-v1`) binds the bundle hash and tick,
includes the reconciled census, and groups living people by origin, simulated
birth-year index (`floor(birth_tick/365)`, relative to day zero), and age band
(`under_6`, `6_to_17`, `18_plus`). A birth-year index for a genesis person is
based on its declared synthetic age basis, not a birth observed in the run.
Unassigned minors are counted separately; legacy dependent estimates are not
invented as people. Age bands do not establish schooling, employment or actual
retirement status. The report contains aggregate counts, not personal IDs;
the underlying bundle remains private research data.

Without `database=source` the result checks the archive and its internal cohort
relationships only and sets `source_validated` to false. No simulation rule,
stored database, Parquet layout or existing hash contract is changed. This is
a selected-boundary verification, not a full-horizon campaign or empirical
validation. The separate open-population draft and pre-household semantics are
outside its scope.
