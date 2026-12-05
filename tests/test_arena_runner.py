"""End-to-end tests for Manyworld Arena SDK (Python REST, MCP, TypeScript) and `.world` verification."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sys
from typing import Any

import httpx
import pytest

from arena import (
    ARENA_BUNDLE_FORMAT,
    ArenaBundleError,
    SCORECARD_SCHEMA,
    STANDARD_SCENARIOS,
    export_world_bundle,
    list_scenarios,
    load_scenario,
    rank_scorecards,
    run_arena,
    verify_world_bundle,
)
from arena.cli import main as arena_cli_main
from arena.runner import _builtin_policy
from arena.scoring import score_run
from benchmarks.external_connector_acceptance import _sensitive_path

REPO_ROOT = Path(__file__).resolve().parents[1]
PY_SDK_SRC = REPO_ROOT / "clients" / "python" / "src"
if str(PY_SDK_SRC) not in sys.path:
    sys.path.insert(0, str(PY_SDK_SRC))

from agent_economy import AgentDecision, AgentEconomyError, AgentRunner  # noqa: E402


def _ensure_typescript_sdk_built() -> Path:
    """Build `clients/typescript/dist/index.js` if absent or older than TypeScript sources."""
    import subprocess

    ts_dir = REPO_ROOT / "clients" / "typescript"
    dist_entry = ts_dir / "dist" / "index.js"
    src_files = list((ts_dir / "src").glob("*.ts"))
    newest_src = max((p.stat().st_mtime for p in src_files), default=0.0)
    if not dist_entry.is_file() or dist_entry.stat().st_mtime < newest_src:
        pnpm = shutil.which("pnpm")
        if pnpm is not None:
            subprocess.run([pnpm, "--dir", str(ts_dir), "build"], check=True)
        else:
            npm = shutil.which("npm")
            assert npm is not None, "pnpm or npm is required to build clients/typescript"
            subprocess.run([npm, "--prefix", str(ts_dir), "run", "build"], check=True)
    assert dist_entry.is_file(), "clients/typescript/dist/index.js failed to build"
    return dist_entry


def test_standard_scenarios_load_and_hash_deterministically():
    specs = list_scenarios()
    slugs = tuple(s.slug for s in specs)
    assert slugs == STANDARD_SCENARIOS
    ticks_by_slug = {s.slug: s.ticks for s in specs}
    assert ticks_by_slug == {
        "bank-run-30d": 30,
        "startup-survival-90d": 90,
        "pay-to-think-90d": 90,
    }
    for s in specs:
        assert len(s.scenario_sha256) == 64
        reloaded = load_scenario(s.slug)
        assert reloaded.scenario_sha256 == s.scenario_sha256
        different_seed = load_scenario(s.slug, seed_override=s.seed + 1)
        assert different_seed.scenario_sha256 != s.scenario_sha256
    with pytest.raises(FileNotFoundError):
        load_scenario("nonexistent-track")


def test_python_agent_runner_retry_idempotency_and_stale_refresh():
    """Verify transport retry keeps identical idempotency_key, stale projection refreshes same tick,
    and receipt confirmation polls until terminal without leaking secrets."""

    class FlakyClient:
        def __init__(self) -> None:
            self.submit_keys: list[tuple[int, str, str]] = []
            self.turn_calls: list[int | None] = []
            self.receipt_polls = 0
            self.phase = 0

        def identity(self) -> dict[str, Any]:
            return {"run_id": "run-1", "actor_id": 7, "connection_id": "conn-1"}

        def turn(self, *, after_tick: int | None = None, wait_seconds: float = 0) -> dict[str, Any]:
            self.turn_calls.append(after_tick)
            proj_hash = ("a" if self.phase == 0 else "b") * 64
            return {
                "version": "ae.turn.v1",
                "target_tick": 5,
                "completed_tick": 4,
                "projection_hash": proj_hash,
                "action_catalog": [{"type": "do_nothing"}],
                "observations": {},
            }

        def submit_action(
            self,
            *,
            target_tick: int,
            action: dict[str, Any],
            observed_projection_hash: str,
            idempotency_key: str,
            rationale_summary: str = "",
        ) -> dict[str, Any]:
            self.submit_keys.append((target_tick, observed_projection_hash, idempotency_key))
            # First call on hash "a": fail with retryable 503; second call succeeds with stale projection_hash.
            if observed_projection_hash == "a" * 64:
                if len(self.submit_keys) == 1:
                    raise AgentEconomyError(503, "unavailable", "transient gateway overload")
                self.phase = 1
                return {
                    "submission_id": "sub-stale",
                    "target_tick": target_tick,
                    "status": "stale",
                    "validator_results": [{"validator": "projection_hash", "ok": False}],
                }
            # On refreshed hash "b": first call raises httpx.ConnectError, second queues cleanly.
            if len(self.submit_keys) == 3:
                raise httpx.ConnectError("transient network drop")
            return {
                "submission_id": "sub-ok",
                "target_tick": target_tick,
                "status": "queued",
                "validator_results": [{"validator": "participant_catalog", "ok": True}],
            }

        def receipt(self, submission_id: str) -> dict[str, Any]:
            self.receipt_polls += 1
            return {
                "submission_id": submission_id,
                "target_tick": 5,
                "status": "executed" if self.receipt_polls >= 2 else "queued",
                "event_ids": [42],
                "resulting_state_hash": "c" * 64,
            }

    client = FlakyClient()
    sleeps: list[float] = []
    runner = AgentRunner(
        client,  # type: ignore[arg-type]
        wait_seconds=1.0,
        key_prefix="unit-test",
        max_retries=2,
        max_stale_retries=2,
        backoff_base_seconds=0.1,
        confirm_receipt=True,
        receipt_poll_interval=0.01,
        receipt_timeout_seconds=1.0,
        sleep_fn=sleeps.append,
    )
    summary = runner.run(lambda _turn: AgentDecision({"type": "do_nothing"}, "ok"), max_turns=1)

    assert summary.turns_completed == 1
    assert summary.executed_count == 1
    assert summary.turns[0].stale_retries == 1
    assert summary.turns[0].status == "executed"
    # Stale projection_hash refresh must re-poll the SAME tick (after_tick stays None, not 5).
    assert client.turn_calls == [None, None]
    # Exact same idempotency_key reused across transport retry for each projection hash.
    assert client.submit_keys[0] == client.submit_keys[1]
    assert client.submit_keys[2] == client.submit_keys[3]
    assert client.submit_keys[0][2] != client.submit_keys[2][2]
    # Secret-free MW-2 connector evidence.
    evidence = summary.connector_evidence()
    assert _sensitive_path(evidence) is None
    assert evidence["executed_receipts"][0]["event_ids"] == [42]


def test_python_rest_agent_completes_bank_run_30d_and_verifies_offline(tmp_path: Path):
    """Acceptance #1 & #2 (Python REST): full 30-tick bank-run-30d + offline exact-replay verify."""
    bundle_path = tmp_path / "bank-run-py.world"
    script = REPO_ROOT / "clients" / "examples" / "python_basic_agent.py"
    result = run_arena(
        "bank-run-30d",
        agent=f"python {script}",
        transport="rest",
        output_bundle=bundle_path,
        verify=True,
        agent_label="python-basic-rest",
    )

    sc = result.scorecard
    assert sc["schema"] == SCORECARD_SCHEMA
    assert sc["scenario_slug"] == "bank-run-30d"
    assert sc["ticks_requested"] == 30
    assert sc["reconciled"] is True
    assert sc["universal"]["turns_attended"] == 30
    assert sc["universal"]["turns_total"] == 30
    assert sc["universal"]["attendance_bps"] == 10_000
    assert sc["universal"]["rejected_actions"] == 0
    assert sc["universal"]["stale_actions"] == 0
    assert result.bundle_path == bundle_path.resolve()
    assert result.verification is not None
    assert result.verification.ok is True, result.verification.errors
    assert result.verification.replay_verified is True
    assert result.verification.replay_exact is True
    assert result.verification.scorecard == sc


