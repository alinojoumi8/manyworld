"""Private operator receipt linking the issuer's existing financial journals.

Never feed this receipt to a trader or public projection. Historical holdings
are reconstructed from dated journals; the mutable cap table is used only as
an independent terminal check. Unsupported or missing evidence fails closed.
"""
from __future__ import annotations

from collections import Counter, defaultdict

from engine.firm_finance import CASH_FLOW_FIELDS, DEBT_KINDS, EQUITY_FUNDING_KINDS, firm_cash_flow, public_listings
from engine.store import Store, load_json
from engine.ledger import Ledger, LedgerError, SYS_GOV, SYS_LOSS
from engine.semantics import FIRM_FINANCE_SEMANTICS_VERSION, is_kernel_v2


def _assert_firm_leg(store, transaction_id, account_id, tick, kind, amount):
    row = store.query_one("SELECT tick,kind FROM transactions WHERE id=?", (transaction_id,))
    if row is None or (row["tick"], row["kind"]) != (tick, kind):
        raise ValueError(f"missing {kind} transaction {transaction_id}")
    legs = store.query("SELECT l.txn_id,l.account_id,l.delta_cents,l.tick,a.owner_type,a.owner_id,a.currency_code "
                       "FROM ledger_entries l JOIN accounts a ON a.id=l.account_id WHERE l.txn_id=?", (transaction_id,))
    currency_totals = defaultdict(int)
    for leg in legs:
        currency_totals[leg["currency_code"]] += leg["delta_cents"]
    if not legs or any(r["tick"] != tick for r in legs) or any(currency_totals.values()) or sum(r["delta_cents"] for r in legs if r["account_id"] == account_id) != amount:
        raise ValueError(f"{kind} cash mismatch: transaction {transaction_id}")
    return legs


def _owner_matches(store, account, holder_type, holder_id):
    return bool(store.scalar("SELECT 1 FROM accounts WHERE id=? AND owner_type=? AND owner_id=?", (account, holder_type, holder_id)))


def _feasible_ordered_journals(opening, journals, event_order=None):
    """Check a feasible interleaving respecting source and common event order."""
    event_order = event_order or {}
    available = opening.copy()
    streams = []
    event_tags = []
    suffix_minima = []
    infinity = float("inf")
    for table, rows in journals.items():
        tags = [event_order.get((table, index)) for index in range(len(rows))]
        if any(tag is not None for tag in tags) or any(delta < 0 for updates in rows for _, delta in updates):
            stream = []
            for updates in rows:
                net = Counter()
                for key, delta in updates:
                    net[key] += delta
                stream.append(net)
            streams.append(stream)
            event_tags.append(tags)
            suffix = [infinity] * (len(tags) + 1)
            for index in range(len(tags) - 1, -1, -1):
                suffix[index] = min(suffix[index + 1], tags[index] if tags[index] is not None else infinity)
            suffix_minima.append(suffix)
        else:
            for updates in rows:
                for key, delta in updates:
                    available[key] += delta
    end = tuple(len(stream) for stream in streams)
    start = (0,) * len(streams)
    stack = [(start, available)]
    seen = {start}
    while stack:
        offsets, balances = stack.pop()
        if offsets == end:
            return True
        # Same prefixes imply the same balances. Tagged rows must respect
        # common event IDs even when another positive journal issues shares.
        next_event = min(suffix[offset] for suffix, offset in zip(suffix_minima, offsets))
        for i, stream in enumerate(streams):
            if offsets[i] == end[i]:
                continue
            tag = event_tags[i][offsets[i]]
            if tag is not None and tag != next_event:
                continue
            updates = stream[offsets[i]]
            if any(balances[key] + delta < 0 for key, delta in updates.items()):
                continue
            next_offsets = offsets[:i] + (offsets[i] + 1,) + offsets[i+1:]
            if next_offsets not in seen:
                seen.add(next_offsets)
                next_balances = balances.copy()
                next_balances.update(updates)
                stack.append((next_offsets, next_balances))
    return False


def _assert_recorded_transfer(store, legs, source_id, target_id, amount):
    """Verify exact same-currency transfer, including allowed interbank legs."""
    source = store.query_one("SELECT * FROM accounts WHERE id=?", (source_id,))
    target = store.query_one("SELECT * FROM accounts WHERE id=?", (target_id,))
    if (source is None or target is None or source_id == target_id or amount <= 0
            or source["currency_code"] != target["currency_code"]
            or any(r["currency_code"] != source["currency_code"] for r in legs)):
        raise ValueError("invalid recorded transfer counterparties or currency")
    actual = Counter((leg["account_id"], leg["delta_cents"]) for leg in legs)
    expected = Counter([(source_id, -amount), (target_id, amount)])
    expected.update((leg.account_id, leg.delta_cents) for leg in
                    _recorded_reserve_legs(store, legs[0]["txn_id"], source_id, [(target_id, amount)]))
    if actual != expected:
        raise ValueError("recorded cash transfer does not reconcile to settlement contract")


def _recorded_reserve_legs(store, txn_id, source, payouts):
    config = load_json(store.get_meta()["config_json"], {})
    ledger_config = config.get("ledger") or {}
    validator = Ledger(store, enforce_non_negative_balances=bool(
        ledger_config.get("enforce_non_negative_balances", is_kernel_v2(config))))
    try:
        return validator.deposit_settlement_legs(source, payouts, before_txn_id=txn_id)
    except LedgerError as exc:
        raise ValueError("recorded cash transfer does not reconcile to settlement contract") from exc


