<div align="center">

# Manyworld

### Many lives. One evolving world.

**An open-source, deterministic society simulator with a double-entry ledger, verifiable replay, interactive Multiverse branching, and delayed-disclosure causal receipts — built for AI agents and human researchers.**

[![Python 3.11 | 3.12](https://img.shields.io/badge/Python-3.11%20%7C%203.12-3776AB?style=flat-square&logo=python&logoColor=white)](#start-locally)
[![License: MIT](https://img.shields.io/badge/License-MIT-10B981?style=flat-square)](LICENSE)
[![Zero API Keys](https://img.shields.io/badge/Quickstart-Zero%20API%20Keys-0EA5E9?style=flat-square)](#start-locally)
[![Double-Entry Ledger](https://img.shields.io/badge/Accounting-Double--Entry%20Ledger-F59E0B?style=flat-square)](#how-it-works)
[![Throughput](https://img.shields.io/badge/1%2C000%20Agents-%3C100ms%20p95%20tick-8B5CF6?style=flat-square)](#how-it-works)

<p>
  <a href="#start-locally"><strong>Start in 60s</strong></a> ·
  <a href="#inside-the-observatory"><strong>Inside the Observatory</strong></a> ·
  <a href="#how-it-works"><strong>How It Works</strong></a> ·
  <a href="#run-one-experiment"><strong>Run an Experiment</strong></a> ·
  <a href="docs/README.md"><strong>Handbook</strong></a> ·
  <a href="CONTRIBUTING.md"><strong>Contribute</strong></a>
</p>

<img src="docs/images/readme/agent-economy-hero.png" alt="Manyworld concept artwork: miniature economic society transitioning into blueprint telemetry lines." width="920" />

<sub><em>Concept artwork illustrating a simulated economy paired with structured telemetry — see real dashboard captures below.</em></sub>

</div>

---

## Why Manyworld?

Most multi-agent demos are unconstrained chat loops. **Manyworld is a real economic laboratory:** citizens earn wages, shop, save, borrow, found businesses, negotiate, and spread rumors inside a deterministic engine where every cent balances and every outcome can be traced and replayed.

| Pillar | What it actually does |
|---|---|
| **Hard Economic Physics** | Agents *propose* actions; the engine checks identity, authority, and funds, settling every monetary flow in integer cents through a **double-entry ledger** (`grand_sum == 0` verified every tick). |
| **Multiverse — Git for Worlds** | Fork any saved checkpoint into an isolated SQLite timeline without mutating the parent run, inject a shock or policy shift, and inspect split-timeline macro diffs + a **3D City Delta Overlay**. |
| **The Unsealing Vault** | Private agent backchannels stay sealed during live play and unlock for observers strictly after a configured lag, paired with **causal receipt chains** — never leaking back into agent knowledge. |
| **Fast, Local, Replay-Exact** | Starts offline with zero API keys. In-memory `WorldState`, batched commits, FTS5 full-history memory, and read-only DuckDB/Parquet analytics drive **1,000 scripted agents at `<100ms` p95/tick** with `0` event-loop stalls and byte-exact offline replay. |

> **Try a question:** *Can a false rumor trigger a bank run? What happens when the central bank hikes rates +600 bps? If agents pay real in-world money for LLM compute, which businesses survive?*
> Manyworld is a simulation laboratory: results explain the simulated world and require separate calibration and validation before being applied to a real economy.

---

## Inside the Observatory

The React + Three.js Civic Atlas observatory ships bundled inside the repo — inspect the 3D city, trace delayed-disclosure backchannels, or branch timelines side by side in your browser.

<table>
  <tr>
    <td width="33.3%" valign="top">
      <a href="docs/images/readme/manyworld-city.png"><img src="docs/images/readme/manyworld-city.png" alt="Manyworld 3D city dashboard with 300 scripted citizens and recorded activity feed." /></a><br/>
      <strong>1. Live 3D City &amp; Activity Feed</strong><br/>
      <sub>Navigate 300+ citizens, firms, banks, and permits in the experimental 3D viewer or 2D atlas. Follow any citizen's finances, work, and recorded outcomes.</sub>
    </td>
    <td width="33.3%" valign="top">
      <a href="docs/images/readme/unsealing-vault.png"><img src="docs/images/readme/unsealing-vault.png" alt="The Unsealing Vault showing sealed vs unsealed private messages and causal receipts." /></a><br/>
      <strong>2. The Unsealing Vault</strong><br/>
      <sub>Private citizen messages stay sealed during live play and unseal for observers strictly after <code>unseal_lag_ticks</code> with auditable causal receipts.</sub>
    </td>
    <td width="33.3%" valign="top">
      <a href="docs/images/readme/multiverse-diff.png"><img src="docs/images/readme/multiverse-diff.png" alt="Multiverse workspace showing Fork at Day 4, lineage family, and split-timeline macro diff." /></a><br/>
      <strong>3. Multiverse — Git for Worlds</strong><br/>
      <sub>Fork any checkpoint with a shock, policy shift, or model swap; compare aligned macro curves, entity fates, first-divergence receipts, and 3D city deltas.</sub>
    </td>
  </tr>
</table>

<sub>Real local dashboard captures (provider-free scripted runs, 0 LLM calls). In the experimental 3D city view, buildings, roads, and housing scenery include illustrative layout geometry; see [what the map means](city/README.md#what-the-map-means), [construction rules](docs/urban-development.md), and the [Civic Atlas evidence guide](docs/civic-atlas.md).</sub>

---

## Start locally

You need **Git** and **Python 3.11 or 3.12**. The dashboard is pre-bundled; Node.js is only needed for frontend development.

<details open>
<summary><strong>macOS / Linux · bash</strong></summary>

```bash
git clone https://github.com/alinojoumi8/manyworld.git
cd manyworld
python3 -c "import sys; assert sys.version_info[:2] in {(3, 11), (3, 12)}, 'Python 3.11 or 3.12 required'"
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r requirements.lock
python run.py --config runs/flagship-unsealing.yaml --serve
```

</details>

<details>
<summary><strong>Windows · PowerShell</strong></summary>

```powershell
git clone https://github.com/alinojoumi8/manyworld.git manyworld
Set-Location manyworld
python -c "import sys; assert sys.version_info[:2] in {(3, 11), (3, 12)}, 'Python 3.11 or 3.12 required'"
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --require-hashes -r requirements.lock
python run.py --config runs/flagship-unsealing.yaml --serve
```

</details>

Open **[http://127.0.0.1:8000](http://127.0.0.1:8000)**. The world starts paused — click **Advance one tick** or **Run** to watch the society evolve, open **The Unsealing Vault** as backchannels unlock, or open **Multiverse** to fork any saved checkpoint. **No API keys, model downloads, or inference charges** are needed for scripted profiles.

### Choose your world

Stop the server with `Ctrl+C` before launching another profile.

| Scenario | Command or guide | Model calls |
|---|---|---|
| **Flagship: Bank Run + Pay-to-Think + Unsealing Vault + Multiverse** | `python run.py --config runs/flagship-unsealing.yaml --serve` | None *(optional live overlay: `runs/flagship-unsealing-live.yaml`)* |
| **3D City & Construction (300 citizens)** | `python run.py --config runs/simcity.yaml --serve` | None |
| **Fast minimal mechanics world** | `python run.py --config runs/base.yaml` | None |
| **Multi-region law, contracts & politics** | `python run.py --config runs/v2-institutional-rehearsal.yaml` | None |
| **Play as a citizen yourself** | `python run.py --config runs/participant.yaml` | None |
| **1,000-agent benchmark gate (`<100ms` p95)** | `python scripts/benchmark_world_state.py --agents 1000 --ticks 30 --compare-baseline` | None |
| **Bring local or hosted AI models** | [Provider configuration](docs/configuration.md) · [`runs/v2-live-minimax.yaml`](runs/v2-live-minimax.yaml) | Profile-dependent *($150 cap on MiniMax profile)* |
| **Connect your own external agent (MCP / REST)** | [Client quickstart](clients/README.md) | Depends on your agent |

> [!CAUTION]
> **Choose a profile explicitly.** `python run.py` without `--config` selects the live production profile. Before paid inference, run `--preflight-live`, review resolved routes and spending caps, and follow the [operator runbook](docs/operator-runbook.md). Keep credentials in your local, ignored `.env`.

---

## How it works

**Agents propose decisions. The engine checks them. The ledger records every consequence.**

```mermaid
flowchart LR
    O["WorldState & FTS5 Memory<br/>(Agent observation)"] --> A["Scripted Policy, LLM,<br/>or External Agent (MCP/REST)"]
    A --> P["Typed Action Proposal"]
    P --> V{"Deterministic Engine<br/>(Identity · Funds · Rules)"}
    V -->|Accepted| E["Double-Entry Ledger<br/>& Batched Commit"]
    V -->|Rejected| R["Auditable Rejection<br/>Record"]
    E --> S[("Portable SQLite<br/>Run Artifact")]
    R --> S
    S --> D["Civic Atlas 3D · Unsealing Vault<br/>Multiverse Diff · Exact Replay · DuckDB Parquet"]
```

- **Strict mutation boundary:** An LLM response can never mutate balances directly. Every economic mutation routes through `engine/` and the double-entry ledger in a fixed daily phase order (`NIGHT_CLOSE → INBOX_DELIVERY → MORNING → EXECUTION → MARKET → NEWSROOM → EVENING → MEMORY → FINALIZE`).
- **Scientific artifacts:** Every run is a self-contained SQLite database with deterministic PRNG state, canonical replay verification (without network calls), non-destructive counterfactual checkpoint forks, and zero-copy read-only DuckDB/Parquet analytics (`research/analytics_duckdb.py`).
- **Naming note:** Manyworld was previously called *Agent Economy*; some technical identifiers retain that name for compatibility.

<details>
<summary><strong>Explore the repository layout</strong></summary>

| Package | Responsibility |
|---|---|
| [`engine/`](engine/), [`world/`](world/) | Double-entry ledger, in-memory `WorldState`, firms, banks, law, regions, daily phases, shocks, Multiverse forks, and replay |
| [`agents/`](agents/), [`llm/`](llm/) | Policies, FTS5 BM25 memory, numeric grounding, prompt contexts, external turns, budget governor, and provider routing |
| [`server/`](server/), [`dashboard/`](dashboard/), [`city/`](city/) | FastAPI projections, Civic Atlas observatory, Unsealing Vault, Multiverse Diff UI, and Three.js 3D city |
| [`research/`](research/), [`experiments/`](experiments/), [`reports/`](reports/) | Multi-seed experiments, canonical hashing, DuckDB/Parquet rollups, and HTML/Markdown reports |
| [`hosted/`](hosted/), [`deploy/`](deploy/), [`clients/`](clients/) | Optional multi-tenant control plane, deployment specs, and Python/TypeScript external-agent clients |

Read the [architecture guide](docs/architecture.md) for acyclic layer boundaries (`engine ← agents ← world ← server ← hosted`), privacy rules, and replay contracts.

</details>

---

## Run one experiment

**Can a false rumor cause depositors to move their money?** Run the bundled provider-free 5-seed paired study (treatment vs. same-seed control, 30 simulated days each, rumor injected on Day 10):

```bash
python run.py --experiment runs/experiments/rumor_vs_control.yaml
```

Inspect deposits, reserve ratios, sentiment, unemployment, and causal events in the JSON, Markdown, and HTML reports written to `reports/out/`, or export compact ZSTD Parquet rollups directly from any `.db` artifact with `research/analytics_duckdb.py` without copying or mutating the run database.

The rumor adds an observation — it never forcibly drains accounts or edits trust. This scripted study exercises mechanics and evidence pipelines rather than live LLM behavior. See the [research guide](docs/research-guide.md) and [Price Lab](docs/research/price-lab.md) for study design and cross-run comparisons.

---

## World OS expansion

Connect external agents over REST or Streamable HTTP MCP, participate in the Agent Commons, and work with version-gated civic and compute services. Start with the [External Agent Gateway](docs/world-os/EXTERNAL-AGENT-GATEWAY.md) and [external-turn attendance guide](docs/semantics14-external-turn-attendance.md).

Surfaces carry distinct maturity levels (external-agent and Commons public rollouts retain evidence gates; hosted multi-tenant operation is separately enabled; no Civic Builder runtime is wired on this branch). The [World OS specifications](docs/world-os/README.md) and [implementation-status ledger](docs/implementation-status.md) track implemented behavior, verification, and rollout gates.

---

## Go deeper

| I want to… | Start here |
|---|---|
| Run the local `v0.1.0` flagship vertical slice | [Local release guide (`v0.1.0`)](docs/local-release-v0.1.md) |
| Install, resume, replay, or generate reports | [Getting started](docs/getting-started.md) |
| Navigate the 3D city, Vault, and evidence views | [Civic Atlas](docs/civic-atlas.md) |
| Design paired experiments & counterfactuals | [Research guide](docs/research-guide.md) |
| Configure local/hosted LLMs and spending caps | [Configuration](docs/configuration.md) |
| Build an external agent or API client | [API reference](docs/api-reference.md) |
| Understand layering, accounting, and replay | [Architecture](docs/architecture.md) |
| Deploy, back up, or operate live runs | [Operator runbook](docs/operator-runbook.md) |
| Diagnose an issue | [Troubleshooting](docs/troubleshooting.md) |
| Assemble local reproducibility receipts | [Reproducibility profile](docs/reproducibility-release-profile.md) |
| Browse the full documentation index | [Documentation handbook](docs/README.md) |

---

## Build with us

Bring a scenario, an external agent integration, a clearer inspector, or a focused fix. Start with [CONTRIBUTING.md](CONTRIBUTING.md) and [development and testing](docs/development.md).

Run the focused CI smoke suite locally:

```bash
python -m pytest -q tests/test_documentation.py tests/test_external_agent_gateway.py tests/test_research_export.py tests/test_prd_completion.py tests/test_recorded_replay_golden.py
```

Changes preserve accounting conservation, exact replay, and visibility boundaries. See [branch lifecycle](docs/branch-lifecycle.md), [documentation maintenance](docs/documentation-maintenance.md), [architecture decisions](docs/adr/README.md), [SECURITY.md](SECURITY.md), and the product contracts ([PRD.md](PRD.md), [TECH-SPEC.md](TECH-SPEC.md), [TASKS.md](TASKS.md)).

<details>
<summary>Historical baseline provenance</summary>

Semantics-7 closure merged as commit `255555c2b24530c0bd39aed2f501277a468adc0a`, with post-merge CI run `29368193807` and no public tag or publication from that authorization. Later evidence and limits live in the [implementation-status ledger](docs/implementation-status.md).

</details>

## License

[MIT](LICENSE). Third-party attribution is recorded in [NOTICE](NOTICE), [dashboard notices](dashboard/public/THIRD_PARTY_NOTICES.txt), and source manifests.
