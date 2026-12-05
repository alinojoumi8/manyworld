"""Phase 3B (MW-50) verification: Parallel Counterfactual Studio, DuckDB/Parquet lake & 20-seed R21 rehearsal."""
from __future__ import annotations

import json
import os
from pathlib import Path

import duckdb
import pytest

from research.counterfactual_studio import (
    REPLAY_PROOFS_SCHEMA,
    STUDIO_BUNDLE_SCHEMA,
    STUDIO_SUMMARY_SCHEMA,
    ArmSpec,
    CounterfactualStudySpec,
    SpendApprovalRequiredError,
    build_spec_from_preset,
    run_counterfactual_study,
    studio_presets,
    verify_studio_bundle,
)


def test_spend_boundary_blocks_paid_llm_providers_without_explicit_approval(tmp_path: Path):
    """Execution boundary: paid external providers cannot run without explicit spend approval."""
    spec_openai = CounterfactualStudySpec(
        study_id="blocked-openai-study",
        title="Blocked Paid Study",
        seeds=(1, 2),
        ticks=3,
        arms=(ArmSpec(name="control", is_baseline=True),),
        common_overrides={"llm": {"provider": "openai", "model": "gpt-4o"}},
    )
    with pytest.raises(SpendApprovalRequiredError, match="openai"):
        run_counterfactual_study(spec_openai, output_dir=tmp_path / "out1")

    spec_nested = CounterfactualStudySpec(
        study_id="blocked-anthropic-policy",
        title="Blocked Nested Policy Provider",
        seeds=(1, 2),
        ticks=3,
        arms=(
            ArmSpec(name="control", is_baseline=True),
            ArmSpec(
                name="paid_arm",
                config_overrides={
                    "llm": {
                        "decision_policy": {
                            "primary": {"provider": "anthropic", "model": "claude-sonnet"}
                        }
                    }
                },
            ),
        ),
        allow_paid_providers=True,
        spend_approval_token="tok-123",
        max_spend_usd=5.0,
    )
    with pytest.raises(SpendApprovalRequiredError, match="anthropic"):
        run_counterfactual_study(spec_nested, output_dir=tmp_path / "out2")

    # Gateway routing keys (default_route / routes / tier_routes) must also be caught.
    spec_routes = CounterfactualStudySpec(
        study_id="blocked-gateway-routes",
        title="Blocked Gateway Routes",
        seeds=(1, 2),
        ticks=3,
        arms=(
            ArmSpec(name="control", is_baseline=True),
            ArmSpec(
                name="routed_arm",
                config_overrides={
                    "llm": {
                        "default_route": {"provider": "google", "model": "gemini-2.5-flash"},
                        "routes": {"news": {"provider": "openai", "model": "gpt-4o-mini"}},
                    }
                },
            ),
        ),
    )
    with pytest.raises(SpendApprovalRequiredError, match="google"):
        run_counterfactual_study(spec_routes, output_dir=tmp_path / "out3")