def test_mcp_agent_completes_bank_run_30d_and_verifies_offline(tmp_path: Path):
    """Acceptance #1 & #2 (Streamable HTTP MCP): full 30-tick bank-run-30d + offline exact-replay verify."""
    bundle_path = tmp_path / "bank-run-mcp.world"
    script = REPO_ROOT / "clients" / "examples" / "python_mcp_agent.py"
    result = run_arena(
        "bank-run-30d",
        agent=f"python {script}",
        transport="mcp",
        output_bundle=bundle_path,
        verify=True,
        agent_label="python-mcp-agent",
    )

    sc = result.scorecard
    assert sc["scenario_slug"] == "bank-run-30d"
    assert sc["universal"]["turns_attended"] == 30
    assert sc["reconciled"] is True
    assert result.connector == "independent_mcp"
    assert result.verification is not None
    assert result.verification.ok is True, result.verification.errors
    assert result.verification.replay_exact is True

    manifest = json.loads((bundle_path / "arena-manifest.json").read_text(encoding="utf-8"))
    assert manifest["format"] == ARENA_BUNDLE_FORMAT
    assert manifest["connector_track"]["mw2_gate_id"] == "independent_mcp"
    assert _sensitive_path(manifest) is None


def test_typescript_sdk_agent_completes_bank_run_30d_and_verifies_offline(tmp_path: Path):
    """Acceptance #1, #2 & #3 (TypeScript SDK): Node agent finishes 30-tick bank-run-30d over REST
    and a 3-tick check over Streamable HTTP MCP, with offline exact-replay verification."""
    node_bin = shutil.which("node")
    assert node_bin is not None, "node is required to validate the TypeScript SDK example"
    _ensure_typescript_sdk_built()
    script = REPO_ROOT / "clients" / "examples" / "typescript_agent.mjs"

    bundle_path = tmp_path / "bank-run-ts.world"
    result = run_arena(
        "bank-run-30d",
        agent=f"{node_bin} {script}",
        transport="rest",
        output_bundle=bundle_path,
        verify=True,
        agent_label="typescript-rest-agent",
    )

    sc = result.scorecard
    assert sc["universal"]["turns_attended"] == 30
    assert sc["reconciled"] is True
    assert result.connector == "typescript"
    assert result.verification is not None
    assert result.verification.ok is True, result.verification.errors
    assert result.verification.replay_exact is True
    manifest = json.loads((bundle_path / "arena-manifest.json").read_text(encoding="utf-8"))
    assert manifest["connector_track"]["mw2_gate_id"] == "typescript_connector"

    # Also verify TypeScript McpAgentClient over Streamable HTTP `/mcp`.
    mcp_bundle = tmp_path / "bank-run-ts-mcp.world"
    mcp_result = run_arena(
        "bank-run-30d",
        agent=f"{node_bin} {script}",
        transport="mcp",
        ticks=3,
        output_bundle=mcp_bundle,
        verify=True,
        agent_label="typescript-mcp-agent",
    )
    assert mcp_result.scorecard["universal"]["turns_attended"] == 3
    assert mcp_result.verification is not None and mcp_result.verification.ok is True


