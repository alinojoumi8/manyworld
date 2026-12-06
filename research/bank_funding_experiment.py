"""Provider-free paired Semantics 25 bank cash funding experiment."""
from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import json
from pathlib import Path

from research.export_bundle import export_bundle, validate_bundle
from research.hashing import canonical_hashes
from research.production_network_experiment import _advance, _declare, _open
from run_config import load_config
from world.replay_verify import verify_replay

PROFILE = Path(__file__).resolve().parents[1] / "runs/bank-funding-rehearsal.yaml"
DAYS = 5
AMOUNT = 150_000
PLEDGE = 15_000
QUOTE = 4000


def _script(world, baseline):
    seller, _, buyer = baseline["owners"]
    bank_id = world.store.scalar("SELECT a.bank_id FROM firms f JOIN accounts a ON a.id=f.account_id WHERE f.id=1")

    def citizen(ctx):
        actor, tick = (ctx.get("agent") or {}).get("id"), ctx["tick"]
        actions = []
        if actor == seller:
            if tick == 1:
                actions = [{"type":"set_price", "firm_id":1, "price":QUOTE}]
            elif tick == 3:
                actions = [{"type":"apply_loan", "bank_id":bank_id, "amount":AMOUNT,
                            "as_firm":True, "firm_id":1, "cash_collateral_cents":PLEDGE,
                            "purpose":"declared working capital"}]
        elif actor == buyer and tick == 2:
            actions = [{"type":"purchase_production_input", "buyer_firm_id":3,
                        "supplier_firm_id":1, "quantity":20, "unit_price_cents":QUOTE,
                        "request_key":"sale-2"}]
        return {"reasoning":"Declared bank funding experiment", "actions":actions or [{"type":"do_nothing"}]}

    def officer(ctx):
        actor = (ctx.get("agent") or {}).get("id") or ctx.get("agent_id")
        authorized = world.store.scalar("SELECT employer_id FROM agents WHERE id=?", (actor,)) == bank_id
        apps = [a for a in ctx.get("pending_loan_apps", []) if a.get("amount_cents") == AMOUNT]
        actions = [{"type":"approve_loan", "application_id":a["id"], "rate_bps":300, "term_ticks":360}
                   for a in apps] if authorized else []
        return {"reasoning":"Same underwriting request in both arms", "actions":actions or [{"type":"do_nothing"}]}

    for purpose in ("decision", "citizen", "founder"):
        world.gateway.scripted.register(purpose, citizen)
    world.gateway.scripted.register("credit_officer", officer)


def _report(world, baseline):
    s, e = world.store, world.economy
    assert e.ledger.reconcile()[0] and s.tick == DAYS
    e.production_network.check_invariants()
    receipts = [json.loads(r["payload_json"]) for r in s.query("SELECT payload_json FROM events WHERE kind='bank_underwriting' ORDER BY id")]
    declared = [r for r in receipts if r["borrower_type"] == "firm" and r["borrower_id"] == 1 and r["amount_cents"] == AMOUNT]
    if len(declared) != 1:
        raise RuntimeError(f"expected one actual declared loan decision, found {declared}; all={receipts}")
    bank = declared[0]["bank_id"]
    supplier = [dict(r) for r in s.query("SELECT * FROM supplier_orders WHERE supplier_firm_id=1 ORDER BY id")]
    if not any(r["status"] == "fulfilled" and r["quantity"] == 20 and r["unit_price_cents"] == QUOTE for r in supplier):
        raise RuntimeError("declared real operating receipt did not settle")
    return {"baseline":baseline, "decision":declared[0], "supplier_orders":supplier,
            "bank_closing":e.bank.funding_snapshot(bank),
            "bank_status":e.bank.get(bank)["status"],
            "liquidity_support": [json.loads(r["payload_json"]) for r in s.query(
                "SELECT payload_json FROM events WHERE kind='bank_capital_liquidity_support' ORDER BY id")],
            "loans":[dict(r) for r in s.query("SELECT * FROM loans ORDER BY id")],
            "firm_closing_cash_cents": e.ledger.balance(e.firms.get(1)["account_id"]),
            "firm_status":e.firms.get(1)["status"],
            "produced_units":s.scalar("SELECT COALESCE(SUM(produced_units),0) FROM production_batches"),
            "paid_provider_cost_usd":float(s.scalar("SELECT COALESCE(SUM(cost_usd),0) FROM llm_calls") or 0)}