def _movement_updates(store, r, firm):
    """Validate only the recorded ownership contracts implemented by this engine."""
    qty, kind = r["qty"], r["movement_type"]
    source = (r["from_holder_type"], r["from_holder_id"])
    target = (r["to_holder_type"], r["to_holder_id"])
    if qty <= 0 or target[0] not in {"agent", "system"} or (target[0] == "system" and target[1] != 0):
        raise ValueError("invalid share movement quantity or holder")
    if kind in {"founder_issuance", "ipo_primary_issuance"}:
        if source != (None, None) or target[0] != "agent":
            raise ValueError("invalid primary share issuance")
        if kind == "founder_issuance":
            if (r["reference_type"], r["reference_id"], r["tick"], target[1]) != ("firm", firm["id"], firm["founded_tick"], firm["founder_agent_id"]):
                raise ValueError("invalid founder issuance reference")
            if r["amount_cents"] < 0 or (not r["amount_cents"] and r["transaction_id"] is not None):
                raise ValueError("invalid founder capital receipt")
        elif r["reference_type"] != "ipo_bid" or r["price_cents"] is None or r["price_cents"] <= 0:
            raise ValueError("invalid IPO issuance reference")
        return [(target, qty)]
    if kind not in {"bootstrap_distribution", "estate_inheritance", "estate_unlisted_sale"}:
        raise ValueError(f"unsupported share movement type: {kind}")
    if source[0] != "agent" or source[1] is None:
        raise ValueError("invalid share transfer source")
    if kind == "bootstrap_distribution" and (target[0] != "agent" or (r["reference_type"], r["reference_id"], r["tick"], source[1]) != ("genesis", firm["id"], 0, firm["founder_agent_id"])):
        raise ValueError("invalid genesis distribution reference")
    if kind == "estate_inheritance":
        transfer = store.query_one("SELECT firm_id,tick,deceased_agent_id,beneficiary_type,beneficiary_id,qty FROM estate_share_transfers WHERE movement_id=?", (r["id"],))
        if ((r["reference_type"], r["reference_id"]) != ("deceased_agent", source[1])
                or transfer is None or (transfer["firm_id"],transfer["tick"],transfer["deceased_agent_id"],
                    transfer["beneficiary_type"],transfer["beneficiary_id"] if transfer["beneficiary_id"] is not None else 0, transfer["qty"])
                    != (firm["id"],r["tick"],source[1],target[0],target[1],qty)):
            raise ValueError("invalid estate inheritance reference or beneficiary")
    if kind == "estate_unlisted_sale":
        sale = store.query_one(
            "SELECT s.account_id,s.transaction_id,s.qty,s.tick,s.bid_id,b.buyer_agent_id,b.buyer_account_id,"
            "b.amount_cents,l.firm_id,c.deceased_agent_id FROM estate_unlisted_sales s "
            "JOIN estate_unlisted_bids b ON b.id=s.bid_id JOIN estate_security_lots l ON l.id=s.lot_id "
            "JOIN estate_cases c ON c.id=l.estate_id WHERE s.movement_id=?", (r["id"],))
        if (target[0] != "agent" or r["reference_type"] != "estate_unlisted_bid" or r["amount_cents"] <= 0
                or sale is None or (sale["bid_id"], sale["tick"],sale["firm_id"],sale["transaction_id"],sale["qty"],
                    sale["amount_cents"],sale["buyer_agent_id"],sale["deceased_agent_id"])
                    != (r["reference_id"],r["tick"],firm["id"],r["transaction_id"],qty,r["amount_cents"],target[1],source[1])):
            raise ValueError("invalid estate sale reference or consideration")
        if (not _owner_matches(store, sale["buyer_account_id"], "agent", target[1])
                or not _owner_matches(store, sale["account_id"], "agent", source[1])):
            raise ValueError("estate sale settlement account ownership mismatch")
        legs = _assert_firm_leg(store, r["transaction_id"], firm["account_id"], r["tick"], "estate_unlisted_sale", 0)
        _assert_recorded_transfer(store, legs, sale["buyer_account_id"], sale["account_id"], r["amount_cents"])
    if kind != "estate_unlisted_sale" and (r["transaction_id"] is not None or r["amount_cents"] != 0):
        raise ValueError("noncash share transfer has cash consideration")
    return [(source, -qty), (target, qty)]


def firm_finance_receipt(store, firm_id: int, tick: int) -> dict:
    """Read one consistent SQLite snapshot; never commit or alter the source."""
    with store.transaction_lock():
        if store.conn.in_transaction and not store.read_only:
            if getattr(store, "_batch_start_tick", None) is None:
                raise ValueError("firm receipt requires a tracked committed boundary")
            if store.path == ":memory:":
                raise ValueError("committed receipt unavailable during in-memory write batch")
            # A tracked writer batch can contain later mutable balances.
            # Read the actual committed WAL snapshot, not the writer's
            # tentative loan/cap-table/order rows.
            reader = Store(store.path, read_only=True)
            try:
                with reader.savepoint("read_firm_finance_receipt"):
                    return _firm_finance_receipt(reader, firm_id, tick)
            finally:
                reader.close()
        with store.savepoint("read_firm_finance_receipt"):
            return _firm_finance_receipt(store, firm_id, tick)


