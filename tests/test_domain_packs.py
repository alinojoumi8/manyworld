"""Tests for composable Domain Packs and the opt-in Estates Pack."""
from __future__ import annotations

import asyncio
import random

import pytest

from agents.prompts import ContextBuilder
from engine.actions import ActionExecutor
from engine.core import Economy
from engine.ledger import Leg, SYS_EXTERNAL
from engine.packs import (
    BaseDomainPack,
    ESTATE_MODULE_ATTRS,
    PackActionSpec,
    PackMigration,
    PackPhaseHooks,
    PackProjectionSpec,
    PackRegistrationError,
    PackRegistry,
)
from engine.store import Store
from run_config import load_config
from world.bootstrap import open_run


class PredictionMarketPack(BaseDomainPack):
    """Standalone third-party Domain Pack requiring zero edits to core kernel files."""

    name = "prediction_markets"
    version = "0.1.0"
    depends_on = ("banking",)
    enabled_by_default = True

    def __init__(self) -> None:
        self.hook_log: list[tuple[str, int]] = []
        self.escrow_account_id: int | None = None

    def migrations(self):
        return (
            PackMigration(
                version="001_create_pm_tables",
                description="Create prediction market tables",
                sql="""
                CREATE TABLE IF NOT EXISTS pm_markets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    question TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open',
                    created_tick INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pm_bets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    market_id INTEGER NOT NULL REFERENCES pm_markets(id),
                    agent_id INTEGER NOT NULL,
                    side TEXT NOT NULL,
                    stake_cents INTEGER NOT NULL,
                    tick INTEGER NOT NULL
                );
                """,
            ),
        )

    def wire(self, economy, config, *, enabled: bool) -> None:
        economy.prediction_markets = self
        if not enabled:
            return
        row = economy.store.query_one(
            "SELECT id FROM accounts WHERE owner_type='system' AND label='pack:pm_escrow'"
        )
        if row is not None:
            self.escrow_account_id = int(row["id"])

    def _ensure_escrow(self, economy) -> int:
        if self.escrow_account_id is None:
            self.escrow_account_id = economy.ledger.create_account(
                "system", None, "escrow", label="pack:pm_escrow", is_external=False, tick=0
            )
        return self.escrow_account_id

    @staticmethod
    def _validate_bet(payload: dict) -> dict:
        market_id = int(payload.get("market_id", 0))
        stake_cents = int(payload.get("stake_cents", 0))
        side = str(payload.get("side", "")).strip().lower()
        if market_id <= 0:
            raise ValueError("market_id must be a positive integer")
        if side not in {"yes", "no"}:
            raise ValueError("side must be 'yes' or 'no'")
        if stake_cents <= 0:
            raise ValueError("stake_cents must be positive")
        return {"market_id": market_id, "side": side, "stake_cents": stake_cents}

    def _handle_bet(self, economy, tick: int, actor_id: int, action: dict, phase: str) -> dict:
        market = economy.store.query_one(
            "SELECT id, status FROM pm_markets WHERE id=?", (action["market_id"],)
        )
        if not market or market["status"] != "open":
            return {"ok": False, "reason": "prediction market not open"}
        acct = economy.ledger.agent_checking_id(actor_id)
        if acct is None or economy.ledger.balance(acct) < action["stake_cents"]:
            return {"ok": False, "reason": "insufficient funds for prediction bet"}
        escrow = self._ensure_escrow(economy)
        economy.ledger.post(
            tick,
            "pm_bet_stake",
            [
                Leg(acct, -action["stake_cents"], "prediction bet stake"),
                Leg(escrow, action["stake_cents"], "prediction market escrow"),
            ],
            memo=f"pm market {action['market_id']} {action['side']}",
        )
        bet_id = economy.store.insert(
            "pm_bets",
            market_id=action["market_id"],
            agent_id=actor_id,
            side=action["side"],
            stake_cents=action["stake_cents"],
            tick=tick,
        )
        economy.store.log_event(
            tick,
            "pm_bet_placed",
            {"bet_id": bet_id, "market_id": action["market_id"], "side": action["side"], "stake_cents": action["stake_cents"]},
            phase=phase,
            subject_type="agent",
            subject_id=actor_id,
            importance=1.5,
        )
        return {"ok": True, "bet_id": bet_id}

    def actions(self):
        return (
            PackActionSpec(
                action_type="place_pm_bet",
                handler=self._handle_bet,
                validator=self._validate_bet,
                description="Stake checking balance on a binary prediction market.",
                prompt_signature="place_pm_bet{market_id,side,stake_cents}",
            ),
        )

    def _on_init(self, economy) -> None:
        self._ensure_escrow(economy)
        if not economy.store.scalar("SELECT COUNT(*) FROM pm_markets", default=0):
            economy.store.insert(
                "pm_markets", question="Will policy rate stay above 400bps?", status="open", created_tick=0
            )
        self.hook_log.append(("initialize", 0))

    def _on_night_close(self, economy, tick: int) -> None:
        self.hook_log.append(("night_close", tick))

    def _on_finalize(self, economy, tick: int) -> None:
        self.hook_log.append(("finalize", tick))

    def phase_hooks(self):
        return PackPhaseHooks(
            on_initialize=self._on_init,
            on_night_close=self._on_night_close,
            on_finalize=self._on_finalize,
        )

    def build_context_slice(self, economy, agent_row, tick: int, context) -> dict:
        markets = [
            dict(r) for r in economy.store.query(
                "SELECT id, question, status FROM pm_markets WHERE status='open' ORDER BY id"
            )
        ]
        return {"prediction_markets": markets} if markets else {}

    def render_prompt_slice(self, context) -> tuple[str, str]:
        markets = context.get("prediction_markets")
        if not markets:
            return ("", "")
        return (
            "Prediction market action: place_pm_bet{market_id,side,stake_cents}.",
            f"[PREDICTION MARKETS] {len(markets)} open market(s).",
        )

    def projections(self):
        return (
            PackProjectionSpec(
                name="prediction_markets_board",
                builder=lambda eco, tick: {
                    "tick": eco.store.tick if tick is None else int(tick),
                    "open_markets": int(
                        eco.store.scalar("SELECT COUNT(*) FROM pm_markets WHERE status='open'", default=0)
                    ),
                    "total_bets": int(eco.store.scalar("SELECT COUNT(*) FROM pm_bets", default=0)),
                    "escrow_cents": eco.ledger.balance(self.escrow_account_id) if self.escrow_account_id else 0,
                },
            ),
        )


