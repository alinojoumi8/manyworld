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
            actual = store.query("SELECT tick,qty,price_cents FROM trades WHERE firm_id=1 ORDER BY tick,id")
            if len(actual) != 1 or actual[0]["tick"] != publication_tick + 1 or actual[0]["qty"] != 2:
                raise RuntimeError(f"expected one prior-disclosure-driven fill: {list(map(dict,actual))}")
            if any(snapshot["public_listing"]["disclosure"] for snapshot in snapshots[:publication_tick]):
                raise RuntimeError("future disclosure leaked")
            paid = store.scalar("SELECT COALESCE(SUM(cost_usd),0.0) FROM llm_calls", default=0)
            if paid:
                raise RuntimeError("provider-free contract breached")
            report = {"baseline":baseline, "publication_tick":publication_tick, "trades":list(map(dict,actual)),
                      "snapshots":snapshots, "canonical_hashes":canonical_hashes(store), "provider_cost_usd":paid}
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
    result = {"claim":"publication timing changes when a declared observer may place an order",
              "seed":config["seed"], "days":DAYS, "arms":arms,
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