def _firm_finance_receipt(store, firm_id: int, tick: int) -> dict:
    meta = store.get_meta()
    if type(tick) is not int or not 0 <= tick <= store.committed_tick or (meta["active_tick"] is not None and tick >= meta["active_tick"]):
        raise ValueError("firm receipt requires a committed tick")
    config = load_json(meta["config_json"], {})
    if int(config.get("engine_semantics_version", 1)) < FIRM_FINANCE_SEMANTICS_VERSION:
        raise ValueError("firm finance receipt requires Semantics 26")
    firm = store.query_one("SELECT * FROM firms WHERE id=? AND founded_tick<=?", (firm_id, tick))
    if firm is None:
        raise ValueError("firm does not exist at requested tick")
    account = firm["account_id"]
    terminal = tick == meta["tick"] and meta["active_tick"] is None
    positions = defaultdict(int)
    daily_deltas = defaultdict(Counter)
    daily_journals = defaultdict(lambda: defaultdict(list))
    daily_event_order = defaultdict(dict)
    closing_day_journals = {True: defaultdict(list), False: defaultdict(list)}
    closing_event_order = {True: {}, False: {}}
    closing_positions = defaultdict(int)
    issuance_journal = []
    mergers = store.query("SELECT id,closed_tick,price_cents,currency_code,acquirer_firm_id FROM mergers WHERE target_firm_id=? AND closed_tick<=? ORDER BY closed_tick,id", (firm_id, tick))
    if len(mergers) > 1:
        raise ValueError("target has multiple dated merger closings")
    merger = mergers[0] if mergers else None
    merger_payload = None
    frontiers = {}
    if merger:
        receipts = store.query("SELECT id,tick,payload_json FROM events WHERE kind='merger_closed' AND tick<=? "
                               "AND (json_extract(payload_json,'$.merger_id')=? OR json_extract(payload_json,'$.target_firm_id')=?)",
                               (tick, merger["id"], firm_id))
        if len(receipts) != 1 or receipts[0]["tick"] != merger["closed_tick"]:
            raise ValueError("merger requires exactly one dated closing receipt")
        receipt = receipts[0]
        merger_payload = load_json(receipt["payload_json"], {})
        if (merger_payload.get("merger_id"), merger_payload.get("target_firm_id"), merger_payload.get("acquirer_firm_id"), merger_payload.get("price_cents")) != (
                merger["id"], firm_id, merger["acquirer_firm_id"], merger["price_cents"]):
            raise ValueError("merger closing event parties or consideration differ from agreement")
        frontiers = merger_payload.get("ownership_frontiers", {})
        if not isinstance(frontiers, dict) or set(frontiers) != {"share_movements", "funding_rounds", "trades"} or any(type(x) is not int or x < 0 for x in frontiers.values()):
            raise ValueError("merger lacks valid ownership frontiers")
        for table, frontier in frontiers.items():
            frontier_tick = store.scalar(f"SELECT tick FROM {table} WHERE id=?", (frontier,)) if frontier else 0
            if frontier_tick is None or frontier_tick > merger["closed_tick"]:
                raise ValueError("invalid merger ownership frontier")
    elif store.scalar("SELECT 1 FROM events WHERE kind='merger_closed' AND tick<=? AND json_extract(payload_json,'$.target_firm_id')=?", (tick, firm_id)):
        raise ValueError("target closing event lacks a matching merger")

    bankrupt_tick = firm["bankrupt_tick"]
    bankruptcy_events = store.query(
        "SELECT id,tick,subject_type,subject_id,payload_json FROM events WHERE kind='bankruptcy' AND tick<=? "
        "AND (json_extract(payload_json,'$.firm_id')=? OR (subject_type='firm' AND subject_id=?))",
        (store.committed_tick, firm_id, firm_id))
    if bankrupt_tick is not None and bankrupt_tick <= store.committed_tick:
        if (len(bankruptcy_events) != 1 or bankruptcy_events[0]["tick"] != bankrupt_tick
                or load_json(bankruptcy_events[0]["payload_json"], {}).get("firm_id") != firm_id):
            raise ValueError("bankruptcy date lacks matching dated event")
    elif bankruptcy_events:
        raise ValueError("bankruptcy event lacks matching dated firm closure")

    def linked_ownership_event(table, row):
        if table == "events":
            return row["id"]
        primary_event = None
        if table == "funding_rounds":
            primary_event = ("funding_round_closed", "$.funding_round_id", row["id"])
        elif table == "share_movements":
            if row["movement_type"] == "founder_issuance":
                primary_event = ("company_founded", "$.firm_id", firm_id)
            elif row["movement_type"] == "ipo_primary_issuance":
                offering = store.scalar("SELECT offering_id FROM ipo_bids WHERE id=?", (row["reference_id"],))
                primary_event = ("ipo", "$.offering_id", offering)
            elif row["movement_type"] == "estate_unlisted_sale":
                sale_event = store.query_one(
                    "SELECT e.id,e.tick,e.kind,e.payload_json,s.actor_id,s.lot_id FROM estate_unlisted_sales s JOIN events e ON e.id=s.event_id "
                    "WHERE s.movement_id=? AND json_extract(e.payload_json,'$.movement_id')=?",
                    (row["id"], row["id"]))
                if sale_event is None or (sale_event["tick"], sale_event["kind"]) != (row["tick"], "estate_unlisted_sold"):
                    raise ValueError("estate sale lacks matching dated event")
                payload = load_json(sale_event["payload_json"], {})
                expected = {"bid_id": row["reference_id"], "firm_id": firm_id, "qty": row["qty"],
                            "amount_cents": row["amount_cents"], "transaction_id": row["transaction_id"],
                            "buyer_agent_id": row["to_holder_id"], "actor_id": sale_event["actor_id"],
                            "lot_id": sale_event["lot_id"], "currency_code": firm["currency_code"]}
                if any(payload.get(key) != value for key, value in expected.items()):
                    raise ValueError("estate sale event differs from recorded settlement")
                return sale_event["id"]
        if primary_event:
            kind, key, identity = primary_event
            dated = store.query(
                "SELECT id,payload_json FROM events WHERE tick=? AND kind=? AND json_extract(payload_json,'$.firm_id')=? "
                "AND json_extract(payload_json,?)=?", (row["tick"], kind, firm_id, key, identity))
            if len(dated) != 1:
                raise ValueError("primary issuance lacks matching dated event")
            payload = load_json(dated[0]["payload_json"], {})
            expected = ({"term_sheet_id": row["term_sheet_id"], "shares_issued": row["shares_issued"],
                         "amount_cents": row["amount_cents"], "instrument_type": row["round_type"]}
                        if table == "funding_rounds" else
                        {"founder_agent_id": row["to_holder_id"]} if kind == "company_founded" else {})
            if any(payload.get(key) != value for key, value in expected.items()):
                raise ValueError("primary issuance event differs from recorded terms")
            return dated[0]["id"]
        return None

    def append_journal(journals, order, table, updates, event_id):
        if event_id is not None:
            order[(table, len(journals[table]))] = event_id
        journals[table].append(updates)

    def accumulate(table, row, updates, event_id=None, equity_bps=None):
        if firm["bankrupt_tick"] is not None and row["tick"] > firm["bankrupt_tick"]:
            raise ValueError("ownership movement after bankruptcy extinguishment")
        if event_id is None:
            event_id = linked_ownership_event(table, row)
        if (row["tick"] == bankrupt_tick and bankruptcy_events and event_id is not None
                and event_id >= bankruptcy_events[0]["id"]):
            label = ("VC issuance" if table == "events" else "trade" if table == "trades"
                     else "estate sale" if table == "share_movements" and row["movement_type"] == "estate_unlisted_sale"
                     else "primary issuance")
            raise ValueError(f"{label} after bankruptcy extinguishment")
        total_issued = sum(delta for _, delta in updates)
        if total_issued > 0:
            if event_id is None:
                raise ValueError("primary issuance lacks dated event")
            issuance_journal.append((row["tick"], event_id, total_issued, equity_bps))
        append_journal(daily_journals[row["tick"]], daily_event_order[row["tick"]], table, updates, event_id)
        before_close = False
        if merger:
            before_close = row["id"] < receipt["id"] if table == "events" else row["id"] <= frontiers[table]
            if (row["tick"] < merger["closed_tick"] and not before_close
                    or row["tick"] > merger["closed_tick"] and before_close):
                raise ValueError("merger ownership frontier contradicts journal dates")
            if not before_close and (table in {"funding_rounds", "events"}
                    or table == "share_movements" and row["movement_type"] in {"founder_issuance", "ipo_primary_issuance"}):
                raise ValueError("primary issuance after merger closing frontier")
            if not before_close and table == "share_movements" and row["movement_type"] == "estate_unlisted_sale":
                raise ValueError("estate sale after merger closing frontier")
            if event_id is not None and (event_id < receipt["id"]) != before_close:
                raise ValueError("merger ownership frontier contradicts recorded event order")
            if row["tick"] == merger["closed_tick"]:
                append_journal(closing_day_journals[before_close], closing_event_order[before_close],
                               table, updates, event_id)
        for key, delta in updates:
            positions[key] += delta
            daily_deltas[row["tick"]][key] += delta
            if before_close:
                closing_positions[key] += delta

    primary_transactions = set()

    def claim_primary(tx, at, kind, amount, investor, currency=None):
        if tx in primary_transactions or amount <= 0:
            raise ValueError("duplicate or invalid primary funding transaction")
        legs = _assert_firm_leg(store, tx, account, at, kind, amount)
        if currency is not None and any(leg["currency_code"] != currency for leg in legs):
            raise ValueError("primary funding currency differs from recorded settlement")
        payers = {r["account_id"] for r in legs if r["owner_type"] == "agent" and r["owner_id"] == investor and r["delta_cents"] == -amount}
        if len(payers) != 1:
            raise ValueError("primary funding investor cash mismatch")
        _assert_recorded_transfer(store, legs, next(iter(payers)), account, amount)
        primary_transactions.add(tx)

    actions = []
    founder_issuance = 0
    ipo_shares = 0
    ipo_cash = 0
    ipo_bid_ids = set()
    for r in store.query("SELECT * FROM share_movements WHERE firm_id=? AND tick<=? ORDER BY id", (firm_id, tick)):
        qty = r["qty"]
        accumulate("share_movements", r, _movement_updates(store, r, firm))
        if r["movement_type"] == "founder_issuance":
            founder_issuance += 1
            if r["amount_cents"]:
                claim_primary(r["transaction_id"], r["tick"], "equity_investment", r["amount_cents"], r["to_holder_id"])
        if r["movement_type"] == "ipo_primary_issuance":
            if r["reference_id"] in ipo_bid_ids:
                raise ValueError("duplicate IPO allocation")
            ipo_bid_ids.add(r["reference_id"])
            if r["price_cents"] * qty != r["amount_cents"]:
                raise ValueError("IPO quantity and consideration mismatch")
            claim_primary(r["transaction_id"], r["tick"], "ipo_subscription", r["amount_cents"], r["to_holder_id"])
            if not store.scalar("SELECT 1 FROM ipo_bids b JOIN ipo_offerings i ON i.id=b.offering_id WHERE b.id=? AND i.firm_id=? AND b.bidder_agent_id=? AND b.qty_allocated=? AND i.closed_tick=? AND i.clearing_price_cents=? AND b.max_price_cents>=i.clearing_price_cents", (r["reference_id"], firm_id, r["to_holder_id"], qty, r["tick"], r["price_cents"])):
                raise ValueError("IPO allocation reference mismatch")
            ipo_shares += qty
            ipo_cash += r["amount_cents"]
        actions.append({"source": f"share_movements:{r['id']}", "tick": r["tick"], "kind": r["movement_type"], "quantity": qty})
    if founder_issuance != 1:
        raise ValueError("exactly one recorded founder issuance is required")
    closed_sheets = set()
    for r in store.query("SELECT * FROM funding_rounds WHERE firm_id=? AND tick<=? ORDER BY id", (firm_id, tick)):
        sheet = store.query_one("SELECT * FROM term_sheets WHERE id=?", (r["term_sheet_id"],))
        if sheet is None or r["term_sheet_id"] in closed_sheets:
            raise ValueError("missing or duplicate primary funding agreement")
        if sheet["currency_code"] != r["currency_code"]:
            raise ValueError("primary funding currency differs from recorded agreement")
        pre_money = sheet["pre_money_cents"] or sheet["valuation_cap_cents"]
        if ((sheet["firm_id"], sheet["investor_agent_id"], sheet["instrument_type"], sheet["amount_cents"], sheet["status"])
                != (firm_id, r["investor_agent_id"], r["round_type"], r["amount_cents"], "closed")
                or r["status"] != "closed" or sheet["tick"] > r["tick"]
                or any(at is None or not sheet["tick"] <= at <= r["tick"]
                       for at in (sheet["founder_accepted_tick"], sheet["investor_accepted_tick"]))
                or r["pre_money_cents"] != pre_money
                or r["post_money_cents"] != (pre_money + r["amount_cents"] if pre_money is not None else None)):
            raise ValueError("primary funding terms differ from recorded agreement")
        closed_sheets.add(r["term_sheet_id"])
        claim_primary(r["transaction_id"], r["tick"], "startup_funding", r["amount_cents"], r["investor_agent_id"], r["currency_code"])
        if r["shares_issued"] <= 0:
            raise ValueError("funding round must issue positive shares")
        equity_bps = int(sheet["equity_bps"] or 0)
        if sheet["instrument_type"] == "convertible":
            cap = max(1, int(sheet["valuation_cap_cents"] or r["amount_cents"]))
            equity_bps = min(9000, max(1, round(r["amount_cents"] * 10000 / (cap + r["amount_cents"]))))
        if not 0 < equity_bps < 10000:
            raise ValueError("invalid recorded primary funding equity terms")
        accumulate("funding_rounds", r, [(("agent", r["investor_agent_id"]), r["shares_issued"])], equity_bps=equity_bps)
        actions.append({"source": f"funding_rounds:{r['id']}", "tick": r["tick"], "kind": "primary_funding", "quantity": r["shares_issued"], "amount_cents": r["amount_cents"]})
    for r in store.query("SELECT id,tick,payload_json FROM events WHERE kind='vc_funded' AND tick<=? "
                         "AND json_extract(payload_json,'$.firm_id')=? ORDER BY id", (tick, firm_id)):
        p = load_json(r["payload_json"], {})
        claim_primary(p.get("transaction_id"), r["tick"], "vc_investment", p["amount_cents"], p["vc_agent_id"])
        if p["shares_issued"] <= 0:
            raise ValueError("VC round must issue positive shares")
        equity_bps = p.get("equity_bps")
        if type(equity_bps) is not int or not 0 < equity_bps < 10000:
            raise ValueError("invalid recorded VC equity terms")
        accumulate("events", r, [(("agent", p["vc_agent_id"]), p["shares_issued"])], equity_bps=equity_bps)
        actions.append({"source": f"events:{r['id']}", "tick": r["tick"], "kind": "vc_issuance", "quantity": p["shares_issued"], "amount_cents": p["amount_cents"]})
    # All changes to outstanding supply have linked issuance events.
    # Transfers and estate succession net to zero, so the common event
    # order determines the exact outstanding denominator before each round.
    outstanding = 0
    for _, _, quantity, equity_bps in sorted(issuance_journal, key=lambda record: record[:2]):
        if equity_bps is not None:
            expected = max(1, round(outstanding * equity_bps / (10000 - equity_bps)))
            if quantity != expected:
                raise ValueError("issued shares differ from recorded funding equity terms")
        outstanding += quantity
    actual_primary = {r["txn_id"] for r in store.query("SELECT DISTINCT l.txn_id,t.kind FROM ledger_entries l JOIN transactions t ON t.id=l.txn_id WHERE l.account_id=? AND l.tick<=?", (account, tick)) if r["kind"] in EQUITY_FUNDING_KINDS}
    if actual_primary != primary_transactions:
        raise ValueError("primary funding cash has no matching share issuance")
    # New-semantics fills link directly to their immutable balanced transaction.
    trade_receipts = {}
    for event in store.query("SELECT id,tick,payload_json FROM events WHERE kind='trade' AND tick<=? "
                             "AND json_extract(payload_json,'$.firm_id')=? ORDER BY id", (tick, firm_id)):
        payload = load_json(event["payload_json"], {})
        trade_id = payload.get("trade_id")
        if type(trade_id) is not int or trade_id in trade_receipts:
            raise ValueError("missing or duplicate share-trade receipt")
        trade_receipts[trade_id] = (event["tick"], event["id"], payload)
    transaction_ids = set()
    claims = defaultdict(list)
    if trade_receipts:
        for row in store.query(
                "SELECT tick,json_extract(payload_json,'$.transaction_id') tx,"
                "json_extract(payload_json,'$.firm_id') firm_id,json_extract(payload_json,'$.trade_id') trade_id "
                "FROM events WHERE kind='trade' AND tick<=? AND json_extract(payload_json,'$.transaction_id') IN "
                "(SELECT json_extract(payload_json,'$.transaction_id') FROM events WHERE kind='trade' AND tick<=? "
                "AND json_extract(payload_json,'$.firm_id')=?)", (tick, tick, firm_id)):
            claims[row["tx"]].append((row["tick"], row["firm_id"], row["trade_id"]))
    orders = {r["id"]: r for r in store.query("SELECT * FROM orders WHERE firm_id=? AND tick<=?", (firm_id, tick))}
    order_fills = Counter()
    for r in store.query("SELECT * FROM trades WHERE firm_id=? AND tick<=? ORDER BY id", (firm_id, tick)):
        if merger and r["id"] > frontiers["trades"]:
            raise ValueError("trade after merger closing frontier")
        if firm["listed_tick"] is None or r["tick"] < firm["listed_tick"]:
            raise ValueError("trade before issuer listing")
        if r["qty"] <= 0 or r["price_cents"] <= 0:
            raise ValueError("invalid share-trade execution quantity or price")
        for side, order_id, actor_id in (("buy", r["buy_order_id"], r["buyer_id"]), ("sell", r["sell_order_id"], r["seller_id"])):
            order = orders.get(order_id)
            if order is None or order["tick"] > r["tick"] or (order["side"], order["agent_id"]) != (side, actor_id):
                raise ValueError("share-trade execution does not match recorded orders")
            limit = order["limit_price_cents"]
            if limit is not None and (side == "buy" and r["price_cents"] > limit or side == "sell" and r["price_cents"] < limit):
                raise ValueError("share-trade execution exceeds recorded order limits")
            order_fills[order_id] += r["qty"]
        observed = trade_receipts.pop(r["id"], None)
        if observed is None:
            raise ValueError("missing share-trade cash receipt")
        etick, event_id, payload = observed
        if bankrupt_tick == r["tick"] and bankruptcy_events and event_id >= bankruptcy_events[0]["id"]:
            raise ValueError("trade after bankruptcy extinguishment")
        if merger and event_id >= receipt["id"]:
            raise ValueError("trade event after merger closing")
        accumulate("trades", r, [(("agent", r["buyer_id"]), r["qty"]), (("agent", r["seller_id"]), -r["qty"])], event_id)
        amount = r["qty"] * r["price_cents"]
        if etick != r["tick"] or any(payload.get(a) != r[b] for a, b in (("qty", "qty"), ("price_cents", "price_cents"), ("buyer", "buyer_id"), ("seller", "seller_id"))):
            raise ValueError("share-trade receipt differs from execution")
        tx = payload.get("transaction_id")
        buyer, seller = payload.get("buyer_account_id"), payload.get("seller_account_id")
        if tx in transaction_ids or account in (buyer, seller):
            raise ValueError("duplicate settlement or issuer cash in secondary trade")
        if claims[tx] != [(r["tick"], firm_id, r["id"])]:
            raise ValueError("trade settlement transaction is not uniquely claimed across issuers")
        transaction_ids.add(tx)
        if not _owner_matches(store, buyer, "agent", r["buyer_id"]):
            raise ValueError("trade buyer settlement account ownership mismatch")
        estate_order = store.query_one("SELECT id FROM estate_security_orders WHERE order_id=?", (r["sell_order_id"],))
        estate_sale = store.query_one("SELECT o.id authorization_id,o.account_id,o.estate_id,s.transaction_id,s.buyer_account_id,c.deceased_agent_id "
                                      "FROM estate_security_sales s JOIN estate_security_orders o ON o.id=s.authorization_id "
                                      "JOIN estate_cases c ON c.id=o.estate_id WHERE s.trade_id=?", (r["id"],))
        if estate_order or estate_sale:
            if (estate_order is None or estate_sale is None
                    or (estate_sale["authorization_id"], estate_sale["account_id"], estate_sale["deceased_agent_id"], estate_sale["transaction_id"], estate_sale["buyer_account_id"])
                    != (estate_order["id"], seller, r["seller_id"], tx, buyer)):
                raise ValueError("trade estate settlement authority mismatch")
        elif not _owner_matches(store, seller, "agent", r["seller_id"]):
            raise ValueError("trade seller settlement account ownership mismatch")
        legs = _assert_firm_leg(store, tx, account, r["tick"], "equity_trade", 0)
        if any(leg["currency_code"] != firm["currency_code"] for leg in legs):
            raise ValueError("share-trade settlement currency differs from issuer")
        _assert_recorded_transfer(store, legs, buyer, seller, amount)
        actions.append({"source": f"trades:{r['id']}", "tick": r["tick"], "kind": "secondary_trade", "quantity": r["qty"], "amount_cents": amount, "transaction_id": tx})
    if trade_receipts:
        raise ValueError("share-trade receipts have no matching execution")
    for order_id, order in orders.items():
        filled = order["qty"] - order["qty_remaining"]
        if not 0 <= filled <= order["qty"] or order_fills[order_id] > filled or (terminal and order_fills[order_id] != filled):
            raise ValueError("share-trade journal does not reconcile to recorded order fills")
    ipo = store.query_one("SELECT * FROM ipo_offerings WHERE firm_id=? AND closed_tick<=? AND shares_sold>0", (firm_id, tick))
    if ipo:
        rows = store.query("SELECT payload_json FROM events WHERE kind='ipo' AND tick=? "
                           "AND json_extract(payload_json,'$.offering_id')=?", (ipo["closed_tick"], ipo["id"]))
        expected = {key: ipo[key] for key in ("firm_id", "issuer_agent_id", "shares_offered", "shares_sold",
                                              "clearing_price_cents", "proceeds_cents")}
        if len(rows) != 1 or any(load_json(rows[0]["payload_json"], {}).get(key) != value for key, value in expected.items()):
            raise ValueError("IPO event differs from recorded offering")
    if (ipo_shares, ipo_cash) != ((ipo["shares_sold"], ipo["proceeds_cents"]) if ipo else (0, 0)):
        raise ValueError("IPO book does not reconcile to issued shares and proceeds")
    daily_positions = Counter()
    for day in sorted(daily_deltas):
        opening = daily_positions.copy()
        daily_positions.update(daily_deltas[day])
        if any(qty < 0 for qty in daily_positions.values()):
            raise ValueError(f"share journal reconstructed negative ownership at tick {day}")
        if merger and day == merger["closed_tick"]:
            if (not _feasible_ordered_journals(opening, closing_day_journals[True], closing_event_order[True])
                    or not _feasible_ordered_journals(Counter(closing_positions), closing_day_journals[False], closing_event_order[False])):
                raise ValueError("ordered share journal has impossible ownership at merger frontier")
        elif not _feasible_ordered_journals(opening, daily_journals[day], daily_event_order[day]):
            raise ValueError(f"ordered share journal reconstructed negative ownership at tick {day}")
    if merger:
        payload = merger_payload
        payouts = payload.get("settlement_payouts")
        if not isinstance(payouts, list) or not payouts or sum(p["quantity"] for p in payouts) != payload.get("closing_shares"):
            raise ValueError("missing reconciled merger ownership receipt")
        closing_shares = payload["closing_shares"]
        recorded = Counter()
        for payout in payouts:
            key = (payout["holder_type"], payout["holder_id"])
            if key in recorded:
                raise ValueError("duplicate merger payout holder")
            recorded[key] = payout["quantity"]
            system = (payout["holder_type"], payout["holder_id"]) == ("system", 0)
            valid = (store.scalar("SELECT 1 FROM accounts WHERE id=? AND owner_type='system' AND label=? AND currency_code=?",
                                  (payout["account_id"], SYS_GOV, merger["currency_code"])) if system else
                     _owner_matches(store, payout["account_id"], payout["holder_type"], payout["holder_id"]))
            if not valid:
                raise ValueError("merger holder settlement account ownership mismatch")
        if dict(recorded) != {key: qty for key, qty in closing_positions.items() if qty}:
            raise ValueError("merger payouts do not match ownership at closing frontier")
        if list(recorded) != sorted(key for key, qty in closing_positions.items() if qty):
            raise ValueError("merger payout order differs from canonical closing holder order")
        allocated = 0
        for index, payout in enumerate(payouts):
            expected = merger["price_cents"] - allocated if index == len(payouts) - 1 else merger["price_cents"] * payout["quantity"] // closing_shares
            if payout["amount_cents"] != expected or payout["quantity"] <= 0:
                raise ValueError("merger consideration allocation mismatch")
            allocated += expected
        acquirer_account = store.scalar("SELECT account_id FROM firms WHERE id=?", (merger["acquirer_firm_id"],))
        txn = payload["transaction_id"]
        claims = store.query("SELECT json_extract(payload_json,'$.merger_id') merger_id FROM events WHERE kind='merger_closed' "
                             "AND tick<=? AND json_extract(payload_json,'$.transaction_id')=?", (tick, txn))
        if len(claims) != 1 or claims[0]["merger_id"] != merger["id"]:
            raise ValueError("merger settlement transaction claimed by multiple closings")
        legs = _assert_firm_leg(store, txn, acquirer_account, merger["closed_tick"], "merger_close",
                         -merger["price_cents"] + sum(p["amount_cents"] for p in payouts if p["account_id"] == acquirer_account))
        if (store.scalar("SELECT currency_code FROM accounts WHERE id=?", (account,)) != merger["currency_code"]
                or any(leg["currency_code"] != merger["currency_code"] for leg in legs)):
            raise ValueError("merger settlement currency differs from the agreement")
        expected_legs = Counter([(acquirer_account, -merger["price_cents"]), *[(p["account_id"], p["amount_cents"]) for p in payouts]])
        reserve_legs = _recorded_reserve_legs(store, txn, acquirer_account,
                                             [(p["account_id"], p["amount_cents"]) for p in payouts])
        expected_legs.update((leg.account_id, leg.delta_cents) for leg in reserve_legs)
        actual_legs = Counter((r["account_id"], r["delta_cents"]) for r in store.query("SELECT account_id,delta_cents FROM ledger_entries WHERE txn_id=?", (txn,)))
        if expected_legs != actual_legs:
            raise ValueError("merger consideration legs do not reconcile")
        actions.append({"source": f"mergers:{merger['id']}", "tick": merger["closed_tick"], "kind": "cash_merger", "amount_cents": merger["price_cents"]})
    if firm["bankrupt_tick"] is not None and firm["bankrupt_tick"] <= tick:
        actions.append({"source": f"firms:{firm_id}", "tick": firm["bankrupt_tick"], "kind": "bankruptcy_extinguishment", "quantity": sum(positions.values())})
        positions.clear()
        status = "bankrupt"
    elif merger:
        status = "acquired"  # Existing cash merger retains the historical cap table.
    else:
        status = "listed" if firm["listed_tick"] is not None and firm["listed_tick"] <= tick else "private"
    holdings = {key: qty for key, qty in positions.items() if qty}
    cash_flow = firm_cash_flow(store, account, 0, tick)
    disclosures = []
    publications = {}
    for event in store.query(
            "SELECT id,tick,payload_json FROM events WHERE kind='firm_disclosure_published' AND tick<=? "
            "AND ((subject_type='firm' AND subject_id=?) OR json_extract(payload_json,'$.firm_id')=? "
            "OR json_extract(payload_json,'$.disclosure_id') IN (SELECT id FROM firm_disclosures WHERE firm_id=? AND tick<=?)) "
            "ORDER BY id", (tick, firm_id, firm_id, firm_id, tick)):
        payload = load_json(event["payload_json"], {})
        identity = payload.get("disclosure_id")
        if type(identity) is not int or identity in publications or payload.get("firm_id") != firm_id:
            raise ValueError("duplicate or invalid disclosure publication receipt")
        publications[identity] = (event, payload)
    for row in store.query("SELECT * FROM firm_disclosures WHERE firm_id=? AND tick<=? ORDER BY tick,id", (firm_id, tick)):
        publication = publications.pop(row["id"], None)
        if publication is None or publication[0]["tick"] != row["tick"]:
            raise ValueError("missing disclosure publication receipt")
        event, payload = publication
        facts = load_json(row["facts_json"], {})
        frontier = payload.get("ledger_entry_frontier")
        if (type(frontier) is not int or frontier < 0 or payload.get("facts") != facts
                or payload.get("disclosure_type") != row["disclosure_type"]):
            raise ValueError("disclosure lacks matching publication and ledger frontier")
        frontier_tick = store.scalar("SELECT tick FROM ledger_entries WHERE id=? AND account_id=?", (frontier, account)) if frontier else 0
        if row["period_end_tick"] != row["tick"] or frontier_tick is None or frontier_tick > row["tick"]:
            raise ValueError("invalid disclosure publication boundary")
        ids = load_json(row["source_event_ids_json"], [])
        sales = store.query("SELECT id,json_extract(payload_json,'$.total_cents') AS total FROM events "
                            "WHERE kind='goods_sale' AND tick BETWEEN ? AND ? AND id<? "
                            "AND json_extract(payload_json,'$.firm_id')=? ORDER BY id",
                            (row["period_start_tick"], row["period_end_tick"], event["id"], firm_id))
        if ids != [r["id"] for r in sales] or ids != payload.get("source_event_ids") or facts.get("revenue_cents") != sum(int(r["total"] or 0) for r in sales):
            raise ValueError("published revenue does not reconcile to recorded sales")
        measured = firm_cash_flow(store, account, row["period_start_tick"], row["period_end_tick"], ledger_frontier=frontier)
        if any(facts.get(key) != measured[key] for key in CASH_FLOW_FIELDS) or facts.get("cash_cents") != measured["closing_cash_cents"]:
            raise ValueError("published cash flow does not reconcile to publication frontier")
        disclosures.append({"id": row["id"], "event_id": event["id"], "published_tick": row["tick"],
                            "ledger_entry_frontier": frontier, "cash_flow": measured})
    if publications:
        raise ValueError("publication receipt has no matching disclosure")
    # Credit journal: principal is distinct from cash payments plus interest.
    loans = {r["id"]: r for r in store.query(
        "SELECT l.id,l.principal_cents,l.origin_tick,l.bank_id,l.status,b.reserve_account_id,b.equity_account_id,b.currency_code bank_currency_code "
        "FROM loans l JOIN banks b ON b.id=l.bank_id WHERE l.borrower_type='firm' "
        "AND l.borrower_id=? AND l.origin_tick<=? ORDER BY l.id", (firm_id, tick))}
    principal = {loan: row["principal_cents"] for loan, row in loans.items()}
    if principal and not config.get("bank_funding"):
        raise ValueError("historical credit reconciliation requires the recorded bank funding contract")
    loan_transactions = set()
    historical_loan_transactions = set()

    def claim_credit(tx, at, kind, expected):
        if tx in loan_transactions:
            raise ValueError("duplicate credit cash transaction")
        legs = _assert_firm_leg(store, tx, account, at, kind, sum(delta for aid, delta in expected if aid == account))
        if Counter(expected) != Counter((r["account_id"], r["delta_cents"]) for r in legs):
            raise ValueError("credit settlement counterparties do not reconcile")
        loan_transactions.add(tx)
        if at <= tick:
            historical_loan_transactions.add(tx)

    origin_receipts = {}
    loan_filter = (" AND json_extract(payload_json,'$.loan_id') IN (SELECT id FROM loans WHERE borrower_type='firm' "
                   "AND borrower_id=? AND origin_tick<=?) ")
    origin_events = store.query("SELECT id,tick,payload_json FROM events WHERE kind='bank_underwriting' AND tick<=?"
                                + loan_filter + "ORDER BY id", (tick, firm_id, tick)) if loans else []
    for r in origin_events:
        p = load_json(r["payload_json"], {})
        loan_id = p.get("loan_id")
        if loan_id not in principal:
            continue
        loan = loans[loan_id]
        amount = principal[loan_id]
        if loan_id in origin_receipts or (p["amount_cents"], p["bank_id"], r["tick"]) != (amount, loan["bank_id"], loan["origin_tick"]):
            raise ValueError("loan origination receipt mismatch")
        claim_credit(p["disbursement_transaction_id"], r["tick"], "loan_disburse",
                     [(account, amount), (loan["reserve_account_id"], -amount)])
        origin_receipts[loan_id] = (r["tick"], r["id"])
    if set(origin_receipts) != set(principal):
        raise ValueError("missing loan origination receipt")
    loss_transactions = set()
    closed_loans = {}
    historical_credit = None
    # Validate committed closure receipts even while a later day is active.
    # A closed mutable loan without committed closure evidence cannot establish
    # a dated principal (it may have closed in the active day); fail closed
    # until that evidence is committed rather than silently certify it.
    validation_tick = store.committed_tick
    settlement_events = store.query(
        "SELECT id,tick,kind,payload_json FROM events WHERE kind IN ('bank_loan_payment','loan_default') AND tick<=?"
        + loan_filter + "ORDER BY tick,id", (validation_tick, firm_id, tick)) if loans else []
    for r in settlement_events:
        p = load_json(r["payload_json"], {})
        loan_id = p.get("loan_id")
        if loan_id not in principal:
            continue
        loan = loans[loan_id]
        if r["tick"] > tick:
            if historical_credit is None:
                historical_credit = (principal.copy(), closed_loans.copy())
            if loan["status"] not in {"paid", "default"}:
                continue
        required = ({"bank_id", "principal_cents", "interest_cents", "borrower_account_id", "transaction_id", "remaining_principal_cents"}
                    if r["kind"] == "bank_loan_payment" else
                    {"bank_id", "recovered_cents", "charged_off_cents", "ledger_charged_off_cents", "unabsorbed_loss_cents",
                     "outstanding_before_cents", "bankruptcy", "recovery_transaction_id", "chargeoff_transaction_id"})
        if not required <= p.keys():
            raise ValueError("credit settlement lacks required dated closure evidence")
        if p["bank_id"] != loan["bank_id"] or (r["tick"], r["id"]) <= origin_receipts[loan_id] or loan_id in closed_loans:
            raise ValueError("credit event has wrong bank, time or closed loan")
        if r["kind"] == "bank_loan_payment":
            part, interest = p["principal_cents"], p["interest_cents"]
            if part < 0 or interest < 0 or p["borrower_account_id"] != account:
                raise ValueError("invalid loan payment components")
            principal[loan_id] -= part
            legs = [(account, -part-interest)]
            if part:
                legs.append((loan["reserve_account_id"], part))
            if interest:
                legs.append((loan["equity_account_id"], interest))
            claim_credit(p["transaction_id"], r["tick"], "loan_payment", legs)
            if principal[loan_id] != p["remaining_principal_cents"] or principal[loan_id] < 0:
                raise ValueError("loan principal after payment does not reconcile")
            if not principal[loan_id]:
                closed_loans[loan_id] = "paid"
        else:
            recovered, charged = p["recovered_cents"], p["charged_off_cents"]
            absorbed, unabsorbed = p["ledger_charged_off_cents"], p["unabsorbed_loss_cents"]
            if min(recovered, charged, absorbed, unabsorbed) < 0 or principal[loan_id] != p["outstanding_before_cents"] or principal[loan_id] != recovered + charged or charged != absorbed + unabsorbed:
                raise ValueError("default principal does not reconcile")
            if recovered:
                claim_credit(p["recovery_transaction_id"], r["tick"],
                             "bankruptcy_recovery" if p["bankruptcy"] else "collateral_seizure",
                             [(account, -recovered), (loan["reserve_account_id"], recovered)])
            elif p["recovery_transaction_id"] is not None:
                raise ValueError("zero recovery must not claim a cash transaction")
            if absorbed:
                tx = p["chargeoff_transaction_id"]
                if tx in loss_transactions:
                    raise ValueError("duplicate credit charge-off transaction")
                claims = store.query(
                    "SELECT tick,json_extract(payload_json,'$.loan_id') loan_id FROM events WHERE kind='loan_default' "
                    "AND tick<=? AND json_extract(payload_json,'$.chargeoff_transaction_id')=?", (validation_tick, tx))
                if [(claim["tick"], claim["loan_id"]) for claim in claims] != [(r["tick"], loan_id)]:
                    raise ValueError("credit charge-off transaction is not uniquely claimed across borrowers")
                legs = _assert_firm_leg(store, tx, loan["equity_account_id"], r["tick"], "loan_loss_chargeoff", -absorbed)
                loss_currency = loan["bank_currency_code"]
                if len(legs) != 2 or not any(
                        leg["owner_type"] == "system" and leg["delta_cents"] == absorbed
                        and store.scalar("SELECT 1 FROM accounts WHERE id=? AND label=? AND currency_code=?",
                                         (leg["account_id"], SYS_LOSS, loss_currency)) for leg in legs):
                    raise ValueError("bank charge-off does not reconcile")
                loss_transactions.add(tx)
            elif p["chargeoff_transaction_id"] is not None:
                raise ValueError("zero absorbed loss must not claim a cash transaction")
            principal[loan_id] = 0
            closed_loans[loan_id] = "default"
    actual_credit = {r["txn_id"] for r in store.query("SELECT DISTINCT l.txn_id,t.kind FROM ledger_entries l JOIN transactions t ON t.id=l.txn_id WHERE l.account_id=? AND l.tick<=?", (account, tick)) if r["kind"] in DEBT_KINDS}
    if actual_credit != historical_loan_transactions:
        raise ValueError("credit cash has no matching loan receipt")
    for loan_id, loan in loans.items():
        if loan["status"] in {"paid", "default"} and closed_loans.get(loan_id) != loan["status"]:
            raise ValueError("closed loan lacks matching dated closure evidence")
    if historical_credit is not None:
        principal, closed_loans = historical_credit
    if terminal:
        if status != firm["status"]:
            raise ValueError("committed firm status does not reconcile")
        current = {(r["holder_type"], r["holder_id"]): r["qty"] for r in store.query("SELECT * FROM shares WHERE firm_id=? AND qty<>0", (firm_id,))}
        if current != holdings or sum(holdings.values()) != firm["shares_outstanding"]:
            raise ValueError("committed ownership does not reconcile")
        if cash_flow["closing_cash_cents"] != store.scalar("SELECT balance_cents FROM accounts WHERE id=?", (account,)):
            raise ValueError("committed issuer cash does not reconcile")
        actual = {r["id"]: (r["outstanding_cents"], r["status"]) for r in store.query(
            "SELECT id,outstanding_cents,status FROM loans WHERE borrower_type='firm' AND borrower_id=?", (firm_id,))}
        expected = {loan_id: (amount, closed_loans.get(loan_id, "active")) for loan_id, amount in principal.items()}
        if actual != expected:
            raise ValueError("committed credit principal or status does not reconcile by loan ID")
    if any(qty < 0 for qty in principal.values()):
        raise ValueError("negative principal")
    return {"firm_id": firm_id, "as_of_tick": tick, "status": status, "currency_code": firm["currency_code"],
        "cash_flow": cash_flow, "active_principal_cents": sum(principal.values()),
        "shares_outstanding": sum(holdings.values()), "holdings": [{"type": key[0], "id": key[1], "quantity": qty} for key, qty in sorted(holdings.items())],
        "corporate_actions": sorted(actions, key=lambda x: (x["tick"], x["source"])), "disclosures": disclosures,
        "public_listing": next((x for x in public_listings(store, tick + 1) if x["firm_id"] == firm_id), None),
        "terminal_reconciled": terminal, "visibility": "operator_only",
        "limitations": ["Cash merger preserves recorded target cap table, but target is no longer tradable.",
                        "Cash totals reconcile to the trusted recorded publication frontier; independent intraday ledger/event ordering is not available.",
                        "Order fill totals are reconciled at the terminal committed day; historical orders expose only current remaining quantity.",
                        "No dividend, split-adjusted total return, or intrinsic-value inference."]}


if __name__ == "__main__":
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Private read-only firm finance receipt")
    parser.add_argument("--database", required=True)
    parser.add_argument("--firm-id", required=True, type=int)
    parser.add_argument("--tick", required=True, type=int)
    args = parser.parse_args()
    source = Store(args.database, read_only=True)
    try:
        print(json.dumps(firm_finance_receipt(source, args.firm_id, args.tick), indent=2, sort_keys=True))
    finally:
        source.close()
