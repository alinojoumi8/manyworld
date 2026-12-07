"""Paired provider-free W8 disclosure-timing rehearsal, not a price forecast.

python -m research.firm_finance_experiment --output NEW_DIRECTORY
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from pathlib import Path

from engine.firm_finance import valuation_anchor
from research.firm_finance import firm_finance_receipt
from research.hashing import canonical_hashes
from research.production_network_experiment import _advance, _declare, _open
from run_config import load_config
from world.replay_verify import verify_replay

PROFILE = Path(__file__).resolve().parents[1] / "runs/firm-finance-rehearsal.yaml"
DAYS = 5


def _script(world, baseline, publication_tick):
    owner, _, buyer_firm_owner = baseline["owners"]
    investor = baseline["consumer"]
    quote = 4000

    def decide(ctx):
        actor, tick = ctx["agent"]["id"], ctx["tick"]
        action = None
        if actor == owner and tick == 1:
            action = {"type":"set_price", "firm_id":1, "price":quote}
        elif actor == buyer_firm_owner and tick == 2:
            action = {"type":"purchase_production_input", "buyer_firm_id":3, "supplier_firm_id":1,
                      "quantity":20, "unit_price_cents":quote, "request_key":"sale-2"}
        elif actor == owner and tick == publication_tick:
            action = {"type":"publish_disclosure", "firm_id":1, "disclosure_type":"earnings", "lookback_ticks":30}
        elif actor in (owner, investor):
            listing = next((f for f in ctx.get("listed_firms", []) if f["firm_id"] == 1), None)
            if listing and listing["disclosure"] and listing["last_price"] is None:
                anchor = valuation_anchor(listing)
                if anchor > 0:
                    action = {"type":"place_order", "firm_id":1, "side":"sell" if actor == owner else "buy",
                              "qty":2, "limit_price":anchor}
        return {"reasoning":"Declared disclosure-only decision rule", "actions":[action or {"type":"do_nothing"}]}

    for purpose in ("decision", "citizen", "founder"):
        world.gateway.scripted.register(purpose, decide)
    # Freeze non-observer economic seats. In particular the default lawyer
    # policy can otherwise independently enter the stock book and take the
    # declared investor's fill. Editorial/conversation/memory policies are
    # unchanged in both arms but cannot submit economic orders.
    for purpose in ("credit_officer", "central_banker", "vc_partner", "lawyer",
                    "exchange", "gov_official", "legislator_house", "legislator_senate",
                    "regulator", "competition_regulator", "labor_regulator", "executive",
                    "lobbyist", "permit_clerk", "judge"):
        world.gateway.scripted.register(purpose, lambda _ctx: {
            "reasoning":"Declared inactive economic seat", "actions":[{"type":"do_nothing"}]})


def run(output: Path) -> dict:
    output.mkdir(parents=True, exist_ok=False)
    config = load_config(str(PROFILE))
    arms = {}
    for name, publication_tick in (("early", 2), ("late", 4)):
        root = output / name
        root.mkdir()
        path = root / "source.db"
        world = _open(path, copy.deepcopy(config))
        try:
            baseline = _declare(world)
            _script(world, baseline, publication_tick)
            while world.store.tick < DAYS:
                _advance(world)
            store = world.store
            if not world.economy.ledger.reconcile()[0]:
                raise RuntimeError("cash ledger did not reconcile")
            snapshots = [firm_finance_receipt(store, 1, tick) for tick in range(DAYS + 1)]
            world.economy.production_network.check_invariants()
            supplier = store.query("SELECT id,tick,actor_id,buyer_firm_id,supplier_firm_id,quantity,unit_price_cents,status,transaction_id "
                                   "FROM supplier_orders WHERE request_key='sale-2' ORDER BY id")
            if len(supplier) != 1:
                raise RuntimeError("declared supplier purchase missing or duplicated")
            sale = dict(supplier[0])
            if (sale["tick"], sale["actor_id"],sale["buyer_firm_id"],sale["supplier_firm_id"],sale["quantity"],sale["unit_price_cents"],sale["status"]) != (
                    2, baseline["owners"][2], 3, 1, 20, 4000, "fulfilled") or sale["transaction_id"] is None:
                raise RuntimeError(f"declared supplier purchase did not settle: {sale}")
            actual = store.query("SELECT tick,qty,price_cents,buyer_id,seller_id,buy_order_id,sell_order_id FROM trades WHERE firm_id=1 ORDER BY tick,id")
            anchor = valuation_anchor(snapshots[publication_tick]["public_listing"])
            if len(actual) != 1:
                raise RuntimeError("expected exactly one prior-disclosure-driven fill")
            trade = actual[0]
            if (trade["tick"],trade["qty"],trade["price_cents"],trade["buyer_id"],trade["seller_id"]) != (
                    publication_tick + 1, 2, anchor, baseline["consumer"], baseline["owners"][0]):
                raise RuntimeError(f"fill not attributable to declared observer orders: {dict(trade)}")
            if store.scalar("SELECT COUNT(*) FROM orders WHERE firm_id=1") != 2:
                raise RuntimeError("unexpected non-observer stock order")
            for order_id, actor, side in ((trade["buy_order_id"],baseline["consumer"],"buy"),(trade["sell_order_id"],baseline["owners"][0],"sell")):
                order = store.query_one("SELECT firm_id,agent_id,tick,side,qty,limit_price_cents,status FROM orders WHERE id=?", (order_id,))
                if order is None or tuple(order) != (1, actor, publication_tick+1, side, 2, anchor, "filled"):
                    raise RuntimeError("disclosure-driven accepted order does not match the recorded fill")
            if any(snapshot["public_listing"]["disclosure"] for snapshot in snapshots[:publication_tick]):
                raise RuntimeError("future disclosure leaked")
            paid = store.scalar("SELECT COALESCE(SUM(cost_usd),0.0) FROM llm_calls", default=0)
            if paid or store.scalar("SELECT COUNT(*) FROM llm_calls WHERE provider<>'scripted'"):
                raise RuntimeError("provider-free contract breached")
            report = {"baseline":baseline, "publication_tick":publication_tick, "trades":list(map(dict,actual)),
                      "snapshots":snapshots, "supplier_purchase":sale, "canonical_hashes":canonical_hashes(store), "provider_cost_usd":paid}
            prng_state = tuple(store.get_meta()[key] for key in ("prng_state", "lifecycle_prng_state"))
        finally:
            world.close()
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        replay_cfg = {**copy.deepcopy(config), "replay_source_path":str(path)}
        replay = _open(root / "replay.db", replay_cfg, replay=True)
        try:
            if _declare(replay) != baseline:
                raise RuntimeError("initial state differs during replay")
            def unexpected_provider(_ctx):
                raise RuntimeError("recorded replay must not call any provider")
            for purpose in list(replay.gateway.scripted.policies):
                replay.gateway.scripted.register(purpose, unexpected_provider)
            while replay.store.tick < DAYS:
                _advance(replay)
            proof = verify_replay(path, replay.store.path)
            if not proof["exact"] or tuple(replay.store.get_meta()[key] for key in ("prng_state", "lifecycle_prng_state")) != prng_state:
                raise RuntimeError("recorded disclosure replay differs")
        finally:
            replay.close()
        if hashlib.sha256(path.read_bytes()).hexdigest() != before:
            raise RuntimeError("recorded disclosure source was modified")
        report.update(replay_exact=True, replay_prng_exact=True, source_sha256=before)
        arms[name] = report
    if arms["early"]["baseline"] != arms["late"]["baseline"]:
        raise RuntimeError("paired declaration differs")
    published = [arm["snapshots"][arm["publication_tick"]]["public_listing"] for arm in arms.values()]
    if (valuation_anchor(published[0]) != valuation_anchor(published[1])
            or published[0]["disclosure"]["facts"] != published[1]["disclosure"]["facts"]):
        raise RuntimeError("paired publication changed the disclosed signal")
    result = {"claim":"publication timing changes when a declared observer may place an order",
              "seed":config["seed"], "days":DAYS, "arms":arms,
              "background_policy":"non-observer economic seats decline all actions; identical editorial and conversation policies",
              "limitations":["One deterministic synthetic fixture; not causal empirical evidence.",
                             "Declared cash per share is a heuristic, not an intrinsic value.",
                             "Daily matching only; no intraday, HFT, or total-return claims."]}
    (output / "comparison.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    result = run(parser.parse_args().output)
    print(json.dumps({name:arm["trades"] for name,arm in result["arms"].items()}, indent=2))