def test_parallel_studio_parquet_rollup_matches_sqlite_and_detects_tampering(tmp_path: Path):
    """Acceptance #2 & #3: DuckDB/Parquet rollups match raw SQLite exactly and tamper fails closed."""
    spec = build_spec_from_preset(
        "bank-rumor-coupling",
        study_id="rumor-studio-verify",
        seeds=3,
        ticks=7,
        max_workers=2,
        population_size=16,
    )
    progress_events: list[tuple[int, int]] = []
    bundle_dir = tmp_path / "rumor-bundle"
    result = run_counterfactual_study(
        spec,
        output_dir=bundle_dir,
        progress_callback=lambda done, total, _row: progress_events.append((done, total)),
    )

    assert len(progress_events) == 6
    assert progress_events[-1] == (6, 6)

    manifest = result["manifest"]
    summary = result["summary"]
    proofs = result["replay_proofs"]

    assert manifest["schema"] == STUDIO_BUNDLE_SCHEMA
    assert summary["schema"] == STUDIO_SUMMARY_SCHEMA
    assert proofs["schema"] == REPLAY_PROOFS_SCHEMA
    assert manifest["counts"]["total_cells"] == 6
    assert manifest["counts"]["replay_verified_cells"] == 6
    assert manifest["counts"]["reconciled_cells"] == 6
    assert manifest["counts"]["eligible_cells"] == 6
    assert manifest["execution_boundary"]["total_spend_usd"] == 0.0
    assert len(manifest["design_commitment_sha256"]) == 64
    assert len(manifest["bundle_sha256"]) == 64

    # All 4 Parquet tables exist and are queryable directly with DuckDB.
    for tbl in ("cells", "macro_series", "entity_balances", "events_summary"):
        pq_path = bundle_dir / "parquet" / f"{tbl}.parquet"
        assert pq_path.is_file()
        assert manifest["parquet_tables"][tbl]["rows"] > 0

    # Paired counterfactual shows genuine negative Bank 1 deposit/reserve impact from Day 4 rumor.
    dep_effect = summary["paired_effects"]["metrics"]["bank_deposits:1"]["coupled_rumor_cascade"][
        "paired_effect"
    ]
    assert dep_effect["status"] == "estimated"
    assert dep_effect["n_pairs"] == 3
    assert dep_effect["mean_difference"] < 0

    # Real bank-run withdrawal signal captured in coupled arm emergence diagnostics,
    # and pairwise comparison uses a single consistent observable panel across both arms.
    coupled_em = summary["emergence"]["by_arm"]["coupled_rumor_cascade"]
    assert coupled_em["n_seeds"] == 3
    assert coupled_em["mean_bank_withdrawal_gamma"] is not None
    pw = summary["emergence"]["pairwise_vs_baseline"]["coupled_rumor_cascade"]
    assert pw["panel"] == "bank_withdrawal"
    assert set(pw["by_panel"].keys()) == {"bank_withdrawal", "economic_activity"}

    # Fan-chart series populated across ticks 0..7 (genesis + 7 steps) for both arms.
    fan_dep = summary["fan_series"]["bank_deposits:1"]
    assert len(fan_dep["uncoupled_control"]) == 8
    assert len(fan_dep["coupled_rumor_cascade"]) == 8
    assert fan_dep["uncoupled_control"][0]["tick"] == 0
    assert fan_dep["uncoupled_control"][-1]["tick"] == 7

    # Offline verifier confirms exact SHA-256, replay proofs, AND exact DuckDB/Parquet vs SQLite match!
    verified = verify_studio_bundle(bundle_dir, verify_sqlite_rollups=True)
    assert verified["ok"] is True, verified["errors"]
    assert verified["parquet_tables_checked"] == 4
    assert verified["replay_verified_cells"] == 6
    assert verified["reconciled_cells"] == 6
    assert verified["sqlite_rollups_checked"] is True

    # Report artifacts exist and cite matching core_evidence_sha256 (not mismatched provisional bundle hash).
    md_text = (bundle_dir / "report.md").read_text(encoding="utf-8")
    csv_text = (bundle_dir / "report.csv").read_text(encoding="utf-8")
    assert manifest["design_commitment_sha256"] in md_text
    assert manifest["core_evidence_sha256"] in md_text
    assert "Core Evidence SHA-256" in md_text
    assert "bank_deposits:1" in csv_text

    # Tamper test 0: modifying a bound replay-receipt.json must fail replay proof verification!
    first_proof = proofs["proofs"][0]
    receipt_path = bundle_dir / first_proof["replay_receipt_rel"]
    orig_receipt = receipt_path.read_bytes()
    receipt_path.write_bytes(orig_receipt + b"\n")
    tampered_receipt = verify_studio_bundle(bundle_dir, verify_sqlite_rollups=False)
    assert tampered_receipt["ok"] is False
    assert tampered_receipt["replay_verified_cells"] == 5
    assert any("replay_receipt sha256 mismatch" in err for err in tampered_receipt["errors"])
    receipt_path.write_bytes(orig_receipt)

    # Tamper test 1: modifying a Parquet file must fail verification closed!
    macro_pq = bundle_dir / "parquet" / "macro_series.parquet"
    original_pq = macro_pq.read_bytes()
    macro_pq.write_bytes(original_pq + b"\x00")
    tampered_pq = verify_studio_bundle(bundle_dir, verify_sqlite_rollups=False)
    assert tampered_pq["ok"] is False
    assert any("parquet sha256 mismatch" in err for err in tampered_pq["errors"])
    macro_pq.write_bytes(original_pq)

    # Tamper test 2: altering manifest without recomputing bundle_sha256 must fail closed!
    manifest_path = bundle_dir / "study-manifest.json"
    bad_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    bad_manifest["title"] = "Tampered Study Title"
    manifest_path.write_text(json.dumps(bad_manifest), encoding="utf-8")
    tampered_manifest = verify_studio_bundle(bundle_dir, verify_sqlite_rollups=False)
    assert tampered_manifest["ok"] is False
    assert any("bundle_sha256 mismatch" in err for err in tampered_manifest["errors"])