def test_startup_survival_and_pay_to_think_tracks_score_and_verify(tmp_path: Path):
    """Verify startup-survival-90d and pay-to-think-90d tracks run, score track metrics, and verify."""
    startup_bundle = tmp_path / "startup.world"
    startup_res = run_arena(
        "startup-survival-90d",
        agent="builtin:founder",
        ticks=6,
        output_bundle=startup_bundle,
        verify=True,
        agent_label="founder-baseline",
    )
    assert startup_res.scorecard["scenario_slug"] == "startup-survival-90d"
    assert startup_res.scorecard["universal"]["turns_attended"] == 6
    assert "firms_founded" in startup_res.scorecard["track"]
    assert "firm_revenue_cents" in startup_res.scorecard["track"]
    assert startup_res.verification is not None and startup_res.verification.ok is True
    assert startup_res.verification.replay_exact is True

    ptt_bundle = tmp_path / "pay-to-think.world"
    ptt_res = run_arena(
        "pay-to-think-90d",
        agent="builtin:compute_investor",
        ticks=8,
        output_bundle=ptt_bundle,
        verify=True,
        agent_label="compute-investor",
    )
    assert ptt_res.scorecard["scenario_slug"] == "pay-to-think-90d"
    assert ptt_res.scorecard["universal"]["turns_attended"] == 8
    assert "compute_spend_cents" in ptt_res.scorecard["track"]
    assert "net_cognitive_roi_cents" in ptt_res.scorecard["track"]
    assert ptt_res.scorecard["track"]["compute_spend_cents"] > 0
    assert ptt_res.scorecard["track"]["compute_upgrades"] >= 1
    assert (
        ptt_res.scorecard["track"]["net_cognitive_roi_cents"]
        == ptt_res.scorecard["universal"]["net_worth_delta_cents"]
    )
    assert ptt_res.verification is not None and ptt_res.verification.ok is True
    assert ptt_res.verification.replay_exact is True