def run(output):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    cfg = load_config(PROFILE)
    arms = {}
    for regime in ("reserves_only", "capital_supplemented"):
        root = output / regime
        root.mkdir()
        config = copy.deepcopy(cfg)
        config["bank_funding"]["regime"] = regime
        config["checkpoint_dir"] = str(root / "checkpoints")
        path = root / "world.db"
        world = _open(path, config)
        try:
            baseline = _declare(world)
            _script(world, baseline)
            for _ in range(3):
                _advance(world)
            asyncio.run(world.step(pause_after_phase="EXECUTION"))
            if world.store.get_meta()["active_tick"] != 4:
                raise RuntimeError("declared interruption did not persist")
        finally:
            world.close()
        world = _open(path, config)
        try:
            world.restore_prng_state()
            _script(world, baseline)
            while world.store.tick < DAYS:
                _advance(world)
            report = _report(world, baseline)
            if report["paid_provider_cost_usd"] != 0:
                raise RuntimeError("provider cost is not zero")
            report["authoritative_sha256"] = canonical_hashes(world.store)["authoritative_sha256"]
            bundle = export_bundle(world.store, root / "exports")
            report["export_contract"] = validate_bundle(bundle, database=world.store)["contract_id"]
            report["interrupted_and_resumed"] = True
            prng_state = tuple(world.store.get_meta()[field] for field in ("prng_state", "lifecycle_prng_state"))
        finally:
            world.close()
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        replay_cfg = copy.deepcopy(config)
        replay_cfg["replay_source_path"] = str(path)
        replay = _open(root / "replay.db", replay_cfg, replay=True)
        try:
            if _declare(replay) != baseline:
                raise RuntimeError("replay declaration differs")
            def unexpected_provider(_ctx):
                raise RuntimeError("recorded replay must not call a provider")
            for purpose in list(replay.gateway.scripted.policies):
                replay.gateway.scripted.register(purpose, unexpected_provider)
            while replay.store.tick < DAYS:
                _advance(replay)
            proof = verify_replay(path, replay.store.path)
            if not proof["exact"]:
                raise RuntimeError(f"recorded funding replay differs: {proof['differences']}")
            if tuple(replay.store.get_meta()[field] for field in ("prng_state", "lifecycle_prng_state")) != prng_state:
                raise RuntimeError("recorded funding replay PRNG checkpoint states differ")
            report["replay_exact"] = True
            report["replay_prng_exact"] = True
        finally:
            replay.close()
        if hashlib.sha256(path.read_bytes()).hexdigest() != before:
            raise RuntimeError("replay modified recorded source")
        report["source_sha256"] = before
        arms[regime] = report
    control, treatment = arms["reserves_only"], arms["capital_supplemented"]
    if control["baseline"] != treatment["baseline"]:
        raise RuntimeError("paired initial states differ")
    if control["decision"]["reason"] != "insufficient_reserves" or treatment["decision"]["reason"] != "approved":
        raise RuntimeError(f"funding contrast absent: {control['decision']}, {treatment['decision']}")
    for key, value in control["decision"].items():
        if key not in ("regime", "reason") and treatment["decision"].get(key) != value:
            raise RuntimeError(f"pre-approval underwriting inputs differ: {key}")
    if (control["bank_status"] != "open" or treatment["bank_status"] != "open"
            or not treatment["liquidity_support"] or control["liquidity_support"]):
        raise RuntimeError("declared nightly capital-funded liquidity response absent")
    if treatment["firm_closing_cash_cents"] - control["firm_closing_cash_cents"] != AMOUNT:
        raise RuntimeError("loan proceeds do not match the controlled firm cash difference")
    result = {"claim":"paired provider-free controlled bank cash funding mechanics only",
              "seed":cfg["seed"], "ticks":DAYS, "varying_term":"capital cash funding permitted or prohibited",
              "arms":arms, "limitations":["One synthetic local firm and bank; no empirical prediction.",
                   "Short horizon ends before maturity, so default and repayment are covered by separate stress tests.",
                   "No production response is asserted; this study isolates the credit and liquidity cash movements.",
                   "Capital refers to cash wallet, not regulatory equity; no endogenous money creation."]}
    (output / "comparison.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    result = run(parser.parse_args().output)
    print(json.dumps({name:arm["decision"] for name,arm in result["arms"].items()}, indent=2))
