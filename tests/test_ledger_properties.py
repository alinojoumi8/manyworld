"""Hypothesis property tests for double-entry ledger conservation & non-negativity."""
from __future__ import annotations

import random

import pytest
from hypothesis import given, settings, strategies as st

from engine.core import Economy
from engine.ledger import Ledger, LedgerError, Leg, SYS_EXTERNAL
from engine.store import Store


def _fresh_ledger(*, enforce_non_negative: bool = True, allow_negative_equity: bool = False):
    store = Store(":memory:")
    ledger = Ledger(
        store,
        enforce_non_negative_balances=enforce_non_negative,
        allow_negative_equity=allow_negative_equity,
    )
    ledger.ensure_system_account(SYS_EXTERNAL, currency_code="USD")
    ledger.ensure_system_account(SYS_EXTERNAL, currency_code="EUR")
    return store, ledger


def _db_snapshot(store: Store) -> dict:
    return {
        "accounts": store.query_tuples("SELECT id, balance_cents FROM accounts ORDER BY id"),
        "txns": store.query_tuples("SELECT id, kind, currency_code FROM transactions ORDER BY id"),
        "entries": store.query_tuples(
            "SELECT id, txn_id, account_id, delta_cents FROM ledger_entries ORDER BY id"
        ),
    }


@settings(max_examples=40, deadline=None)
@given(
    endowments=st.lists(st.integers(min_value=0, max_value=500_000), min_size=3, max_size=6),
    ops=st.lists(
        st.tuples(
            st.sampled_from(["post", "transfer", "batch", "pair_batch"]),
            st.integers(min_value=0, max_value=5),
            st.integers(min_value=0, max_value=5),
            st.integers(min_value=1, max_value=100_000),
        ),
        min_size=1,
        max_size=20,
    ),
)
def test_ledger_conservation_and_non_negative_invariant(endowments, ops):
    store, ledger = _fresh_ledger(enforce_non_negative=True)
    try:
        accts = [
            ledger.create_account(
                "agent", idx + 1, "checking",
                label=f"acct:{idx}", opening_cents=amt, tick=0, currency_code="USD",
            )
            for idx, amt in enumerate(endowments)
        ]
        n = len(accts)
        for step, (mode, i_raw, j_raw, amt) in enumerate(ops, start=1):
            src = accts[i_raw % n]
            dst = accts[j_raw % n]
            if src == dst:
                dst = accts[(i_raw + 1) % n]
            src_bal = ledger.balance(src)
            snap_before = _db_snapshot(store)
            expect_reject = amt > src_bal

            if mode == "post":
                call = lambda: ledger.post(
                    step, "prop_post", [Leg(src, -amt), Leg(dst, amt)], memo="prop"
                )
            elif mode == "transfer":
                call = lambda: ledger.transfer(step, src, dst, amt, kind="prop_xfer")
            elif mode == "batch":
                call = lambda: ledger.post_batch(
                    step, [("prop_batch", [Leg(src, -amt), Leg(dst, amt)], "b")]
                )
            else:
                call = lambda: ledger.post_pair_transfers_batch(
                    step, "prop_pair", [(dst, src, amt)], memo="p"
                )

            if expect_reject:
                with pytest.raises(LedgerError, match="negative balance rejected"):
                    call()
                assert _db_snapshot(store) == snap_before
            else:
                call()

            ok, diag = ledger.reconcile()
            assert ok, diag
            assert diag["conserved"] is True
            assert diag["grand_sum_cents"] == 0
            assert diag["account_mismatches"] == []
            assert diag["negative_non_external_accounts"] == []
            for aid in accts:
                assert ledger.balance(aid) >= 0
    finally:
        store.close()