def test_third_party_domain_pack_boots_without_modifying_kernel(tmp_path):
    cfg = load_config("runs/base.yaml")
    cfg["kernel_version"] = 2
    cfg["engine_semantics_version"] = 20
    cfg["agents"] = {"citizens": 6, "founders": 1}
    cfg["checkpoint_dir"] = str(tmp_path / "checkpoints")
    cfg["report_dir"] = str(tmp_path / "reports")

    pack = PredictionMarketPack()
    store, world, _run_id = open_run(cfg, None, None, data_dir=tmp_path, extra_packs=(pack,))
    try:
        # 1. Migration ran and is idempotent on re-run.
        assert store.scalar("SELECT COUNT(*) FROM pack_migrations WHERE pack_name='prediction_markets'") == 1
        assert world.economy.packs.apply_migrations(store) == []
        assert ("initialize", 0) in pack.hook_log

        # 2. Prompt slice injects context + system/user sections cleanly.
        citizen = store.query_one("SELECT * FROM agents WHERE kind='citizen' AND alive=1 ORDER BY id LIMIT 1")
        cid = int(citizen["id"])
        ctx = world.runtime.ctx.build(citizen, tick=1)
        assert "prediction_markets" in ctx
        sys_prompt, user_prompt = world.runtime.ctx.render_prompt(ctx)
        assert "place_pm_bet{market_id,side,stake_cents}" in sys_prompt
        assert "[PREDICTION MARKETS]" in user_prompt

        # 3. Action validator rejects invalid payload cleanly, and valid bet settles via double-entry ledger.
        executor = ActionExecutor(world.economy)
        bad = executor.execute_action(1, cid, {"type": "place_pm_bet", "market_id": 1, "side": "maybe", "stake_cents": 500})
        assert bad["ok"] is False
        assert "invalid place_pm_bet pack command" in bad["reason"]

        bal_before = world.economy.ledger.balance(int(citizen["checking_account_id"]))
        good = executor.execute_action(1, cid, {"type": "place_pm_bet", "market_id": 1, "side": "yes", "stake_cents": 500})
        assert good["ok"] is True
        assert world.economy.ledger.balance(int(citizen["checking_account_id"])) == bal_before - 500

        # 4. Tick execution runs pack hooks and preserves full ledger reconciliation.
        asyncio.run(world.step())
        assert ("night_close", 1) in pack.hook_log
        assert ("finalize", 1) in pack.hook_log
        ok, diag = world.economy.ledger.reconcile()
        assert ok, diag

        # 5. Pack read projection reflects committed state.
        board = world.economy.packs.build_projection("prediction_markets_board", world.economy)
        assert board["open_markets"] == 1
        assert board["total_bets"] == 1
        assert board["escrow_cents"] == 500
    finally:
        world.close()