def test_twenty_seed_r21_calibration_rehearsal(tmp_path: Path):
    """Validation gate (MW-50): 20-seed real-U.S. R21 multi-arm rehearsal with exact DuckDB/Parquet & replay proofs."""
    assert "r21-fiscal-stimulus" in studio_presets()
    workers = min(8, max(2, os.cpu_count() or 2))
    spec = build_spec_from_preset(
        "r21-fiscal-stimulus",
        study_id="r21-20seed-rehearsal",
        seeds=20,
        ticks=5,
        max_workers=workers,
        population_size=16,
    )
    bundle_dir = tmp_path / "r21-20seed-bundle"
    result = run_counterfactual_study(spec, output_dir=bundle_dir)

    manifest = result["manifest"]
    summary = result["summary"]

    # 20 seeds x 2 arms = 40 isolated parallel worlds, all reconciled and replay-verified.
    assert manifest["counts"]["seeds"] == 20
    assert manifest["counts"]["arms"] == 2
    assert manifest["counts"]["total_cells"] == 40
    assert manifest["counts"]["completed_cells"] == 40
    assert manifest["counts"]["eligible_cells"] == 40
    assert manifest["counts"]["replay_verified_cells"] == 40
    assert manifest["counts"]["reconciled_cells"] == 40

    # Real-U.S. R21 SCF/SUSB calibration provenance across all 20 unique seeds!
    r21 = summary["r21_calibration"]
    assert r21["enabled"] is True
    assert r21["seeds_calibrated"] == 20
    assert r21["mean_real_us_composite"] < r21["mean_synthetic_composite"]
    assert r21["seeds_beating_synthetic"] >= 15

    # Paired bootstrap treatment effects across all 20 matched seed pairs.
    gov_eff = summary["paired_effects"]["metrics"]["gov_balance"]["household_relief"][
        "paired_effect"
    ]
    assert gov_eff["status"] == "estimated"
    assert gov_eff["n_pairs"] == 20
    assert gov_eff["ci95_bootstrap"] is not None

    # DuckDB direct query on cells.parquet confirms all 40 rows & R21 composite distances.
    con = duckdb.connect(":memory:")
    try:
        cnt = con.execute(
            "SELECT COUNT(*) FROM read_parquet(?)",
            [str(bundle_dir / "parquet" / "cells.parquet")],
        ).fetchone()
        assert cnt is not None and cnt[0] == 40
    finally:
        con.close()

    # Full offline verification including raw SQLite cross-check across all 40 databases!
    verified = verify_studio_bundle(bundle_dir, verify_sqlite_rollups=True)
    assert verified["ok"] is True, verified["errors"]
    assert verified["total_cells"] == 40
    assert verified["replay_verified_cells"] == 40
    assert verified["reconciled_cells"] == 40
    assert verified["sqlite_rollups_checked"] is True