@settings(max_examples=35, deadline=None)
@given(
    opening=st.integers(min_value=100, max_value=50_000),
    overdraft_extra=st.integers(min_value=1, max_value=50_000),
    imbalance=st.integers(min_value=1, max_value=10_000),
)
def test_unbalanced_and_mid_batch_overdrafts_roll_back_atomically(
    opening, overdraft_extra, imbalance
):
    store, ledger = _fresh_ledger(enforce_non_negative=True)
    try:
        a = ledger.create_account("agent", 1, "checking", opening_cents=opening, tick=0)
        b = ledger.create_account("agent", 2, "checking", opening_cents=opening, tick=0)
        eur = ledger.create_account(
            "agent", 3, "checking", opening_cents=opening, tick=0, currency_code="EUR"
        )
        snap = _db_snapshot(store)

        # 1. Unbalanced single-currency transaction fails atomically.
        with pytest.raises(LedgerError, match="unbalanced"):
            ledger.post(1, "bad", [Leg(a, -opening), Leg(b, opening + imbalance)])
        assert _db_snapshot(store) == snap

        # 2. Cross-currency unbalanced transaction fails atomically.
        with pytest.raises(LedgerError, match="unbalanced"):
            ledger.post(1, "bad_fx", [Leg(a, -100), Leg(eur, 100)])
        assert _db_snapshot(store) == snap

        # 3. Mid-batch overdraft (dipping negative in txn 1 before txn 2 replenishes)
        #    MUST be rejected and roll back the entire batch.
        overdraft = opening + overdraft_extra
        with pytest.raises(LedgerError, match="negative balance rejected"):
            ledger.post_batch(
                1,
                [
                    ("dip", [Leg(a, -overdraft), Leg(b, overdraft)], "dip"),
                    ("replenish", [Leg(b, -overdraft), Leg(a, overdraft)], "rep"),
                ],
            )
        assert _db_snapshot(store) == snap

        # 4. Same mid-batch overdraft on post_pair_transfers_batch rolls back atomically.
        with pytest.raises(LedgerError, match="negative balance rejected"):
            ledger.post_pair_transfers_batch(
                1, "pair_dip", [(b, a, overdraft), (a, b, overdraft)]
            )
        assert _db_snapshot(store) == snap

        # 5. Negative opening balance on a non-external account is rejected with zero rows added.
        with pytest.raises(LedgerError, match="negative opening balance"):
            ledger.create_account("agent", 4, "checking", opening_cents=-50, tick=1)
        assert _db_snapshot(store) == snap

        ok, diag = ledger.reconcile()
        assert ok, diag
    finally:
        store.close()


def test_reconcile_detects_corrupted_negative_non_external_balance():
    store, ledger = _fresh_ledger(enforce_non_negative=True, allow_negative_equity=False)
    try:
        acct = ledger.create_account("agent", 1, "checking", opening_cents=500, tick=0)
        eq = ledger.create_account("bank", 1, "equity", opening_cents=500, tick=0)
        ext = ledger.system_account(SYS_EXTERNAL)
        # External account is legally negative after funding non-external endowments.
        assert ledger.balance(ext) == -1000
        ok, diag = ledger.reconcile()
        assert ok and diag["non_negative_enforced"] is True
        assert diag["negative_non_external_accounts"] == []

        # Bypass enforcement with a raw non-enforced ledger to inject negative non-external state.
        raw_ledger = Ledger(store, enforce_non_negative_balances=False)
        raw_ledger.post(1, "corrupt_debit", [Leg(acct, -700), Leg(ext, 700)])
        raw_ledger.post(1, "equity_loss", [Leg(eq, -700), Leg(ext, 700)])

        ok_strict, diag_strict = ledger.reconcile()
        assert ok_strict is False
        neg_ids = {row["account_id"] for row in diag_strict["negative_non_external_accounts"]}
        assert neg_ids == {acct, eq}

        # With allow_negative_equity=True, checking negative still fails reconcile.
        equity_permissive = Ledger(
            store, enforce_non_negative_balances=True, allow_negative_equity=True
        )
        ok_perm, diag_perm = equity_permissive.reconcile()
        assert ok_perm is False
        assert [r["account_id"] for r in diag_perm["negative_non_external_accounts"]] == [acct]
    finally:
        store.close()


def test_kernel_v2_enables_non_negative_balances_by_default():
    store = Store(":memory:")
    try:
        cfg = {"kernel_version": 2, "engine_semantics_version": 20, "seed": 42}
        eco = Economy(store, cfg, random.Random(42), random.Random(43))
        eco.ensure_system_accounts()
        assert eco.ledger.enforce_non_negative_balances is True
        acct = eco.ledger.create_account("agent", 1, "checking", opening_cents=100, tick=0)
        ext = eco.ledger.system_account(SYS_EXTERNAL)
        with pytest.raises(LedgerError, match="negative balance rejected"):
            eco.ledger.post(1, "overdraw", [Leg(acct, -250), Leg(ext, 250)])
    finally:
        store.close()


