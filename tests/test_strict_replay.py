"""Tests for strict replay default, Kernel v2 fail-closed semantics, atomic
pre-flight budget reservation, and utility-parameterized periphery policies.
"""
from __future__ import annotations

import asyncio
import json
import random

import pytest

from agents.policies import (
    calibrate_utility_params,
    citizen_decision,
    utility_citizen_decision,
)
from engine.core import Economy
from engine.legacy_replay import (
    LEGACY_SEMANTICS_BOUNDARY,
    legacy_replay_metadata,
    resolve_legacy_semantics_version,
)
from engine.semantics import (
    UnsupportedEngineSemantics,
    require_semantics_version,
    semantics_version,
)
from engine.store import Store
from llm.adapters import Adapter, AdapterResult
from llm.budget import BudgetExceeded
from llm.gateway import Gateway, LLMRequest, ProviderUnavailable
from run_config import load_config
from world.bootstrap import open_run, replay_headless
from world.replay_verify import verify_replay


def test_strict_replay_default_rejects_compatibility_fallback_and_opt_in_succeeds(tmp_path):
    cfg = load_config("runs/base.yaml")
    cfg["engine_semantics_version"] = 20
    cfg["agents"] = {"citizens": 6, "founders": 1}
    cfg["checkpoint_dir"] = str(tmp_path / "checkpoints")
    cfg["report_dir"] = str(tmp_path / "reports")

    src_dir = tmp_path / "src"
    store, world, src_id = open_run(cfg, None, None, data_dir=src_dir)
    try:
        asyncio.run(world.run(max_ticks=2))
        call_count = int(store.scalar("SELECT COUNT(*) FROM llm_calls", default=0))
        assert call_count > 0
        # Perturb one recorded cache_key so exact-key lookup misses while
        # (tick, agent_id, role, purpose) still matches for fuzzy fallback.
        first_id = int(store.scalar("SELECT id FROM llm_calls ORDER BY id LIMIT 1"))
        store.execute("UPDATE llm_calls SET cache_key='mutated-legacy-key' WHERE id=?", (first_id,))
        store.commit()
    finally:
        world.close()

    source_db = src_dir / f"{src_id}.db"

    # 1. Default strict replay MUST fail closed (no silent fuzzy fallback).
    strict_dir = tmp_path / "strict_replay"
    r_store, r_world, _ = open_run(
        {}, None, src_id, data_dir=strict_dir, replay_source_dir=src_dir
    )
    try:
        assert r_world.gateway.allow_compatibility_fallback is False
        asyncio.run(r_world.run(max_ticks=2))
        # World catches ProviderUnavailable and pauses visibly on missing cache key.
        assert r_world.last_pause_reason is not None
        assert "stored response missing for cache key" in str(r_world.last_pause_reason)
    finally:
        r_world.close()

    # 2. Explicit opt-in (--allow-fuzzy-replay / allow_compatibility_fallback=True)
    #    replays through the fallback AND counts it in receipts.
    fuzzy_dir = tmp_path / "fuzzy_replay"
    f_store, f_world, _ = open_run(
        {}, None, src_id, data_dir=fuzzy_dir, replay_source_dir=src_dir,
        allow_compatibility_fallback=True,
    )
    try:
        assert f_world.gateway.allow_compatibility_fallback is True
        asyncio.run(replay_headless(f_world, 2))
        stats = f_world.gateway.replay_execution_stats()
        assert stats["compatibility_fallback_count"] == 1
        assert stats["compatibility_fallback_matches"] == 1
        assert stats["allow_compatibility_fallback"] is True

        # Strict verify_replay() fails whenever compatibility_fallback_count > 0!
        strict_proof = verify_replay(source_db, f_store.path)
        assert strict_proof["compatibility_fallback_count"] == 1
        assert strict_proof["allow_compatibility_fallback"] is False
        assert strict_proof["exact"] is False
        assert "llm_calls.compatibility_fallback" in strict_proof["differences"]

        # Opt-in verify_replay() succeeds while transparently publishing the count.
        fuzzy_proof = verify_replay(source_db, f_store.path, allow_compatibility_fallback=True)
        assert fuzzy_proof["compatibility_fallback_count"] == 1
        assert fuzzy_proof["allow_compatibility_fallback"] is True
        assert fuzzy_proof["exact"] is True, fuzzy_proof["differences"]
    finally:
        f_world.close()


def test_kernel_v2_fails_closed_when_engine_semantics_version_missing(tmp_path):
    v2_missing = {"kernel_version": 2, "seed": 42}
    with pytest.raises(UnsupportedEngineSemantics, match="missing required engine_semantics_version"):
        semantics_version(v2_missing, default=2)
    with pytest.raises(UnsupportedEngineSemantics, match="missing required engine_semantics_version"):
        require_semantics_version(v2_missing)
    with pytest.raises(UnsupportedEngineSemantics):
        resolve_legacy_semantics_version(v2_missing, default=1)
    with pytest.raises(UnsupportedEngineSemantics):
        open_run(v2_missing, None, None, data_dir=tmp_path)

    store = Store(":memory:")
    try:
        with pytest.raises(UnsupportedEngineSemantics):
            Economy(store, v2_missing, random.Random(1), random.Random(2))
    finally:
        store.close()

    # Legacy boundary remains explicit and replayable for Semantics 1-20.
    legacy_cfg = {"seed": 42}
    assert resolve_legacy_semantics_version(legacy_cfg, default=1) == 1
    meta = legacy_replay_metadata({"engine_semantics_version": 5})
    assert meta["boundary"] == LEGACY_SEMANTICS_BOUNDARY
    assert meta["engine_semantics_version"] == 5


