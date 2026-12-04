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


def test_open_run_strict_replay_overrides_source_fuzzy_flag(tmp_path):
    """M4: opening replay without --allow-fuzzy-replay forces strict mode even if source stored True."""
    from pathlib import Path
    from world.bootstrap import load_config, open_run

    cfg = load_config(Path(__file__).resolve().parents[1] / "runs" / "base.yaml")
    cfg["population"]["initial_agents"] = 12
    cfg["population"]["initial_firms"] = 2
    cfg["llm"]["provider"] = "scripted"
    cfg["llm"]["allow_compatibility_fallback"] = True
    src_store, src_world, src_id = open_run(cfg, None, None, data_dir=tmp_path)
    try:
        asyncio.run(src_world.step())
    finally:
        src_world.close()

    rep_store, rep_world, _ = open_run(
        {"llm": {}}, None, src_id, data_dir=tmp_path, allow_compatibility_fallback=False
    )
    try:
        assert rep_world.gateway.allow_compatibility_fallback is False
    finally:
        rep_world.close()


def test_governor_zero_cost_reserve_and_repair_followup_budget_cap(tmp_path):
    """M3 + m5: zero-cost reserve honors bucket policy, repair cannot overshoot cap, no double-count."""
    from llm.adapters import Adapter, AdapterResult
    from llm.budget import Governor
    from llm.gateway import Gateway

    store = Store(str(tmp_path / "gov-cap.db"))
    try:
        gov = Governor(store, {"cap_usd": 1.0, "helper_reserve_usd": 0.0})
        assert gov.can_spend(0.0, "hermes_selection") is False
        with pytest.raises(BudgetExceeded):
            gov.reserve_cost(0.0, "hermes_selection")

        # Out-of-order _record_cost_locked after SQLite sweep must not double-count.
        c1 = store.insert(
            "llm_calls", tick=1, agent_id=1, role="citizen", provider="mock", model="m",
            purpose="decision", cache_key="k1", request_json="{}", response_json="{}",
            in_tokens=1, out_tokens=1, cached=0, cost_usd=0.25, latency_ms=1, created_at="now",
        )
        assert abs(gov.total_spend() - 0.25) < 1e-9
        gov.record_cost(c1, 0.25, "decision")
        assert abs(gov.total_spend() - 0.25) < 1e-9

        # Repair follow-up must raise BudgetExceeded instead of overshooting world_budget.
        class BadJsonAdapter(Adapter):
            def __init__(self):
                self.calls = 0

            async def complete(self, model, messages, *, max_tokens, temperature, cache_key=None, **kwargs):
                self.calls += 1
                return AdapterResult(text="not json at all", in_tokens=10_000, out_tokens=10_000)

        cfg = {
            "engine_semantics_version": 20,
            "budget": {
                "cap_usd": 0.03,
                "oracle_reserve_usd": 0.0,
                "report_reserve_usd": 0.0,
                "helper_reserve_usd": 0.0,
            },
            "llm": {
                "default_route": {"provider": "scripted", "model": "cheap-m"},
                "pricing": {"cheap-m": {"in": 1.0, "out": 1.0, "cache": 0.0}},
            },
        }
        store2 = Store(str(tmp_path / "gov-repair.db"))
        try:
            gw = Gateway(store2, cfg)
            adapter = BadJsonAdapter()
            gw.adapters["badjson"] = adapter
            gw.default_route = {"provider": "badjson", "model": "cheap-m"}
            req = LLMRequest(
                role="citizen", purpose="decision", system="sys", user="usr",
                agent_id=1, tick=1, max_tokens=100,
            )
            with pytest.raises(BudgetExceeded):
                asyncio.run(gw.complete(req, schema_hint='{"actions": []}'))
            assert adapter.calls == 1
            assert gw.governor.world_spend() <= 0.03 + 1e-9
            assert gw.governor.reserved_spend() == 0.0
        finally:
            store2.close()
    finally:
        store.close()