def test_kernel_v2_lolr_cross_bank_clearing_and_create_account_atomicity(tmp_path):
    """C2 + C4 + M6 + m4: LOLR, cross-bank clearing overdraft, insolvent write-off, atomic create_account."""
    from pathlib import Path
    from world.bootstrap import load_config
    from world.loop import World

    cfg = load_config(Path(__file__).resolve().parents[1] / "runs" / "base.yaml")
    cfg["kernel_version"] = 2
    cfg["engine_semantics_version"] = 20
    cfg["population"]["initial_agents"] = 16
    cfg["population"]["initial_firms"] = 2
    cfg["llm"]["provider"] = "scripted"
    store = Store(str(tmp_path / "v2-banking.db"))
    world = World(store, cfg)
    try:
        world.initialize()
        eco = world.economy
        # C2: central_bank_reserve is external base-money issuer in Kernel v2 -> LOLR succeeds.
        cb_res = eco.central_bank_reserve_acct("USD")
        assert cb_res is not None
        banks = store.query("SELECT * FROM banks WHERE status='open' ORDER BY id")
        assert len(banks) >= 2
        b1, b2 = banks[0], banks[1]
        ok_lolr = eco.bank.attempt_liquidity_support(
            1, int(b1["id"]), 50_000, cb_res, lolr_decider=lambda *_: True
        )
        assert ok_lolr is True

        # C4: cross-bank deposit transfer larger than bank 1's reserves settles cleanly via clearing_payable.
        res1 = eco.bank.reserves(int(b1["id"]))
        src = eco.ledger.create_account(
            "agent", 9001, "checking", bank_id=int(b1["id"]), opening_cents=res1 + 25_000, tick=1
        )
        dst = eco.ledger.create_account(
            "agent", 9002, "checking", bank_id=int(b2["id"]), opening_cents=0, tick=1
        )
        eco.ledger.transfer(1, src, dst, res1 + 10_000, kind="transfer", memo="large cross-bank")
        assert eco.bank.reserves(int(b1["id"])) == 0
        assert eco.bank.clearing_overdraft_cents(int(b1["id"])) == 10_000
        ok, diag = eco.ledger.reconcile()
        assert ok, diag

        # Settling via LOLR clears the clearing_payable overdraft back to 0.
        eco.bank.attempt_liquidity_support(
            1, int(b1["id"]), 10_000, cb_res, lolr_decider=lambda *_: True
        )
        assert eco.bank.clearing_overdraft_cents(int(b1["id"])) == 0
        ok, diag = eco.ledger.reconcile()
        assert ok, diag

        # m4: create_account rolls back cleanly if opening endowment post fails.
        before_count = int(store.scalar("SELECT COUNT(*) FROM accounts", default=0))
        strict_ledger = Ledger(store, enforce_non_negative_balances=True, allow_negative_equity=False)
        non_ext_src = strict_ledger.create_account("system", None, "escrow", label="sys:tiny_non_ext", is_external=False, tick=1)
        assert non_ext_src > 0
        count_after_setup = int(store.scalar("SELECT COUNT(*) FROM accounts", default=0))
        assert count_after_setup == before_count + 1
        with pytest.raises(LedgerError, match="negative balance rejected"):
            strict_ledger.create_account(
                "agent", 9003, "checking", opening_cents=500, funding_label="sys:tiny_non_ext", tick=1
            )
        assert int(store.scalar("SELECT COUNT(*) FROM accounts", default=0)) == count_after_setup
    finally:
        world.close()