def test_bundle_tampering_rejected_and_cli_leaderboard(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """Offline verifier must reject forged scorecards/manifests/Parquet and CLI must rank bundles."""
    b1 = tmp_path / "bundles" / "agent-a.world"
    b2 = tmp_path / "bundles" / "agent-b.world"

    r1 = run_arena(
        "bank-run-30d",
        agent="builtin:conservative",
        ticks=4,
        output_bundle=b1,
        verify=False,
        agent_label="agent-conservative",
    )
    run_arena(
        "bank-run-30d",
        agent="builtin:do_nothing",
        ticks=4,
        output_bundle=b2,
        verify=False,
        agent_label="agent-passive",
    )

    # 1. CLI list + verify + leaderboard succeed cleanly.
    assert arena_cli_main(["arena", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [row["slug"] for row in listed] == list(STANDARD_SCENARIOS)

    assert arena_cli_main(["arena", "verify", str(b1), "--json"]) == 0
    verified_json = json.loads(capsys.readouterr().out)
    assert verified_json["ok"] is True
    assert verified_json["replay_exact"] is True

    assert arena_cli_main(["arena", "leaderboard", str(tmp_path / "bundles"), "--verify", "--skip-replay", "--json"]) == 0
    ranked = json.loads(capsys.readouterr().out)
    assert len(ranked) == 2
    assert [row["rank"] for row in ranked] == [1, 2]

    # 2. Export refuses to bundle secret fields (MW-2 safety check).
    with pytest.raises(ArenaBundleError, match="sensitive"):
        export_world_bundle(
            b1 / "source.db",
            tmp_path / "secret-leak.world",
            scenario=r1.scenario,
            actor_id=r1.actor_id,
            connection_id=r1.connection_id,
            connector_evidence={"access_token": "leaked-token"},
        )

    # 3. Forged scorecard (even with recomputed bundle_sha256!) is caught offline by source.db recomputation.
    forged_dir = tmp_path / "forged.world"
    shutil.copytree(b1, forged_dir)
    manifest = json.loads((forged_dir / "arena-manifest.json").read_text(encoding="utf-8"))
    orig_points = int(manifest["scorecard"]["score_points"])
    manifest["scorecard"]["score_points"] = (orig_points - 50) if orig_points >= 50 else 50
    forged_score_bytes = json.dumps(
        manifest["scorecard"], sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    (forged_dir / "scorecard.json").write_text(forged_score_bytes + "\n", encoding="utf-8")
    manifest["scorecard_sha256"] = hashlib.sha256(forged_score_bytes.encode("utf-8")).hexdigest()
    manifest["files"]["scorecard.json"] = {
        "sha256": hashlib.sha256((forged_score_bytes + "\n").encode("utf-8")).hexdigest(),
        "bytes": (forged_dir / "scorecard.json").stat().st_size,
    }
    core = {k: v for k, v in manifest.items() if k != "bundle_sha256"}
    manifest["bundle_sha256"] = hashlib.sha256(
        json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    (forged_dir / "arena-manifest.json").write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    ver_forged = verify_world_bundle(forged_dir, verify_replay_execution=False)
    assert ver_forged.ok is False
    assert any("recomputed scorecard disagrees" in err for err in ver_forged.errors)

    # 4. Tampered Parquet inside research-bundle is caught offline.
    tampered_pq = tmp_path / "tampered-parquet.world"
    shutil.copytree(b1, tampered_pq)
    any_pq = next((tampered_pq / "research-bundle").glob("*.parquet"))
    any_pq.write_bytes(any_pq.read_bytes() + b"\x00")
    ver_pq = verify_world_bundle(tampered_pq, verify_replay_execution=False)
    assert ver_pq.ok is False
    assert any("research bundle validation failed" in err for err in ver_pq.errors)

    # 5. Deterministic tie-breaking in rank_scorecards.
    ties = rank_scorecards(
        [
            {"agent_label": "zeta", "bundle_sha256": "b", "scorecard": {"scenario_slug": "bank-run-30d", "score_points": 800, "grade": "A", "alive": True, "reconciled": True, "ordinal_key": [1, 1, 1, 0, 50000, 10000], "universal": {"final_net_worth_cents": 50000, "attendance_bps": 10000}}},
            {"agent_label": "alpha", "bundle_sha256": "a", "scorecard": {"scenario_slug": "bank-run-30d", "score_points": 800, "grade": "A", "alive": True, "reconciled": True, "ordinal_key": [1, 1, 1, 0, 50000, 10000], "universal": {"final_net_worth_cents": 50000, "attendance_bps": 10000}}},
        ]
    )
    assert [row["agent_label"] for row in ties] == ["alpha", "zeta"]


def test_runners_skip_unchanged_long_poll_envelopes():
    """PR #151 regression (Python & TS): long-poll timeout returning same target_tick must repoll, not double-count."""
    import subprocess

    class SlowWorldClient:
        def __init__(self) -> None:
            self.envelopes = [2, 2, 2, 3, 3, 4]
            self.idx = 0
            self.submitted_ticks: list[int] = []

        def identity(self) -> dict[str, Any]:
            return {"run_id": "slow-run", "actor_id": 1, "connection_id": "conn-slow"}

        def turn(self, *, after_tick: int | None = None, wait_seconds: float = 0) -> dict[str, Any]:
            if self.idx >= len(self.envelopes):
                raise AssertionError("Runner polled past the bounded envelope sequence")
            tick = self.envelopes[self.idx]
            self.idx += 1
            return {
                "version": "ae.turn.v1",
                "target_tick": tick,
                "completed_tick": tick - 1,
                "projection_hash": f"{tick:064d}",
                "action_catalog": [{"type": "do_nothing"}],
                "observations": {},
            }

        def submit_action(
            self,
            *,
            target_tick: int,
            action: dict[str, Any],
            observed_projection_hash: str,
            idempotency_key: str,
            rationale_summary: str = "",
        ) -> dict[str, Any]:
            self.submitted_ticks.append(target_tick)
            return {"submission_id": f"sub-{target_tick}", "target_tick": target_tick, "status": "queued"}

        def receipt(self, submission_id: str) -> dict[str, Any]:
            return {"submission_id": submission_id, "status": "executed"}

    py_client = SlowWorldClient()
    decided_ticks: list[int] = []
    runner = AgentRunner(py_client, wait_seconds=0.1, sleep_fn=lambda _: None)  # type: ignore[arg-type]
    summary = runner.run(
        lambda turn: (decided_ticks.append(int(turn["target_tick"])) or {"type": "do_nothing"}),
        max_turns=3,
    )
    assert summary.ticks == [2, 3, 4]
    assert decided_ticks == [2, 3, 4]
    assert py_client.submitted_ticks == [2, 3, 4]

    # Verify TypeScript AgentRunner has identical behavior against a fresh build of src/.
    node_bin = shutil.which("node")
    assert node_bin is not None
    ts_entry = _ensure_typescript_sdk_built().as_uri()
    js_probe = f"""
import {{ AgentRunner }} from {json.dumps(ts_entry)};
const ticks = [2, 2, 2, 3, 3, 4];
let idx = 0;
const submitted = [];
const decided = [];
const client = {{
  async identity() {{ return {{ run_id: "slow-run", actor_id: 1, connection_id: "conn-slow" }}; }},
  async turn() {{
    if (idx >= ticks.length) throw new Error("TS runner polled past bounded envelope sequence");
    const t = ticks[idx++];
    return {{ version: "ae.turn.v1", target_tick: t, completed_tick: t - 1, projection_hash: String(t).padStart(64, "0"), action_catalog: [{{ type: "do_nothing" }}], observations: {{}} }};
  }},
  async submitAction(sub) {{
    submitted.push(sub.target_tick);
    return {{ submission_id: `sub-${{sub.target_tick}}`, target_tick: sub.target_tick, status: "queued" }};
  }},
  async receipt(id) {{ return {{ submission_id: id, status: "executed" }}; }},
}};
const runner = new AgentRunner(client, {{ waitSeconds: 0.1, sleepFn: async () => {{}} }});
const res = await runner.run((turn) => {{ decided.push(turn.target_tick); return {{ type: "do_nothing" }}; }}, {{ maxTurns: 3 }});
console.log(JSON.stringify({{ ticks: res.turns.map(t => t.targetTick), decided, submitted }}));
"""
    proc = subprocess.run(
        [node_bin, "--input-type=module", "-e", js_probe],
        check=True,
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    ts_out = json.loads(proc.stdout.strip())
    assert ts_out == {"ticks": [2, 3, 4], "decided": [2, 3, 4], "submitted": [2, 3, 4]}


def test_compute_investor_reads_gateway_accounts_and_scoring_avoids_double_count_and_fake_equity(tmp_path: Path):
    """PR #151 regressions: gateway accounts checking balance, untraded shares = 0 market value, non-double-counted ROI."""
    from engine.ledger import Ledger, Leg, SYS_COMPUTE, SYS_EXTERNAL
    from engine.store import Store

    policy = _builtin_policy("compute_investor")
    decision = policy(
        {
            "target_tick": 7,
            "observations": {
                "actor": {"id": 56, "name": "Arena Strategist"},
                "accounts": [
                    {"id": 96, "kind": "checking", "balance_cents": 50_000, "currency_code": "USD"},
                    {"id": 97, "kind": "savings", "balance_cents": 10_000, "currency_code": "USD"},
                ],
            },
            "action_catalog": [
                {
                    "type": "buy_compute_plan",
                    "enabled": True,
                    "action": {"type": "buy_compute_plan", "tier": "flash"},
                }
            ],
        }
    )
    assert decision.action == {"type": "buy_compute_plan", "tier": "flash"}

    # Build minimal reconciled SQLite world to test untraded equity + compute ROI math directly.
    db_path = tmp_path / "score-math.db"
    store = Store(str(db_path))
    try:
        store.init_run_meta("score-math", 1, {"engine_semantics_version": 20})
        ledger = Ledger(store)
        genesis_id = ledger.create_account("system", 0, "system", label=SYS_EXTERNAL)
        compute_id = ledger.create_account("system", 0, "system", label=SYS_COMPUTE)
        chk_id = ledger.create_account("agent", 1, "checking", label="agent:1:checking")
        sav_id = ledger.create_account("agent", 1, "savings", label="agent:1:savings")
        store.execute(
            "INSERT INTO agents (id, name, kind, occupation, age, checking_account_id, savings_account_id, arrived_tick, alive) "
            "VALUES (1, 'Founder Tester', 'citizen', 'analyst', 30, ?, ?, 1, 1)",
            (chk_id, sav_id),
        )
        # Initial cash at tick 1: 10,000c
        ledger.post(1, "genesis", [Leg(genesis_id, -10_000), Leg(chk_id, 10_000)])
        # Tick 2: spend 5,000c on compute (already debited from checking!)
        ledger.post(2, "compute_subscription", [Leg(chk_id, -5_000), Leg(compute_id, 5_000)])
        # Create an untraded private firm with 1,000 founder shares and NO rows in `trades`.
        firm_acct = ledger.create_account("firm", 1, "firm", label="firm:1")
        store.execute(
            "INSERT INTO firms (id, name, sector, founder_agent_id, account_id, status, shares_outstanding) "
            "VALUES (1, 'PrivateCo', 'services', 1, ?, 'operating', 1000)",
            (firm_acct,),
        )
        store.execute(
            "INSERT INTO shares (holder_type, holder_id, firm_id, qty) VALUES ('agent', 1, 1, 1000)"
        )
        store.set_meta(tick=2)
        store.commit()

        sc_untraded = score_run(
            store,
            scenario_slug="pay-to-think-90d",
            actor_id=1,
            connection_id="conn-none",
            ticks_requested=1,
        )
        # Untraded shares must NOT contribute invented 1,000c/share wealth.
        assert sc_untraded["universal"]["equity_holdings_cents"] == 0
        assert sc_untraded["universal"]["untraded_share_count"] == 1000
        assert sc_untraded["universal"]["initial_net_worth_cents"] == 10_000
        assert sc_untraded["universal"]["final_net_worth_cents"] == 5_000
        assert sc_untraded["universal"]["net_worth_delta_cents"] == -5_000
        # Compute ROI must NOT double-count compute_spend_cents (-5000, not -10000).
        assert sc_untraded["track"]["compute_spend_cents"] == 5_000
        assert sc_untraded["track"]["gross_cognitive_return_cents"] == 0
        assert sc_untraded["track"]["net_cognitive_roi_cents"] == -5_000
        assert sc_untraded["track"]["cognitive_roi_bps"] == -10_000

        # Once an executed trade exists at 250c, market equity uses the executed trade price.
        store.execute(
            "INSERT INTO trades (tick, firm_id, buy_order_id, sell_order_id, buyer_id, seller_id, qty, price_cents) "
            "VALUES (2, 1, 1, 2, 2, 1, 1, 250)"
        )
        store.commit()
        sc_traded = score_run(
            store,
            scenario_slug="pay-to-think-90d",
            actor_id=1,
            connection_id="conn-none",
            ticks_requested=1,
        )
        assert sc_traded["universal"]["equity_holdings_cents"] == 250_000
        assert sc_traded["universal"]["untraded_share_count"] == 0
    finally:
        store.close()


def test_bundle_scenario_binding_safe_overwrite_and_non_object_manifest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    """PR #151 P1/P2 regressions: scenario forgery rejection, safe overwrite/ancestor guards, non-object JSON."""
    valid_bundle = tmp_path / "lb" / "valid.world"
    res = run_arena(
        "bank-run-30d",
        agent="builtin:do_nothing",
        ticks=3,
        output_bundle=valid_bundle,
        verify=False,
        agent_label="legit-3tick",
    )

    # 1. Safe overwrite guard: refuse existing unrelated dir even with overwrite=True, and refuse source ancestor.
    unrelated_dir = tmp_path / "important-results"
    unrelated_dir.mkdir()
    sentinel = unrelated_dir / "keep-me.txt"
    sentinel.write_text("do not delete", encoding="utf-8")

    with pytest.raises(ArenaBundleError, match="already exists"):
        export_world_bundle(
            valid_bundle / "source.db",
            unrelated_dir,
            scenario=res.scenario,
            actor_id=res.actor_id,
            connection_id=res.connection_id,
        )
    with pytest.raises(ArenaBundleError, match="non-bundle"):
        export_world_bundle(
            valid_bundle / "source.db",
            unrelated_dir,
            scenario=res.scenario,
            actor_id=res.actor_id,
            connection_id=res.connection_id,
            overwrite=True,
        )
    assert sentinel.read_text(encoding="utf-8") == "do not delete"

    with pytest.raises(ArenaBundleError, match="equals or contains source database"):
        export_world_bundle(
            valid_bundle / "source.db",
            valid_bundle,
            scenario=res.scenario,
            actor_id=res.actor_id,
            connection_id=res.connection_id,
            overwrite=True,
        )
    assert (valid_bundle / "source.db").is_file()

    # Overwriting an existing valid bundle succeeds ONLY when overwrite=True (and destination != source ancestor).
    copy_db = tmp_path / "copy-source.db"
    shutil.copy2(valid_bundle / "source.db", copy_db)
    with pytest.raises(ArenaBundleError, match="already exists"):
        export_world_bundle(
            copy_db,
            valid_bundle,
            scenario=res.scenario,
            actor_id=res.actor_id,
            connection_id=res.connection_id,
        )
    export_world_bundle(
        copy_db,
        valid_bundle,
        scenario=res.scenario,
        actor_id=res.actor_id,
        connection_id=res.connection_id,
        agent_label="legit-3tick",
        overwrite=True,
    )

    # 2. Scenario binding: refuse exporting a 3-tick run under the canonical 30-tick ScenarioSpec.
    official_bank_run = load_scenario("bank-run-30d")
    with pytest.raises(ArenaBundleError, match="does not match claimed scenario"):
        export_world_bundle(
            copy_db,
            tmp_path / "forged-export.world",
            scenario=official_bank_run,
            actor_id=res.actor_id,
            connection_id=res.connection_id,
        )

    # Even if an attacker edits a custom/easier bundle manifest to claim bank-run-30d and recomputes bundle_sha256,
    # offline verification MUST reject it against source.db!
    custom_yaml = tmp_path / "easy-custom.yaml"
    custom_yaml.write_text(
        "slug: easy-custom\nversion: '1.0.0'\ntitle: Easy\nticks: 3\nseed: 999\n"
        "base_config: runs/world-os-external.yaml\n"
        "config_overrides:\n  engine_semantics_version: 20\n  population:\n    size: 12\n",
        encoding="utf-8",
    )
    easy_bundle = tmp_path / "easy.world"
    easy_res = run_arena(
        custom_yaml,
        agent="builtin:do_nothing",
        output_bundle=easy_bundle,
        verify=True,
        agent_label="easy-runner",
    )
    assert easy_res.verification is not None and easy_res.verification.ok is True

    spoof_dir = tmp_path / "spoofed-standard.world"
    shutil.copytree(easy_bundle, spoof_dir)
    manifest = json.loads((spoof_dir / "arena-manifest.json").read_text(encoding="utf-8"))
    manifest["scenario_slug"] = official_bank_run.slug
    manifest["scenario_version"] = official_bank_run.version
    manifest["scenario_sha256"] = official_bank_run.scenario_sha256
    manifest["seed"] = official_bank_run.seed
    manifest["ticks_requested"] = official_bank_run.ticks
    manifest["official_standard_scenario"] = True
    manifest["scorecard"]["scenario_slug"] = official_bank_run.slug
    manifest["scorecard"]["ticks_requested"] = official_bank_run.ticks
    sc_bytes = json.dumps(manifest["scorecard"], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    (spoof_dir / "scorecard.json").write_text(sc_bytes + "\n", encoding="utf-8")
    manifest["scorecard_sha256"] = hashlib.sha256(sc_bytes.encode("utf-8")).hexdigest()
    manifest["files"]["scorecard.json"] = {
        "sha256": hashlib.sha256((sc_bytes + "\n").encode("utf-8")).hexdigest(),
        "bytes": (spoof_dir / "scorecard.json").stat().st_size,
    }
    core = {k: v for k, v in manifest.items() if k != "bundle_sha256"}
    manifest["bundle_sha256"] = hashlib.sha256(
        json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    (spoof_dir / "arena-manifest.json").write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    ver_spoof = verify_world_bundle(spoof_dir, verify_replay_execution=False)
    assert ver_spoof.ok is False
    assert any("does not match" in err or "disagrees" in err for err in ver_spoof.errors)

    # Strict --official rejects shortened 3-tick bank-run-30d runs.
    ver_short_official = verify_world_bundle(
        valid_bundle, verify_replay_execution=False, require_official_standard=True
    )
    assert ver_short_official.ok is False
    assert any("official canonical standard scenario" in err for err in ver_short_official.errors)

    # A directory with a format marker plus an unrelated file must STILL be refused under overwrite=True.
    marker_plus_extra = tmp_path / "marker-extra"
    marker_plus_extra.mkdir()
    (marker_plus_extra / "arena-manifest.json").write_text(
        json.dumps({"format": ARENA_BUNDLE_FORMAT}), encoding="utf-8"
    )
    (marker_plus_extra / "keep.txt").write_text("unrelated", encoding="utf-8")
    with pytest.raises(ArenaBundleError, match="non-bundle"):
        export_world_bundle(
            valid_bundle / "source.db",
            marker_plus_extra,
            scenario=res.scenario,
            actor_id=res.actor_id,
            connection_id=res.connection_id,
            overwrite=True,
        )
    assert (marker_plus_extra / "keep.txt").read_text(encoding="utf-8") == "unrelated"

    # 3. Non-object JSON manifests (`[]`, `null`), invalid UTF-8, and float ticks return ok=False cleanly.
    bad_list_dir = tmp_path / "lb" / "bad-list.world"
    bad_list_dir.mkdir(parents=True)
    (bad_list_dir / "arena-manifest.json").write_text("[]\n", encoding="utf-8")
    bad_null_dir = tmp_path / "lb" / "bad-null.world"
    bad_null_dir.mkdir(parents=True)
    (bad_null_dir / "arena-manifest.json").write_text("null\n", encoding="utf-8")
    bad_utf8_dir = tmp_path / "lb" / "bad-utf8.world"
    bad_utf8_dir.mkdir(parents=True)
    (bad_utf8_dir / "arena-manifest.json").write_bytes(b"\xff\xfe\x00")
    bad_float_dir = tmp_path / "lb" / "bad-float.world"
    shutil.copytree(valid_bundle, bad_float_dir)
    float_manifest = json.loads((bad_float_dir / "arena-manifest.json").read_text(encoding="utf-8"))
    float_manifest["ticks_requested"] = 3.5
    (bad_float_dir / "arena-manifest.json").write_text(json.dumps(float_manifest), encoding="utf-8")

    for bad_dir in (bad_list_dir, bad_null_dir):
        ver_bad = verify_world_bundle(bad_dir, verify_replay_execution=False)
        assert ver_bad.ok is False
        assert any("JSON object" in err for err in ver_bad.errors)
    assert verify_world_bundle(bad_utf8_dir, verify_replay_execution=False).ok is False
    ver_float = verify_world_bundle(bad_float_dir, verify_replay_execution=False)
    assert ver_float.ok is False
    assert any("ticks_requested must be a positive integer" in err for err in ver_float.errors)

    assert arena_cli_main(["arena", "leaderboard", str(tmp_path / "lb"), "--verify", "--skip-replay", "--json"]) == 0
    lb_rows = json.loads(capsys.readouterr().out)
    assert len(lb_rows) == 1
    assert lb_rows[0]["agent_label"] == "legit-3tick"

    # `--official` alone must enforce verification and reject shortened 3-tick standard runs.
    assert arena_cli_main(["arena", "leaderboard", str(tmp_path / "lb"), "--official", "--skip-replay", "--json"]) == 0
    official_rows = json.loads(capsys.readouterr().out)
    assert official_rows == []


def test_chatty_external_agent_subprocess_does_not_deadlock(tmp_path: Path):
    """PR #151 regression: concurrent pipe draining prevents deadlock when an agent emits >256 KiB logs."""
    import shlex

    chatty_script = tmp_path / "chatty_agent.py"
    chatty_script.write_text(
        f"""import json, os, sys
sys.path.insert(0, {str(PY_SDK_SRC)!r})
from agent_economy import AgentDecision, AgentEconomyClient, AgentRunner

base_url = os.environ["MANYWORLD_BASE_URL"]
token = os.environ["MANYWORLD_AGENT_TOKEN"]
max_turns = int(os.environ.get("MANYWORLD_TICKS", "3"))

def decide(turn):
    # Emit >128 KiB per tick to BOTH stdout and stderr (well past 64 KiB Linux pipe buffers).
    sys.stdout.write("LOG " + ("x" * 131072) + "\\n")
    sys.stdout.flush()
    sys.stderr.write("ERR " + ("y" * 131072) + "\\n")
    sys.stderr.flush()
    return AgentDecision({{"type": "do_nothing"}}, "chatty")

with AgentEconomyClient(base_url, token) as client:
    summary = AgentRunner(client, wait_seconds=10.0, key_prefix="chatty").run(decide, max_turns=max_turns)
    print(json.dumps(summary.connector_evidence(), sort_keys=True))
""",
        encoding="utf-8",
    )
    res = run_arena(
        "bank-run-30d",
        agent=f"python {shlex.quote(str(chatty_script))}",
        ticks=3,
        output_bundle=None,
        turn_timeout_seconds=15.0,
        agent_label="chatty-py",
    )
    assert res.scorecard["universal"]["turns_attended"] == 3
    assert res.connector_evidence.get("turns_completed") == 3