def test_utility_citizen_decision_handles_list_skills_none_traits_zero_cash_sell_and_ipo():
    """M5: list skills, None traits, zero-cash shareholder sells, and IPO bids work cleanly."""
    # None traits must not crash.
    p_none = calibrate_utility_params(
        {"risk_tolerance": None, "age": None, "dependents": None},
        {},
        {"run_threshold": None, "skills": None},
    )
    assert 0.05 <= p_none.risk_tolerance <= 0.95

    # Real CognitionEconomy skills list affects career_ambition.
    p_no_skills = calibrate_utility_params({"risk_tolerance": 0.5, "age": 30}, {}, {"skills": []})
    p_skilled = calibrate_utility_params(
        {"risk_tolerance": 0.5, "age": 30},
        {},
        {"skills": [{"skill_key": "coding", "level": 5}, {"skill_key": "finance", "level": 5}]},
    )
    assert p_skilled.career_ambition > p_no_skills.career_ambition

    # Zero-cash shareholder can still sell shares when bearish.
    sell_ctx = {
        "tick": 5,
        "rng_seed": 77,
        "periphery_policy_mode": "utility_v2",
        "portfolio_day": True,
        "agent": {"id": 3, "age": 40, "dependents": 0, "risk_tolerance": 0.3, "health": "healthy"},
        "banks": [{"id": 1, "status": "open", "confidence_signal": "stable"}],
        "beliefs": {"trust:bank:1": 0.7, "sentiment": -0.8},
        "heard": [],
        "news": [],
        "prices": [],
        "listed_firms": [{"firm_id": 10, "last_price": 5_000}],
        "state": {"checking_balance": 0, "savings_balance": 0, "bank_id": 1, "employed": True, "shares": {"10": 4}},
    }
    sell_dec = utility_citizen_decision(sell_ctx)
    sell_orders = [a for a in sell_dec["actions"] if a["type"] == "place_order" and a["side"] == "sell"]
    assert len(sell_orders) == 1

    # Cash-rich citizen submits IPO bids when affordable offerings exist.
    ipo_ctx = {
        **sell_ctx,
        "beliefs": {"trust:bank:1": 0.7, "sentiment": 0.4},
        "ipo_offerings": [{"offering_id": 2, "reserve_price": 1_000}],
        "listed_firms": [],
        "state": {"checking_balance": 50_000, "savings_balance": 0, "bank_id": 1, "employed": True, "shares": {}},
    }
    ipo_dec = utility_citizen_decision(ipo_ctx)
    assert any(a["type"] == "place_ipo_bid" for a in ipo_dec["actions"])


def test_utility_consumption_probe_reports_zero_affordable_when_budget_below_price():
    """PR #150 Codex P2 regression: consumption_probe must report 0 affordable units when
    discretionary_cash >= price but budget < price (matching the actual buy_goods guard)."""
    ctx = {
        "rng_seed": 42,
        "periphery_policy_mode": "utility_v2",
        "agent": {"id": 5, "age": 55, "dependents": 2, "risk_tolerance": 0.1, "health": "healthy"},
        "banks": [{"id": 1, "status": "open", "confidence_signal": "strong"}],
        "beliefs": {"trust:bank:1": 0.85, "sentiment": 0.1},
        "heard": [],
        "news": [],
        "prices": [{"firm_id": 1, "product": "bread", "price": 1_000, "inventory": 20}],
        "state": {"checking_balance": 5_000, "savings_balance": 0, "bank_id": 1, "employed": True, "shares": {}},
    }
    probe = {}
    decision = utility_citizen_decision(ctx, consumption_probe=probe)
    assert probe["reference_price_cents"] == 1_000
    assert 0 < probe["budget_cents"] < 1_000
    assert probe["affordable_units"] == 0
    assert probe["affordability_limited_units"] == 8
    assert not any(a["type"] == "buy_goods" for a in decision["actions"])

    # When budget >= price, affordable_units matches floor(budget / price) capped at 8 and buys.
    rich_ctx = {
        **ctx,
        "state": {"checking_balance": 20_000, "savings_balance": 0, "bank_id": 1, "employed": True, "shares": {}},
    }
    rich_probe = {}
    rich_decision = utility_citizen_decision(rich_ctx, consumption_probe=rich_probe)
    assert rich_probe["budget_cents"] >= 1_000
    assert rich_probe["affordable_units"] == min(8, rich_probe["budget_cents"] // 1_000)
    assert rich_probe["affordable_units"] >= 1
    assert any(a["type"] == "buy_goods" for a in rich_decision["actions"])