def test_governor_atomic_preflight_reservation_prevents_concurrent_overshoot():
    class SlowPaidAdapter(Adapter):
        name = "mock"

        def __init__(self, *, fail_once: bool = False):
            self.calls = 0
            self.fail_once = fail_once

        async def complete(self, model, messages, **kwargs):
            self.calls += 1
            await asyncio.sleep(0.03)
            if self.fail_once and self.calls == 1:
                raise RuntimeError("transient test failure")
            return AdapterResult(
                text=json.dumps({"reasoning": "ok", "actions": [{"type": "do_nothing"}]}),
                in_tokens=1_000,
                out_tokens=500,
                cached_in_tokens=0,
                raw={"mock": True},
            )

    store = Store(":memory:")
    try:
        # Tight world cap: cap_usd=$0.25, oracle_reserve=$0.05 -> world_budget=$0.20.
        # Pricing below produces est_cost ~= $0.045 per call, so at most 4 concurrent
        # calls may be admitted simultaneously; the rest MUST raise BudgetExceeded
        # instead of racing past $0.20.
        cfg = {
            "seed": 1,
            "engine_semantics_version": 20,
            "budget": {
                "cap_usd": 0.25,
                "oracle_reserve_usd": 0.05,
            },
            "llm": {
                "default_route": {"provider": "mock", "model": "priced-mock"},
                "pricing": {"priced-mock": {"in": 10.0, "out": 20.0, "cache": 0.0}},
                "provider_retries": 0,
            },
        }
        store.init_run_meta("budget-race", 1, cfg)
        gw = Gateway(store, cfg)
        adapter = SlowPaidAdapter()
        gw.adapters["mock"] = adapter

        async def run_burst():
            reqs = [
                LLMRequest(
                    role="citizen",
                    purpose="decision",
                    system="s" * 500,
                    user=f"agent {i} " + ("u" * 500),
                    agent_id=i,
                    tick=1,
                    max_tokens=500,
                )
                for i in range(1, 11)
            ]
            return await asyncio.gather(
                *(gw.complete(req) for req in reqs), return_exceptions=True
            )

        outcomes = asyncio.run(run_burst())
        successes = [o for o in outcomes if not isinstance(o, BaseException)]
        rejected = [o for o in outcomes if isinstance(o, BudgetExceeded)]

        assert len(successes) >= 1
        assert len(rejected) >= 1
        assert len(successes) + len(rejected) == 10
        # World spend must NEVER overshoot the $0.05 world budget!
        assert gw.governor.world_spend() <= gw.governor.world_budget + 1e-9
        assert gw.governor.reserved_spend() == 0.0

        # Verify failed call releases its pre-flight reservation cleanly.
        gw.adapters["mock"] = SlowPaidAdapter(fail_once=True)
        # Raise cap slightly so one more call fits, then fail it.
        gw.governor.cap_usd = 1.0
        with pytest.raises(ProviderUnavailable):
            asyncio.run(
                gw.complete(
                    LLMRequest(
                        role="citizen", purpose="decision", system="s", user="fail",
                        agent_id=99, tick=2, max_tokens=200,
                    )
                )
            )
        assert gw.governor.reserved_spend() == 0.0
    finally:
        store.close()


def test_utility_periphery_policy_heterogeneity_and_determinism():
    base_ctx = {
        "rng_seed": 12345,
        "periphery_policy_mode": "utility_v2",
        "run_threshold": 0.35,
        "banks": [
            {"id": 1, "status": "open", "reserve_ratio": 0.08, "confidence_signal": "strained"},
            {"id": 2, "status": "open", "reserve_ratio": 0.25, "confidence_signal": "strong"},
        ],
        "beliefs": {"trust:bank:1": 0.42, "trust:bank:2": 0.72, "sentiment": 0.1},
        "heard": [],
        "news": [],
        "prices": [{"firm_id": 1, "product": "bread", "price": 500, "inventory": 50}],
        "insurance_offer": {"premium": 1_000},
        "state": {"checking_balance": 20_000, "savings_balance": 10_000, "bank_id": 1, "employed": True, "shares": {}},
    }

    cautious_ctx = {
        **base_ctx,
        "agent": {"id": 1, "age": 58, "dependents": 2, "risk_tolerance": 0.12, "health": "healthy"},
    }
    bold_ctx = {
        **base_ctx,
        "agent": {"id": 2, "age": 24, "dependents": 0, "risk_tolerance": 0.88, "health": "healthy"},
    }

    cautious_params = calibrate_utility_params(cautious_ctx["agent"], cautious_ctx["state"], cautious_ctx)
    bold_params = calibrate_utility_params(bold_ctx["agent"], bold_ctx["state"], bold_ctx)

    assert cautious_params.liquidity_buffer_ratio > bold_params.liquidity_buffer_ratio
    assert cautious_params.trust_decay_rate > bold_params.trust_decay_rate
    assert cautious_params.bank_run_threshold > bold_params.bank_run_threshold
    assert bold_params.career_ambition > cautious_params.career_ambition

    # Under identical strained bank trust (0.42), cautious agent pulls deposits
    # while bold agent stays put and buys goods — realistic staggered cascades!
    d_cautious_1 = citizen_decision(cautious_ctx)
    d_cautious_2 = utility_citizen_decision(cautious_ctx)
    d_bold = citizen_decision(bold_ctx)

    assert d_cautious_1 == d_cautious_2  # 100% deterministic
    cautious_types = [a["type"] for a in d_cautious_1["actions"]]
    bold_types = [a["type"] for a in d_bold["actions"]]
    assert "move_deposits" in cautious_types
    assert "move_deposits" not in bold_types
    assert "buy_goods" in bold_types
