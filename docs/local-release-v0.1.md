# Manyworld Local Release Guide (`v0.1.0`)

This guide defines the **local simulator `v0.1.0` profile**. It is explicitly
scoped to local execution — zero API keys by default, with an optional live-LLM
overlay — and is separate from the 16-gate hosted `production-v1` deployment
checklist in [release-readiness-go-no-go.md](release-readiness-go-no-go.md).

## 3-minute local quickstart (zero API keys)

Requires **Python 3.11 or 3.12**. The production dashboard is bundled in
`server/static/`, so Node.js is not required to run the simulator.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r requirements.lock
python run.py --config runs/flagship-unsealing.yaml --serve
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000).

## What happens in the flagship scenario

`runs/flagship-unsealing.yaml` runs 60 citizens (57 residents + 3 permit clerks)
on **Semantics 20** with four deterministic systems interacting together:

1. **Interactive 3D Civic City:** Citizens travel between workplaces, markets,
   banks, and civic permit offices; permitted founders can construct workplaces
   on commercial parcels.
2. **The Unsealing Vault (3-day disclosure lag):** Citizens send private
   backchannel messages every two days (`communications.autonomous_scripted_enabled: true`).
   During live play, those messages remain sealed (`404` for ordinary observers,
   with only aggregate sealed counts shown in the Vault status pill). Three days
   after creation (and once delivered), each message unlocks as a
   `public_unsealing` dossier inside **Conversations & news → The Unsealing Vault**
   paired with its **Causal Receipt** chain linking directly into the
   **Evidence** causal graph.
   - **Pure projection guarantee:** Unsealing only changes what external
     observers can read once the lag has elapsed. Agents inside the world never read
     unsealed archives, so enabling or disabling `unseal_lag_ticks` produces
     identical simulation outcomes and canonical replay hashes (excluding
     `run_meta` configuration metadata and wall-clock timestamps).
3. **Bank 1 Solvency Rumor (Day 6):** On Day 6, a rumor targeting 24 current
   depositors of Bank 1 enters citizen memories and evening conversations. Watch
   depositor trust shift, funds move across the double-entry ledger, and
   surrounding private correspondence unseal on Days 9–12.
4. **Pay-to-Think Compute Stratification (Day 7 renewal):** Citizens hold
   `local`, `flash` ($50/week), or `premium` ($250/week) compute subscriptions
   billed through `SYS_COMPUTE` on the double-entry ledger, exposing how budget
   constraints shape access to higher reasoning tiers.

## Optional live-LLM overlay

To route persona enrichment and institutional leadership seats (`central_banker`,
`credit_officer`, `vc_partner`, `lawyer`) to a live model with a hard `$5.00`
spending cap, put your provider key in a local `.env` file and preflight first:

```bash
python run.py --config runs/flagship-unsealing-live.yaml --preflight-live
python run.py --config runs/flagship-unsealing-live.yaml --approve-live-inference --serve
```

## Verify exact offline replay

Every local run is a self-contained SQLite scientific artifact that replays
deterministically without network calls:

```bash
python run.py --config runs/flagship-unsealing.yaml --ticks 12
# Copy the printed run_id from data/runs/ and verify exact table-by-table replay:
python run.py --replay <run_id>
```

## Scope and known boundaries

- **Local vs. hosted certification:** Local `v0.1.0` verifies deterministic
  simulation, double-entry ledger reconciliation, projection-only unsealing,
  exact replay, and hosted worker/privacy hardening. Public hosted deployment
  still requires closing the 16 gates in
  [release-readiness-go-no-go.md](release-readiness-go-no-go.md).
- **No silent engine mutation:** Semantics 1–20 historical replay behavior is
  preserved unchanged.
- **Read-only hosted evidence:** In hosted mode, operator-only endpoints
  (`/api/v2/operator/*`), `?truth=true`, and `?agent_id=` fail closed (`403`),
  while `/api/v2/communications/unsealing` and `/api/v2/causal/*` serve
  policy-filtered read-only evidence.
