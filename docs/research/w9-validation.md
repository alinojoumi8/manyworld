# W9 held-out, demographic-horizon and scale validation (in progress)

Jira: [MW-35](https://alinojoumi8.atlassian.net/browse/MW-35).
This is a preparation and exploratory-pilot package, not a completed W9
acceptance. Its initial runtime is the verified MW-31 squash
`317dcdc10ea6be51f5ca2f1e1a06a260bb2cde70`. MW-34's live Jev evaluation
remains an independent blocked prerequisite.

## Three different claims

1. **Operations:** actual completed days, preserved attempts, reconciliation,
   provider use, restart/replay, resource and export receipts.
2. **Model behavior:** distributions and sensitivity across independent worlds,
   including absent responses, failed fits, and missing cohorts.
3. **Empirical fitness:** held-out observations under matched population,
   institutions, frequency and measurement definitions, with uncertainty.
   Initial calibration distributions and scripted results are not validation.

### Frozen independent employment reference

The new [2022 ACS reference](../../research/data/acs-employment-2022-w9-holdout.json)
uses the U.S. Census Bureau's [2022 ACS 1-year B23001 table](https://api.census.gov/data/2022/acs/acs1/groups/B23001.html).
It is not loaded by the engine, included in the calibration manifest,
used to initialize people, or used to tune policies. The definitions, ages,
pilot seeds, treatments and planning precision were declared before the
fresh pilot; the ACS values were extracted afterwards.

| Age band | Civilian population | Civilian employed | Share |
| --- | ---: | ---: | ---: |
| 25–54 | 128,890,596 | 103,424,856 | 80.2424% |
| 55–64 | 42,118,741 | 27,174,816 | 64.5195% |

The transform selects the national row and sums both published sex categories
across the declared age cells. Denominator is total population minus Armed
Forces. Published cell 90% margins of error are retained. The joint ratio MOE
is not estimated by treating related cells as independent. This is an annual
survey reference; the small synthetic world has neither a representative U.S.
population nor matching institutions or employment measurement period.
The comparison is descriptive, not a pass/fail empirical test.

Reproduce from the two original public files (both SHA-256 pinned in the
snapshot and transform). No key is needed for the Census summary-file data:

```bash
curl -fL https://www2.census.gov/programs-surveys/acs/summary_file/2022/table-based-SF/data/1YRData/acsdt1y2022-b23001.dat -o B23001.dat
curl -fL https://api.census.gov/data/2022/acs/acs1/groups/B23001.json -o B23001-metadata.json
python -m research.w9_validation --summary-file B23001.dat \
    --metadata B23001-metadata.json --output NEW_REFERENCE.json
cmp NEW_REFERENCE.json research/data/acs-employment-2022-w9-holdout.json
```

A changed source digest fails closed; it is a new vintage, not a silent
replacement of the reference. Additional matched holdouts (e.g. business
entry/exit and cohort mobility) require separate definitions and pinning,
not reuse of SUSB or SCF initialization inputs.

## Small native-policy pilot

The declared pilot is five world-seed pairs (4101–4105), 14 daily ticks,
14 sampled residents plus institutions, Semantics 26. Each pair shares
verified genesis and both initial random states. The treatment changes
only which scripted citizen rule path is selected, legacy rule versus
utility-v2. The primary modeled moment is active employment or an operating
firm operator among living citizen-kind people aged 25–54, divided by all
living citizens in that age band; ages 55–64 is exploratory. An empty
cohort is missing, not zero. This is not the engine's unemployment metric.

Actual first pilot at the pinned main commit:

- 10/10 worlds completed all 14 days, five matched genesis pairs.
- 3,102 scripted calls, zero paid cost, all terminal ledger and production
  invariants and SQLite checks passed.
- Primary shares in both arms: 0.9, 1.0, 0.9, 1.0, 1.0; mean 0.96.
  All five paired differences were zero. One older cohort was empty.
- Physical production was zero in all ten worlds (a negative behavior
  finding, not a successful integrated-economy claim).
- Summed measured world wall time 22.67 s; median sampled day 89.71 ms;
  max daily parent-process RSS sample 94,908,416 bytes; closed sources
  106,602,496 bytes. These are small-run observations, not aggregate peak
  memory or 1,000-resident/multi-decade forecasts.
- Replaying those worlds was not part of this variance pilot.

The packaged short-pilot reproduction completed the same 10 assignments with
identical outcome values, provider count and zero production. An independent
read of the fresh receipts showed differing actual action counts in every
matched pair, so the policy ablation did change recorded choices even though
the primary outcome did not respond. The repetition is not a new seed sample.

A separately registered **90-day pilot** used disjoint seeds 4201–4205 and
the same small profile and treatment, without pooling different horizons.
All 10 worlds completed; five common-genesis matches, 19,220 scripted calls
and zero paid cost. Primary age25–54 shares in both arms were 0.9, 1.0, 1.0,
1.0, 0.83333 (mean 0.94667; SD 0.07674), with all paired differences zero.
Older age55–64 was missing in one pair; all five action-count profiles differed.
Physical production still remained zero. Sum of measured world wall times
140.33 s, median daily time 102.94 ms, maximum sampled parent RSS
140,099,584 bytes and total closed source bytes 512,794,624. These are
negative/sizing/runtime results, not a general production or labor forecast.
Use `python -m research.w9_pilot --preset longer --output NEW_EMPTY_PATH`
to reproduce this fixed 90-day pilot. The earlier code source proof and
new readback are retained in the local evidence directory.

The initial prototype and all ten source databases and receipts remain
under `/home/ali/mw35-w9-317dcdc-20261207/` locally; the source/study
hashes are retained. The packaged runner allows a separately named fresh
reproduction of the same pilot, not independent evidence with new seeds:

```bash
python -m research.w9_pilot --output NEW_EMPTY_PATH
```

No stored simulation input is read. The runner rejects non-scripted routes
before physical completion, uses exclusive output paths and preserves each
failed attempt. It records a plan, resolved configurations, closed sources,
receipt hashes and summary. Small five-seed pilot evidence is not a
confirmatory design or a replacement for model/prompt sensitivity.

## Precision and power planning

The pilot unit is a world/seed pair, never each day or person. Before observing
the pilot results, the primary target was a two-sided 95% half-width of 0.05
and paired sensitivity to a 0.10 difference with 80% power. The transparent
normal approximation uses max of precision and power sizes, 1.5 pilot-SD
inflation and floor 30 independent eligible units. For a single proportion
the support is [0,1]; for paired differences it is [-1,1]. The formula is
implemented in `research.w9_validation.pilot_sample_size`.

The observed per-arm pilot SD is 0.05477, so 30 units is a provisional
same-small-design mean planning count. All observed paired differences were
zero; they do not identify a finite effect variance. Final paired sample size
is **not frozen**. Worst-case bounded-variance normal sensitivity gives
385 independent worlds for a mean and 1,537 paired worlds for the paired
precision/power target; these are planning sensitivities, not guaranteed
confidence intervals. The disjoint 90-day pilot also left the paired variance at zero despite
different action counts, so the paired size remains unidentified. A
larger-population variance and mechanism-treatment pilot with matched
definitions is required before a confirmatory design freeze; do not
pool the two horizons.
The existing research protocol refuses confirmatory execution until a
supported design exists. Do not change thresholds after seeing outcomes.

## Remaining campaign work and safeguards

- Fresh medium-scale variance/runtime and policy-sensitivity pilot
  with native behavior and a separately declared mechanism treatment; then
  precision/power freeze matched to final design, not the short pilot.
- Offline 20–40 year cohorts (7,300–14,600 daily ticks). Preserve original
  censored day-11,356 run; do not rerun saved artifacts without direct
  authorization. Freeze exact profiles, horizons, disk/runtime/retention
  limits, provider cap, replay/export evidence and stop rules first.
- Measure actual 100/300/1,000 residents at fixed declared mechanism settings:
  hardware, core/periphery assignment, events, queries, per-day and model
  time, aggregate runtime RSS, bytes/agent-day, checkpoint and replay/export
  cost. Prior 308-total-agent scale attempts are not 1,000-agent evidence.
  Profile exhausted supplier-lot and retained education relationship scans
  before optimizing; preserve complete historic reconciliation.
- Explicitly track negative outcomes and live prompt/model evidence; external
  model/provider and deployment stages remain separately authorized.

The previous formal 1,000-tick scale attempts retain their failures, including
the 5-second checkpoint p95 and economic outcome failures. The existing
large-run swap <80% guard is not waived. On 2026-12-07 preflight, this machine
reported 100% swap with 79.25 GB available RAM. Formal long/scale campaign
launch remains blocked; never relabel a guard stop as successful execution.
No swap refresh, saved-run verifier, paid call or deployment was performed
for this new MW-35 slice.