def test_estates_pack_opt_in_under_kernel_v2_and_enabled_in_legacy():
    # Legacy Semantics 20: EstatesPack enabled by default.
    store_legacy = Store(":memory:")
    try:
        eco_legacy = Economy(
            store_legacy,
            {"engine_semantics_version": 20, "seed": 42},
            random.Random(42),
            random.Random(43),
        )
        assert eco_legacy.packs.is_enabled("estates") is True
        assert eco_legacy.estate_cases.enabled is True
        assert eco_legacy.ledger.cash_receipt_hook is not None
    finally:
        store_legacy.close()

    # Kernel v2 default: EstatesPack is opt-in (disabled unless configured).
    store_v2 = Store(":memory:")
    try:
        eco_v2 = Economy(
            store_v2,
            {"kernel_version": 2, "engine_semantics_version": 20, "seed": 42},
            random.Random(42),
            random.Random(43),
        )
        assert eco_v2.packs.is_enabled("estates") is False
        for attr in ESTATE_MODULE_ATTRS:
            mod = getattr(eco_v2, attr)
            if hasattr(mod, "enabled"):
                assert mod.enabled is False, f"{attr} should be disabled when estates pack is off"
        assert eco_v2.ledger.cash_receipt_hook is None
        # Estate bid action is rejected cleanly when estates pack is disabled.
        executor = ActionExecutor(eco_v2)
        res = executor.execute_action(1, 1, {"type": "place_estate_property_bid", "custody_id": 1})
        assert res["ok"] is False
    finally:
        store_v2.close()

    # Kernel v2 explicit opt-in re-enables EstatesPack cleanly.
    store_v2_on = Store(":memory:")
    try:
        eco_v2_on = Economy(
            store_v2_on,
            {
                "kernel_version": 2,
                "engine_semantics_version": 20,
                "seed": 42,
                "packs": {"estates": {"enabled": True}},
            },
            random.Random(42),
            random.Random(43),
        )
        assert eco_v2_on.packs.is_enabled("estates") is True
        assert eco_v2_on.estate_cases.enabled is True
        assert eco_v2_on.ledger.cash_receipt_hook is not None
    finally:
        store_v2_on.close()


def test_pack_registry_rejects_duplicate_missing_dep_and_cycle():
    class PackA(BaseDomainPack):
        name = "pack_a"
        depends_on = ("pack_b",)

    class PackB(BaseDomainPack):
        name = "pack_b"
        depends_on = ("pack_a",)

    reg = PackRegistry({}, 20)
    reg.register(PackA())
    with pytest.raises(PackRegistrationError, match="duplicate"):
        reg.register(PackA())
    with pytest.raises(PackRegistrationError, match="unknown pack"):
        reg.ordered_packs()

    reg.register(PackB())
    with pytest.raises(PackRegistrationError, match="cyclic"):
        reg.ordered_packs()


