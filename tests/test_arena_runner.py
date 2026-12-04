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
from benchmarks.external_connector_acceptance import _sensitive_path

REPO_ROOT = Path(__file__).resolve().parents[1]
PY_SDK_SRC = REPO_ROOT / "clients" / "python" / "src"
if str(PY_SDK_SRC) not in sys.path:
    sys.path.insert(0, str(PY_SDK_SRC))

from agent_economy import AgentDecision, AgentEconomyError, AgentRunner  # noqa: E402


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
    ts_dist = REPO_ROOT / "clients" / "typescript" / "dist" / "index.js"
    assert ts_dist.is_file(), "Run `pnpm --dir clients/typescript build` before testing"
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
        ticks=6,
        output_bundle=ptt_bundle,
        verify=True,
        agent_label="compute-investor",
    )
    assert ptt_res.scorecard["scenario_slug"] == "pay-to-think-90d"
    assert ptt_res.scorecard["universal"]["turns_attended"] == 6
    assert "compute_spend_cents" in ptt_res.scorecard["track"]
    assert "net_cognitive_roi_cents" in ptt_res.scorecard["track"]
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