def test_local_operator_studio_api_lifecycle_and_security_guards(tmp_path: Path):
    """Local operator Studio API enforces CSRF, blocks paid providers, runs & verifies a study."""
    import asyncio
    import time
    from fastapi.testclient import TestClient
    from engine.store import Store
    from run_config import load_config
    from server.app import create_app
    from world.loop import World

    cfg = load_config("runs/base.yaml")
    cfg["population"] = {"size": 12}
    cfg["operator_research"] = {
        "enabled": True,
        "studio_root": str(tmp_path / "studio-bundles"),
    }
    db_path = tmp_path / "local-world.db"
    store = Store(str(db_path))
    store.init_run_meta("studio-api-run", 11, cfg)
    world = World(store, cfg)
    world.initialize()
    asyncio.run(world.run(max_ticks=2))
    store.commit()

    try:
        app = create_app(world)
        with TestClient(app) as client:
            sess = client.get("/api/v2/operator/session")
            assert sess.status_code == 200
            csrf = sess.json()["csrf_token"]
            headers = {"X-CSRF-Token": csrf}
            qs = "run_id=studio-api-run&tick=live"

            # 1. Missing CSRF is rejected with 403.
            assert client.get(f"/api/v2/operator/research/studio/presets?{qs}").status_code == 403

            # 2. Presets and limits advertise paid_providers_allowed=False.
            presets_resp = client.get(
                f"/api/v2/operator/research/studio/presets?{qs}", headers=headers
            )
            assert presets_resp.status_code == 200
            pdata = presets_resp.json()
            assert pdata["limits"]["paid_providers_allowed"] is False
            assert len(pdata["presets"]) >= 3

            # 3. Paid external provider attempt via HTTP is rejected with 403 immediately.
            paid_resp = client.post(
                f"/api/v2/operator/research/studio/run?{qs}",
                headers=headers,
                json={
                    "preset_id": "pay-to-think-cognitive-gap",
                    "study_id": "blocked-http-paid",
                    "seeds": 2,
                    "ticks": 3,
                    "max_workers": 1,
                    "population_size": 12,
                    "arms": [
                        {"name": "control", "is_baseline": True},
                        {
                            "name": "paid",
                            "config_overrides": {"llm": {"provider": "openai"}},
                        },
                    ],
                },
            )
            assert paid_resp.status_code == 403

            # 4. Launch a deterministic 2-seed x 2-arm study and poll to completion.
            run_resp = client.post(
                f"/api/v2/operator/research/studio/run?{qs}",
                headers=headers,
                json={
                    "preset_id": "pay-to-think-cognitive-gap",
                    "study_id": "api-smoke-study",
                    "seeds": 2,
                    "ticks": 4,
                    "max_workers": 2,
                    "population_size": 12,
                },
            )
            assert run_resp.status_code == 202, run_resp.text
            job_id = run_resp.json()["job"]["job_id"]

            deadline = time.monotonic() + 120.0
            final_job = None
            while time.monotonic() < deadline:
                jr = client.get(
                    f"/api/v2/operator/research/studio/jobs/{job_id}?{qs}", headers=headers
                )
                assert jr.status_code == 200
                final_job = jr.json()["job"]
                if final_job["status"] in {"completed", "failed"}:
                    break
                time.sleep(0.3)
            assert final_job is not None
            assert final_job["status"] == "completed", final_job

            # 5. Catalog, detail, cryptographic verification & exports work cleanly.
            cat = client.get(f"/api/v2/operator/research/studio/studies?{qs}", headers=headers)
            assert cat.status_code == 200
            assert any(s["study_id"] == "api-smoke-study" for s in cat.json()["studies"])

            det = client.get(
                f"/api/v2/operator/research/studio/studies/api-smoke-study?{qs}", headers=headers
            )
            assert det.status_code == 200
            assert det.json()["manifest"]["counts"]["replay_verified_cells"] == 4

            ver = client.post(
                f"/api/v2/operator/research/studio/studies/api-smoke-study/verify?{qs}",
                headers=headers,
            )
            assert ver.status_code == 200
            assert ver.json()["verification"]["ok"] is True

            md = client.get(
                f"/api/v2/operator/research/studio/studies/api-smoke-study/export/report.md?{qs}",
                headers=headers,
            )
            assert md.status_code == 200
            assert "Paired Treatment Effects" in md.text
            assert "no-store" in md.headers["cache-control"]
    finally:
        world.close()