def test_kernel_v2_disabled_estates_handles_agent_death_and_builtin_projections(tmp_path):
    """C1 + M1: death settlement works with estates disabled and every built-in projection succeeds."""
    from pathlib import Path
    from world.bootstrap import load_config
    from world.loop import World

    base_cfg_path = Path(__file__).resolve().parents[1] / "runs" / "base.yaml"
    cfg = load_config(base_cfg_path)
    cfg["kernel_version"] = 2
    cfg["engine_semantics_version"] = 20
    cfg["population"]["initial_agents"] = 18
    cfg["population"]["initial_firms"] = 3
    cfg["llm"]["provider"] = "scripted"
    cfg["packs"] = {"estates": {"enabled": False}}

    store = Store(str(tmp_path / "v2-no-estates.db"))
    store.init_run_meta("v2-no-estates", 42, cfg)
    world = World(store, cfg)
    try:
        world.initialize()
        asyncio.run(world.step())
        assert world.economy.packs.is_enabled("estates") is False
        assert world.economy.cash_estates.enabled is False
        assert world.economy.estate_cases.enabled is False

        # Every built-in pack projection executes without SQLite errors.
        for name in world.economy.packs.list_projections():
            proj = world.economy.packs.build_projection(name, world.economy)
            assert isinstance(proj, dict), name

        # Triggering death with estates disabled settles via the simple waterfall cleanly.
        victim = store.query_one(
            "SELECT id FROM agents WHERE alive=1 AND (role IS NULL OR role='') ORDER BY id LIMIT 1"
        )
        assert victim is not None
        world.economy.lifecycle.settle_death(2, int(victim["id"]), cause="natural")
        assert store.scalar("SELECT alive FROM agents WHERE id=?", (int(victim["id"]),)) == 0
        assert store.scalar("SELECT COUNT(*) FROM estate_cases", default=0) == 0
        assert store.scalar("SELECT COUNT(*) FROM cash_estates", default=0) == 0
        ok, diag = world.economy.ledger.reconcile()
        assert ok, diag
    finally:
        world.close()

    # Also verify estates_summary with estates explicitly enabled.
    cfg_on = load_config(base_cfg_path)
    cfg_on["kernel_version"] = 2
    cfg_on["engine_semantics_version"] = 20
    cfg_on["population"]["initial_agents"] = 18
    cfg_on["population"]["initial_firms"] = 3
    cfg_on["llm"]["provider"] = "scripted"
    cfg_on["packs"] = {"estates": {"enabled": True}}
    store_on = Store(str(tmp_path / "v2-estates-on.db"))
    store_on.init_run_meta("v2-estates-on", 42, cfg_on)
    world_on = World(store_on, cfg_on)
    try:
        world_on.initialize()
        for name in world_on.economy.packs.list_projections():
            proj = world_on.economy.packs.build_projection(name, world_on.economy)
            assert isinstance(proj, dict), name
        victim = store_on.query_one(
            "SELECT id FROM agents WHERE alive=1 AND (role IS NULL OR role='') ORDER BY id LIMIT 1"
        )
        world_on.economy.lifecycle.settle_death(1, int(victim["id"]), cause="natural")
        summary = world_on.economy.packs.build_projection("estates_summary", world_on.economy)
        assert summary["enabled"] is True
        assert summary["cases"] == 1
        ok, diag = world_on.economy.ledger.reconcile()
        assert ok, diag
    finally:
        world_on.close()


def test_pack_single_line_multi_sql_and_registration_guards():
    """M2 + m3: single-line multi-SQL splits cleanly; core action overrides and late registration fail."""
    class OneLineSqlPack(BaseDomainPack):
        name = "one_line_sql"
        version = "1.0.0"

        def migrations(self):
            return (
                PackMigration(
                    version="001",
                    sql=(
                        "CREATE TABLE p2_a (id INTEGER PRIMARY KEY, note TEXT DEFAULT 'a;b'); "
                        "CREATE TABLE p2_b (id INTEGER PRIMARY KEY);"
                    ),
                ),
            )

    class CoreCollisionPack(BaseDomainPack):
        name = "core_collision"
        version = "1.0.0"

        def actions(self):
            return (
                PackActionSpec(
                    action_type="transfer",
                    handler=lambda eco, tick, actor_id, action, phase: {"ok": True},
                ),
            )

    store = Store(":memory:")
    try:
        reg = PackRegistry({}, 20)
        reg.register(OneLineSqlPack())
        applied = reg.apply_migrations(store)
        assert applied == [("one_line_sql", "001")]
        assert store.query_one("SELECT 1 FROM sqlite_master WHERE name='p2_a'") is not None
        assert store.query_one("SELECT 1 FROM sqlite_master WHERE name='p2_b'") is not None

        eco = Economy(store, {"engine_semantics_version": 20, "seed": 1}, random.Random(1), random.Random(2))
        reg.wire_all(eco)
        with pytest.raises(PackRegistrationError, match="after wire_all"):
            reg.register(CoreCollisionPack())

        bad_reg = PackRegistry({}, 20)
        bad_reg.register(CoreCollisionPack())
        with pytest.raises(PackRegistrationError, match="core action type"):
            bad_reg.wire_all(eco)
    finally:
        store.close()