def test_kernel_v2_clearing_overdraft_estate_receipts_and_solvency_request(tmp_path):
    """PR #150 Codex P1+P2 regressions: clearing_payable legs reconcile in estate/award validators
    and clearing overdraft is subtracted from net_reserves in request_liquidity_support()."""
    from pathlib import Path
    from world.bootstrap import load_config
    from world.loop import World

    cfg = load_config(Path(__file__).resolve().parents[1] / "runs" / "base.yaml")
    cfg["kernel_version"] = 2
    cfg["engine_semantics_version"] = 20
    cfg["packs"] = {"estates": True}
    cfg["population"]["initial_agents"] = 16
    cfg["population"]["initial_firms"] = 2
    cfg["llm"]["provider"] = "scripted"
    store = Store(str(tmp_path / "v2-estate-clearing.db"))
    world = World(store, cfg)
    try:
        world.initialize()
        eco = world.economy
        banks = store.query("SELECT * FROM banks WHERE status='open' ORDER BY id")
        assert len(banks) >= 2
        b1_id, b2_id = int(banks[0]["id"]), int(banks[1]["id"])
        b1_res_acct = int(banks[0]["reserve_account_id"])
        b2_res_acct = int(banks[1]["reserve_account_id"])

        # Pick living agents at bank 1 and bank 2 so cross-bank inheritance triggers clearing_payable.
        b1_agents = store.query(
            "SELECT a.id, acc.id AS acct_id FROM agents a "
            "JOIN accounts acc ON acc.owner_type='agent' AND acc.owner_id=a.id "
            "AND acc.kind='checking' AND acc.bank_id=? "
            "WHERE a.alive=1 ORDER BY a.id",
            (b1_id,),
        )
        b2_agents = store.query(
            "SELECT a.id, acc.id AS acct_id FROM agents a "
            "JOIN accounts acc ON acc.owner_type='agent' AND acc.owner_id=a.id "
            "AND acc.kind='checking' AND acc.bank_id=? "
            "WHERE a.alive=1 ORDER BY a.id",
            (b2_id,),
        )
        assert len(b1_agents) >= 2 and len(b2_agents) >= 1
        dec1_id, dec1_acct = int(b1_agents[0]["id"]), int(b1_agents[0]["acct_id"])
        dec2_id, dec2_acct = int(b1_agents[1]["id"]), int(b1_agents[1]["acct_id"])
        heir_id, heir_acct = int(b2_agents[0]["id"]), int(b2_agents[0]["acct_id"])

        # Ensure dec1 and dec2 have enough cash (> 2_500) and drain b1 reserves down to 500
        # so dec1's settlement splits (from_reserve=-500, clearing_payable=-overdraft) and
        # dec2's settlement has avail=0 (100% clearing_payable).
        cb_res = eco.central_bank_reserve_acct("USD")
        assert cb_res is not None
        for acct_id in (dec1_acct, dec2_acct):
            bal = eco.ledger.balance(acct_id)
            if bal < 2_500:
                eco.ledger.transfer(1, cb_res, acct_id, 2_500 - bal, kind="mint", memo="test fund")
        res_now = eco.bank.reserves(b1_id)
        if res_now > 500:
            eco.ledger.transfer(1, b1_res_acct, b2_res_acct, res_now - 500, kind="interbank_loan", memo="drain")
        assert eco.bank.reserves(b1_id) == 500

        # 1) Semantics 20 EstateCases.open cross-bank partial reserve + clearing_payable split.
        dec1_cash = eco.ledger.balance(dec1_acct)
        assert dec1_cash >= 2_500
        store.insert(
            "parent_child_relations",
            parent_agent_id=dec1_id,
            child_agent_id=heir_id,
            formed_tick=0,
            provenance="scheduled_birth",
        )
        eco.estate_cases.open(1, dec1_id)
        assert eco.bank.reserves(b1_id) == 0
        assert eco.bank.clearing_overdraft_cents(b1_id) >= dec1_cash - 500
        eco.estate_cases.check_invariants()

        # 2) Semantics 20 EstateCases.open cross-bank 100% clearing_payable split (avail == 0).
        store.insert(
            "parent_child_relations",
            parent_agent_id=dec2_id,
            child_agent_id=heir_id,
            formed_tick=0,
            provenance="scheduled_birth",
        )
        eco.estate_cases.open(1, dec2_id)
        eco.estate_cases.check_invariants()

        # 2b) Semantics 19 CashEstates.settle cross-bank partial reserve + clearing_payable split.
        cfg19 = load_config(Path(__file__).resolve().parents[1] / "runs" / "base.yaml")
        cfg19["kernel_version"] = 2
        cfg19["engine_semantics_version"] = 19
        cfg19["packs"] = {"estates": True}
        cfg19["population"]["initial_agents"] = 12
        cfg19["population"]["initial_firms"] = 2
        cfg19["llm"]["provider"] = "scripted"
        store19 = Store(str(tmp_path / "v2-s19-estate-clearing.db"))
        world19 = World(store19, cfg19)
        try:
            world19.initialize()
            eco19 = world19.economy
            banks19 = store19.query("SELECT * FROM banks WHERE status='open' ORDER BY id")
            s19_b1, s19_b2 = int(banks19[0]["id"]), int(banks19[1]["id"])
            s19_a1 = store19.query_one(
                "SELECT a.id, acc.id AS acct_id FROM agents a "
                "JOIN accounts acc ON acc.owner_type='agent' AND acc.owner_id=a.id "
                "AND acc.kind='checking' AND acc.bank_id=? WHERE a.alive=1 ORDER BY a.id LIMIT 1",
                (s19_b1,),
            )
            s19_a2 = store19.query_one(
                "SELECT a.id FROM agents a "
                "JOIN accounts acc ON acc.owner_type='agent' AND acc.owner_id=a.id "
                "AND acc.kind='checking' AND acc.bank_id=? WHERE a.alive=1 ORDER BY a.id LIMIT 1",
                (s19_b2,),
            )
            assert s19_a1 is not None and s19_a2 is not None
            cb19 = eco19.central_bank_reserve_acct("USD")
            assert cb19 is not None
            bal19 = eco19.ledger.balance(int(s19_a1["acct_id"]))
            if bal19 < 2_500:
                eco19.ledger.transfer(1, cb19, int(s19_a1["acct_id"]), 2_500 - bal19, kind="mint")
            r19 = eco19.bank.reserves(s19_b1)
            if r19 > 500:
                eco19.ledger.transfer(
                    1,
                    int(banks19[0]["reserve_account_id"]),
                    int(banks19[1]["reserve_account_id"]),
                    r19 - 500,
                    kind="interbank_loan",
                )
            eco19.cash_estates.settle(1, int(s19_a1["id"]), heir_id=int(s19_a2["id"]))
            assert eco19.bank.clearing_overdraft_cents(s19_b1) > 0
            eco19.cash_estates.check_invariants()
        finally:
            world19.close()

        # 3) Direct transfer_matches_legs negative checks: legacy ledger & tampered splits must fail.
        src_row = store.query_one("SELECT * FROM accounts WHERE id=?", (dec1_acct,))
        dst_row = store.query_one("SELECT * FROM accounts WHERE id=?", (heir_acct,))
        clearing_id = eco.ledger._bank_clearing_payable(b1_id, "USD")
        assert clearing_id is not None
        valid_split = {
            dec1_acct: -2_500,
            heir_acct: 2_500,
            b1_res_acct: -500,
            clearing_id: -2_000,
            b2_res_acct: 2_500,
        }
        assert eco.ledger.transfer_matches_legs(valid_split, src_row, dst_row, 2_500) is True
        # Legacy ledger (enforce_non_negative_balances=False) must still reject split legs.
        legacy_ledger = Ledger(store, enforce_non_negative_balances=False)
        assert legacy_ledger.transfer_matches_legs(valid_split, src_row, dst_row, 2_500) is False
        # Tampered overdraft (mismatching avail + overdraft != amount) must be rejected.
        tampered_split = dict(valid_split)
        tampered_split[clearing_id] = -1_900
        tampered_split[b1_res_acct] = -500
        assert eco.ledger.transfer_matches_legs(tampered_split, src_row, dst_row, 2_500) is False
        # Extra unrelated account leg must be rejected.
        extra_leg_split = dict(valid_split)
        extra_leg_split[cb_res] = 1
        assert eco.ledger.transfer_matches_legs(extra_leg_split, src_row, dst_row, 2_500) is False

        # 4) P2: request_liquidity_support must subtract clearing_overdraft_cents from reserves_cents
        # when computing persisted net_reserves and solvency.
        overdraft = eco.bank.clearing_overdraft_cents(b1_id)
        assert overdraft > 0
        deposits = eco.bank.deposits(b1_id)
        loans = eco.bank.outstanding_loans(b1_id)
        # Ensure (0 + loan_assets) >= deposits while (0 - overdraft + loan_assets) < deposits.
        target_loans = deposits + (overdraft // 2)
        if loans < target_loans:
            store.insert(
                "loans",
                bank_id=b1_id,
                borrower_type="agent",
                borrower_id=heir_id,
                principal_cents=target_loans - loans,
                outstanding_cents=target_loans - loans,
                rate_bps=500,
                term_ticks=30,
                origin_tick=1,
                payment_cents=1_000,
                payment_interval_ticks=30,
                next_due_tick=31,
                missed_payments=0,
                collateral_json="{}",
                purpose="test",
                status="active",
            )
        elif loans > target_loans:
            # Top up a deposit at b1 so deposits sits cleanly between net_reserves+loans and reserves+loans.
            need_dep = (loans - deposits) + (overdraft // 2)
            eco.ledger.transfer(1, cb_res, eco.ledger.create_account("agent", 9999, "checking", bank_id=b1_id), need_dep, kind="mint")
        raw_reserves = eco.bank.reserves(b1_id)
        deposits = eco.bank.deposits(b1_id)
        loans = eco.bank.outstanding_loans(b1_id)
        assert raw_reserves == 0
        assert (raw_reserves + loans) >= deposits
        assert (raw_reserves - overdraft + loans) < deposits

        req_id = eco.bank.request_liquidity_support(
            1, b1_id, overdraft, phase="NIGHT_CLOSE", source="test_clearing_solvency"
        )
        req = eco.bank.pending_liquidity_request(req_id)
        assert req is not None
        assert req["reserves_cents"] == -overdraft
        assert req["solvent"] is False

        ok, diag = eco.ledger.reconcile()
        assert ok, diag
    finally:
        world.close()
