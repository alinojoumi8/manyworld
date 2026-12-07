"""Double-entry ledger. The single most important invariant in the system.

Every transaction is a set of *legs* — (account_id, delta_cents) pairs — that MUST
sum to zero. Because each transaction is balanced, the grand sum of all account
balances is invariant; we construct the world so that sum is 0 and check it every
tick (PRD R1). Money is integer cents; floats are never used for balances.

The "outside world" (initial endowments, commodity inputs bought from outside,
arrival savings minted in, wealth destroyed in a bank failure) is represented as
real accounts flagged `is_external`. They can go negative. This keeps the books
closed and auditable: nothing is created or destroyed without a matching leg.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import chain
from typing import Any, Optional

from .store import Store

_POST_BATCH_CHUNK = 120
_POST_BATCH_VALS = ",".join("(?,?,?,?,?,?)" for _ in range(_POST_BATCH_CHUNK))
_POST_BATCH_TXN_SQL = (
    "INSERT INTO transactions (id, tick, kind, memo, created_at, currency_code) "
    f"VALUES {_POST_BATCH_VALS}"
)
_POST_BATCH_ENTRY_SQL = (
    "INSERT INTO ledger_entries "
    "(tick, txn_id, account_id, delta_cents, counter_account_id, memo) "
    f"VALUES {_POST_BATCH_VALS}"
)


class LedgerError(Exception):
    """Raised when a transaction is unbalanced or an account is missing."""


class ReconciliationError(Exception):
    """Raised when the books fail to reconcile — halts the run (PRD R1)."""


@dataclass
class Leg:
    account_id: int
    delta_cents: int
    memo: str = ""


# Well-known system account labels (created once at genesis).
SYS_EXTERNAL = "sys:external"          # endowment source / rest-of-world sink
SYS_COMMODITY = "sys:commodity"        # firms buy raw inputs from here (energy/oil)
SYS_INFLOW = "sys:population_inflow"   # mints arrival starting savings (PRD R11 conservation)
SYS_LOSS = "sys:loss"                  # destroyed wealth (bank-failure haircuts, write-offs)
SYS_MEDICAL = "sys:medical"            # out-of-pocket medical costs leave here
SYS_GOV = "sys:gov"                    # government treasury (P1 fiscal)
SYS_HOUSING = "sys:housing"            # rent/move-in costs paid by households
SYS_COMPUTE = "sys:compute_service"     # in-world compute subscription revenue
SYS_EDUCATION = "sys:education_service" # in-world skill-study revenue
SYS_CONSTRUCTION = "sys:construction_materials"  # construction procurement


# Credit-normal contra-liability accounts whose double-entry balance is <= 0
# (mirroring positive receivable/clearing accounts so assets + liabilities == 0).
LIABILITY_ACCOUNT_KINDS = frozenset({
    "wage_payable",
    "legal_wage_payable",
    "clearing_payable",
})


class Ledger:
    def __init__(
        self,
        store: Store,
        *,
        enforce_non_negative_balances: bool = False,
        allow_negative_equity: bool = False,
    ):
        self.store = store
        self.enforce_non_negative_balances = bool(enforce_non_negative_balances)
        self.allow_negative_equity = bool(allow_negative_equity)
        self._bank_reserve_cache: dict[int, int] = {}
        self._bank_reserve_cache_gen: int = -1
        self._account_currency_cache: dict[int, str] = {}
        self._currency_cache_gen: int = -1

    def _is_non_negative_guarded(
        self, is_external: int, kind: str, owner_type: str = ""
    ) -> bool:
        if bool(is_external):
            return False
        if owner_type == "central_bank":
            return False
        if kind in LIABILITY_ACCOUNT_KINDS:
            return False
        if self.allow_negative_equity and kind == "equity":
            return False
        return True

    def _load_account_balances(
        self, account_ids: set[int]
    ) -> dict[int, tuple[int, int, str, str]]:
        """Return ``account_id -> (balance_cents, is_external, kind, owner_type)``."""
        out: dict[int, tuple[int, int, str, str]] = {}
        ids = sorted(account_ids)
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            for aid, bal, is_ext, kind, owner_type in self.store.query_tuples(
                "SELECT id, balance_cents, is_external, kind, owner_type "
                f"FROM accounts WHERE id IN ({marks})",
                chunk,
            ):
                out[int(aid)] = (
                    int(bal),
                    int(is_ext),
                    str(kind or ""),
                    str(owner_type or ""),
                )
        return out

    # ── account management ───────────────────────────────────────────────────
    def create_account(self, owner_type: str, owner_id: Optional[int], kind: str, *,
                        bank_id: Optional[int] = None, label: str = "",
                        is_external: bool = False, opening_cents: int = 0,
                        funding_label: str = SYS_EXTERNAL, tick: Optional[int] = None,
                        currency_code: str = "USD") -> int:
        if (
            self.enforce_non_negative_balances
            and opening_cents < 0
            and self._is_non_negative_guarded(1 if is_external else 0, kind, owner_type)
        ):
            raise LedgerError(
                f"negative opening balance {opening_cents} rejected for non-external account (kind={kind})"
            )
        currency_code = str(currency_code or "USD").upper()
        with self.store.savepoint("ledger_create_account"):
            acct_id = self.store.insert(
                "accounts", owner_type=owner_type, owner_id=owner_id, bank_id=bank_id,
                kind=kind, label=label, balance_cents=0, is_external=1 if is_external else 0,
                currency_code=currency_code,
            )
            if opening_cents:
                # Fund from a visible source account so the books stay balanced. Genesis
                # uses the external endowment; arrivals mint from population_inflow (R11).
                src = self.system_account(funding_label, currency_code=currency_code)
                self.post(self.store.tick if tick is None else tick, "endowment", [
                    Leg(acct_id, opening_cents, "opening balance"),
                    Leg(src, -opening_cents, "endowment source"),
                ], memo=f"endow {label or acct_id}")
        return acct_id

    def ensure_system_account(self, label: str, *, currency_code: str = "USD") -> int:
        currency_code = str(currency_code or "USD").upper()
        row = self.store.query_one(
            "SELECT id FROM accounts WHERE owner_type='system' AND label=? AND currency_code=?",
            (label, currency_code)
        )
        if row:
            return int(row["id"])
        return self.store.insert(
            "accounts", owner_type="system", owner_id=None, bank_id=None,
            kind="external", label=label, balance_cents=0, is_external=1,
            currency_code=currency_code,
        )

    def system_account(self, label: str, *, currency_code: str = "USD") -> int:
        currency_code = str(currency_code or "USD").upper()
        row = self.store.query_one(
            "SELECT id FROM accounts WHERE owner_type='system' AND label=? AND currency_code=?",
            (label, currency_code)
        )
        if not row:
            return self.ensure_system_account(label, currency_code=currency_code)
        return int(row["id"])

    def balance(self, account_id: int) -> int:
        v = self.store.scalar("SELECT balance_cents FROM accounts WHERE id=?", (account_id,))
        if v is None:
            raise LedgerError(f"account {account_id} does not exist")
        return int(v)

    def agent_checking_id(self, agent_id: int) -> Optional[int]:
        v = self.store.scalar("SELECT checking_account_id FROM agents WHERE id=?", (agent_id,))
        return int(v) if v is not None else None

    def net_worth_agent(self, agent_id: int) -> int:
        """Cash across all of an agent's deposit accounts, minus outstanding debt."""
        cash = int(self.store.scalar(
            "SELECT COALESCE(SUM(balance_cents),0) FROM accounts "
            "WHERE owner_type='agent' AND owner_id=?", (agent_id,), default=0))
        debt = int(self.store.scalar(
            "SELECT COALESCE(SUM(outstanding_cents),0) FROM loans "
            "WHERE borrower_type='agent' AND borrower_id=? AND status='active'",
            (agent_id,), default=0))
        return cash - debt

    # ── the one write path ───────────────────────────────────────────────────
    def post(self, tick: int, kind: str, legs: list[Leg], memo: str = "") -> int:
        """Post one balanced transaction atomically. Raises if legs don't sum to 0."""
        hook = getattr(self, "cash_receipt_hook", None)
        if hook is None:
            # Always wrap multi-leg writes in an inner savepoint so even calls
            # inside an outer savepoint roll back atomically if an entry insert
            # fails and the caller catches the exception.
            with self.store.savepoint("ledger_post"):
                return self._post(tick, kind, legs, memo)
        # Semantics 20: a payment and every consequent estate distribution are
        # one transaction boundary, including calls without an outer savepoint.
        with self.store.savepoint("ledger_with_estate_receipts"):
            transaction = self._post(tick, kind, legs, memo)
            hook(tick, transaction, legs)
            return transaction

    def _post(self, tick: int, kind: str, legs: list[Leg], memo: str = "") -> int:
        if not legs:
            raise LedgerError(f"empty transaction '{kind}'")

        unique_ids = list(dict.fromkeys(int(leg.account_id) for leg in legs))
        marks = ",".join("?" for _ in unique_ids)
        currencies: dict[int, str] = {}
        balances: dict[int, tuple[int, int, str, str]] = {}
        for aid, currency, bal, is_ext, acct_kind, owner_type in self.store.query_tuples(
            "SELECT id, currency_code, balance_cents, is_external, kind, owner_type "
            f"FROM accounts WHERE id IN ({marks})",
            unique_ids,
        ):
            iaid = int(aid)
            currencies[iaid] = str(currency or "USD")
            balances[iaid] = (
                int(bal),
                int(is_ext),
                str(acct_kind or ""),
                str(owner_type or ""),
            )

        totals: dict[str, int] = {}
        net_deltas: dict[int, int] = {}
        for leg in legs:
            aid = int(leg.account_id)
            currency = currencies.get(aid)
            if currency is None:
                raise LedgerError(f"account {aid} does not exist (txn '{kind}')")
            delta = int(leg.delta_cents)
            if balances[aid][3] == "education_enrollment":
                allowed_kind = (kind == "education_prepaid_tuition" if delta > 0
                                else kind in ("education_earned_tuition", "education_tuition_refund"))
                if not allowed_kind:
                    raise LedgerError("education escrow may settle recorded tuition only")
            totals[currency] = totals.get(currency, 0) + delta
            net_deltas[aid] = net_deltas.get(aid, 0) + delta
        unbalanced = {currency: total for currency, total in totals.items() if total != 0}
        if unbalanced:
            raise LedgerError(
                f"unbalanced transaction '{kind}' by currency: {unbalanced}; legs={legs}"
            )
        if self.enforce_non_negative_balances:
            for aid, delta in net_deltas.items():
                bal, is_ext, acct_kind, owner_type = balances[aid]
                if self._is_non_negative_guarded(is_ext, acct_kind, owner_type) and bal + delta < 0:
                    raise LedgerError(
                        f"negative balance rejected for non-external account {aid} "
                        f"(kind={acct_kind}, balance={bal}, delta={delta}, txn='{kind}')"
                    )

        now = datetime.now(timezone.utc).isoformat()
        transaction_currency = next(iter(totals)) if len(totals) == 1 else "MULTI"
        txn_id = self.store.insert("transactions", tick=tick, kind=kind, memo=memo,
                                   created_at=now, currency_code=transaction_currency)

        # For counter_account annotation on 2-leg txns (the common case).
        counter = None
        if len(legs) == 2:
            counter = {legs[0].account_id: legs[1].account_id,
                       legs[1].account_id: legs[0].account_id}

        upd_rows = [(int(leg.delta_cents), int(leg.account_id)) for leg in legs]
        entry_rows = [
            (
                tick, txn_id, int(leg.account_id), int(leg.delta_cents),
                counter.get(leg.account_id) if counter else None,
                leg.memo or memo,
            )
            for leg in legs
        ]
        self.store.executemany(
            "UPDATE accounts SET balance_cents = balance_cents + ? WHERE id=?",
            upd_rows,
        )
        self.store.executemany(
            "INSERT INTO ledger_entries "
            "(tick, txn_id, account_id, delta_cents, counter_account_id, memo) "
            "VALUES (?,?,?,?,?,?)",
            entry_rows,
        )
        return txn_id

    def _resolve_currencies(self, account_ids: set[int]) -> dict[int, str]:
        """Return account_id -> currency_code using a rollback-safe cache."""
        gen = getattr(self.store, "_rollback_generation", 0)
        if self._currency_cache_gen != gen:
            self._account_currency_cache.clear()
            self._currency_cache_gen = gen
        cache = self._account_currency_cache
        missing = [aid for aid in account_ids if aid not in cache]
        if missing:
            missing.sort()
            for start in range(0, len(missing), 500):
                chunk = missing[start:start + 500]
                marks = ",".join("?" for _ in chunk)
                for acct_id, currency_code in self.store.query_tuples(
                    f"SELECT id, currency_code FROM accounts WHERE id IN ({marks})",
                    chunk,
                ):
                    cache[int(acct_id)] = str(currency_code or "USD")
        return cache

    def _touches_education_escrow(self, account_ids):
        # The common batch fast path must not bypass per-leg restrictions.
        escrows = {int(row[0]) for row in self.store.query_tuples(
            "SELECT id FROM accounts WHERE owner_type='education_enrollment'")}
        return bool(escrows) and any(int(account_id) in escrows for account_id in account_ids)

    def post_batch(
        self,
        tick: int,
        entries: list[tuple[str, list[Leg], str]],
    ) -> list[int]:
        """Post multiple balanced transactions in one batched SQLite write.

        Preserves exact per-transaction validation, sequential ``txn_id`` assignment,
        ``counter_account_id`` annotation, and trigger-maintained ledger totals.
        Falls back to per-transaction ``post()`` when a Semantics-20 cash receipt
        hook is attached so receipt hooks observe each individual transaction.
        """
        if not entries:
            return []
        if (getattr(self, "cash_receipt_hook", None) is not None or
                self._touches_education_escrow(leg.account_id for _, legs, _ in entries for leg in legs)):
            with self.store.savepoint("ledger_post_batch"):
                return [self.post(tick, kind, legs, memo=memo) for kind, legs, memo in entries]

        with self.store.savepoint("ledger_post_batch"):
            needed_set = {
                int(leg.account_id)
                for _, legs, _ in entries
                for leg in legs
            }
            currencies_by_acct = self._resolve_currencies(needed_set)
            enforce_nn = self.enforce_non_negative_balances
            running_meta = self._load_account_balances(needed_set) if enforce_nn else None
            running_bal = (
                {aid: meta[0] for aid, meta in running_meta.items()}
                if running_meta is not None
                else None
            )

            now = datetime.now(timezone.utc).isoformat()
            base_txn_id = int(self.store.scalar(
                "SELECT COALESCE(MAX(id), 0) FROM transactions", default=0))
            txn_rows: list[tuple] = []
            entry_rows: list[tuple] = []
            acct_deltas: dict[int, int] = {}
            txn_ids: list[int] = []
            cget = currencies_by_acct.get
            dget = acct_deltas.get
            txn_append = txn_rows.append
            entry_append = entry_rows.append
            id_append = txn_ids.append

            for offset, (kind, legs, memo) in enumerate(entries, start=1):
                n_legs = len(legs)
                if n_legs == 2 and not enforce_nn:
                    l0, l1 = legs[0], legs[1]
                    a0 = int(l0.account_id)
                    a1 = int(l1.account_id)
                    d0 = int(l0.delta_cents)
                    d1 = int(l1.delta_cents)
                    c0 = cget(a0)
                    c1 = cget(a1)
                    if c0 is not None and c0 == c1 and d0 + d1 == 0:
                        txn_id = base_txn_id + offset
                        id_append(txn_id)
                        txn_append((txn_id, tick, kind, memo, now, c0))
                        acct_deltas[a0] = dget(a0, 0) + d0
                        acct_deltas[a1] = dget(a1, 0) + d1
                        entry_append((tick, txn_id, a0, d0, a1, l0.memo or memo))
                        entry_append((tick, txn_id, a1, d1, a0, l1.memo or memo))
                        continue
                if not n_legs:
                    raise LedgerError(f"empty transaction '{kind}'")
                totals: dict[str, int] = {}
                txn_net: dict[int, int] = {}
                for leg in legs:
                    aid = int(leg.account_id)
                    currency = cget(aid)
                    if currency is None:
                        raise LedgerError(f"account {aid} does not exist (txn '{kind}')")
                    delta = int(leg.delta_cents)
                    totals[currency] = totals.get(currency, 0) + delta
                    if enforce_nn:
                        txn_net[aid] = txn_net.get(aid, 0) + delta
                unbalanced = {c: t for c, t in totals.items() if t != 0}
                if unbalanced:
                    raise LedgerError(
                        f"unbalanced transaction '{kind}' by currency: {unbalanced}; legs={legs}"
                    )
                if enforce_nn and running_meta is not None and running_bal is not None:
                    for aid, delta in txn_net.items():
                        _, is_ext, acct_kind, owner_type = running_meta[aid]
                        cur_bal = running_bal[aid]
                        if self._is_non_negative_guarded(is_ext, acct_kind, owner_type) and cur_bal + delta < 0:
                            raise LedgerError(
                                f"negative balance rejected for non-external account {aid} "
                                f"(kind={acct_kind}, balance={cur_bal}, delta={delta}, txn='{kind}')"
                            )
                    for aid, delta in txn_net.items():
                        running_bal[aid] += delta
                txn_id = base_txn_id + offset
                id_append(txn_id)
                txn_currency = next(iter(totals)) if len(totals) == 1 else "MULTI"
                txn_append((txn_id, tick, kind, memo, now, txn_currency))
                counter = None
                if n_legs == 2:
                    counter = {
                        int(legs[0].account_id): int(legs[1].account_id),
                        int(legs[1].account_id): int(legs[0].account_id),
                    }
                for leg in legs:
                    aid = int(leg.account_id)
                    delta = int(leg.delta_cents)
                    acct_deltas[aid] = dget(aid, 0) + delta
                    entry_append((
                        tick, txn_id, aid, delta,
                        counter.get(aid) if counter else None,
                        leg.memo or memo,
                    ))

            # Multi-row INSERTs (<=120 rows = 720 bind params < SQLite's 999 legacy cap)
            # cut CPython-to-SQLite per-row binding overhead roughly in half vs executemany.
            conn = self.store.conn
            with self.store._op_lock():
                n_txns = len(txn_rows)
                for start in range(0, n_txns, _POST_BATCH_CHUNK):
                    part = txn_rows[start:start + _POST_BATCH_CHUNK]
                    if len(part) == _POST_BATCH_CHUNK:
                        conn.execute(_POST_BATCH_TXN_SQL, tuple(chain.from_iterable(part)))
                    else:
                        vals = ",".join("(?,?,?,?,?,?)" for _ in part)
                        conn.execute(
                            "INSERT INTO transactions (id, tick, kind, memo, created_at, currency_code) "
                            f"VALUES {vals}",
                            tuple(chain.from_iterable(part)),
                        )
                upd_rows = [(delta, aid) for aid, delta in acct_deltas.items() if delta != 0]
                if upd_rows:
                    conn.executemany(
                        "UPDATE accounts SET balance_cents = balance_cents + ? WHERE id=?",
                        upd_rows,
                    )
                n_entries = len(entry_rows)
                for start in range(0, n_entries, _POST_BATCH_CHUNK):
                    part = entry_rows[start:start + _POST_BATCH_CHUNK]
                    if len(part) == _POST_BATCH_CHUNK:
                        conn.execute(_POST_BATCH_ENTRY_SQL, tuple(chain.from_iterable(part)))
                    else:
                        vals = ",".join("(?,?,?,?,?,?)" for _ in part)
                        conn.execute(
                            "INSERT INTO ledger_entries "
                            "(tick, txn_id, account_id, delta_cents, counter_account_id, memo) "
                            f"VALUES {vals}",
                            tuple(chain.from_iterable(part)),
                        )
            return txn_ids

    def post_pair_transfers_batch(
        self,
        tick: int,
        kind: str,
        transfers: list[tuple[int, int, int]],
        *,
        memo: str = "",
        credit_memo: str = "",
        debit_memo: str = "",
    ) -> list[int]:
        """Fast-path batched posting for homogeneous 2-leg same-currency transfers.

        Each tuple in ``transfers`` is ``(credit_account_id, debit_account_id, amount_cents)``.
        Performs full account existence and currency-conservation checks identically
        to ``post_batch``, while avoiding thousands of intermediate ``Leg`` objects.
        """
        if not transfers:
            return []
        if (getattr(self, "cash_receipt_hook", None) is not None or
                self._touches_education_escrow(aid for to, frm, _ in transfers for aid in (to, frm))):
            with self.store.savepoint("ledger_post_batch"):
                return [
                    self.post(
                        tick,
                        kind,
                        [Leg(to_id, amt, credit_memo), Leg(from_id, -amt, debit_memo)],
                        memo=memo,
                    )
                    for to_id, from_id, amt in transfers
                ]

        with self.store.savepoint("ledger_post_batch"):
            needed_set: set[int] = set()
            normalized_transfers: list[tuple[int, int, int]] = []
            for raw_to, raw_from, raw_amt in transfers:
                to_id = int(raw_to)
                from_id = int(raw_from)
                amt = int(raw_amt)
                needed_set.add(to_id)
                needed_set.add(from_id)
                normalized_transfers.append((to_id, from_id, amt))
            currencies_by_acct = self._resolve_currencies(needed_set)
            enforce_nn = self.enforce_non_negative_balances
            running_meta = self._load_account_balances(needed_set) if enforce_nn else None
            running_bal = (
                {aid: meta[0] for aid, meta in running_meta.items()}
                if running_meta is not None
                else None
            )

            now = datetime.now(timezone.utc).isoformat()
            base_txn_id = int(self.store.scalar(
                "SELECT COALESCE(MAX(id), 0) FROM transactions", default=0))
            txn_params: list = []
            entry_params: list = []
            acct_deltas: dict[int, int] = {}
            txn_ids: list[int] = []
            cget = currencies_by_acct.get
            dget = acct_deltas.get
            txn_extend = txn_params.extend
            entry_extend = entry_params.extend
            id_append = txn_ids.append
            cmemo = credit_memo or memo
            dmemo = debit_memo or memo

            for offset, (to_id, from_id, amt) in enumerate(normalized_transfers, start=1):
                c0 = cget(to_id)
                if c0 is None:
                    raise LedgerError(f"account {to_id} does not exist (txn '{kind}')")
                c1 = cget(from_id)
                if c1 is None:
                    raise LedgerError(f"account {from_id} does not exist (txn '{kind}')")
                if c0 != c1:
                    raise LedgerError(
                        f"unbalanced transaction '{kind}' by currency: {{{c0!r}: {amt}, {c1!r}: {-amt}}}"
                    )
                if enforce_nn and running_meta is not None and running_bal is not None and to_id != from_id:
                    _, to_ext, to_kind, to_owner = running_meta[to_id]
                    _, from_ext, from_kind, from_owner = running_meta[from_id]
                    if self._is_non_negative_guarded(to_ext, to_kind, to_owner) and running_bal[to_id] + amt < 0:
                        raise LedgerError(
                            f"negative balance rejected for non-external account {to_id} "
                            f"(kind={to_kind}, balance={running_bal[to_id]}, delta={amt}, txn='{kind}')"
                        )
                    if self._is_non_negative_guarded(from_ext, from_kind, from_owner) and running_bal[from_id] - amt < 0:
                        raise LedgerError(
                            f"negative balance rejected for non-external account {from_id} "
                            f"(kind={from_kind}, balance={running_bal[from_id]}, delta={-amt}, txn='{kind}')"
                        )
                    running_bal[to_id] += amt
                    running_bal[from_id] -= amt
                txn_id = base_txn_id + offset
                id_append(txn_id)
                txn_extend((txn_id, tick, kind, memo, now, c0))
                acct_deltas[to_id] = dget(to_id, 0) + amt
                acct_deltas[from_id] = dget(from_id, 0) - amt
                entry_extend((
                    tick, txn_id, to_id, amt, from_id, cmemo,
                    tick, txn_id, from_id, -amt, to_id, dmemo,
                ))

            conn = self.store.conn
            step = _POST_BATCH_CHUNK * 6
            with self.store._op_lock():
                n_txn_p = len(txn_params)
                for start in range(0, n_txn_p, step):
                    part = txn_params[start:start + step]
                    if len(part) == step:
                        conn.execute(_POST_BATCH_TXN_SQL, part)
                    else:
                        vals = ",".join("(?,?,?,?,?,?)" for _ in range(len(part) // 6))
                        conn.execute(
                            "INSERT INTO transactions (id, tick, kind, memo, created_at, currency_code) "
                            f"VALUES {vals}",
                            part,
                        )
                upd_rows = [(delta, aid) for aid, delta in acct_deltas.items() if delta != 0]
                if upd_rows:
                    conn.executemany(
                        "UPDATE accounts SET balance_cents = balance_cents + ? WHERE id=?",
                        upd_rows,
                    )
                n_entry_p = len(entry_params)
                for start in range(0, n_entry_p, step):
                    part = entry_params[start:start + step]
                    if len(part) == step:
                        conn.execute(_POST_BATCH_ENTRY_SQL, part)
                    else:
                        vals = ",".join("(?,?,?,?,?,?)" for _ in range(len(part) // 6))
                        conn.execute(
                            "INSERT INTO ledger_entries "
                            "(tick, txn_id, account_id, delta_cents, counter_account_id, memo) "
                            f"VALUES {vals}",
                            part,
                        )
            return txn_ids

    def transfer(self, tick: int, from_acct: int, to_acct: int, amount_cents: int,
                 kind: str = "transfer", memo: str = "") -> int:
        """Move money between two accounts. Handles inter-bank reserve settlement.

        A cross-bank deposit move also settles reserves between the two banks so a
        bank's reserves actually drain during a run (TECH-SPEC §9)."""
        if amount_cents <= 0:
            raise LedgerError(f"transfer amount must be positive, got {amount_cents}")
        legs = [Leg(from_acct, -amount_cents, memo), Leg(to_acct, amount_cents, memo)]

        rows = {
            int(aid): (bid, k, str(cur or "USD"))
            for aid, bid, k, cur in self.store.query_tuples(
                "SELECT id, bank_id, kind, currency_code FROM accounts WHERE id IN (?,?)",
                (from_acct, to_acct),
            )
        }
        if int(from_acct) == int(to_acct):
            raise LedgerError("direct transfer requires two distinct accounts")
        f = rows.get(int(from_acct))
        t = rows.get(int(to_acct))
        if f is None or t is None or f[2] != t[2]:
            raise LedgerError("direct transfer requires accounts in the same currency; use the FX market")
        if f[0] and t[0] and f[0] != t[0] \
                and f[1] in ("checking", "savings") and t[1] in ("checking", "savings"):
            from_reserve = self._bank_reserve(int(f[0]))
            to_reserve = self._bank_reserve(int(t[0]))
            if from_reserve and to_reserve:
                if self.enforce_non_negative_balances:
                    avail = max(0, self.balance(from_reserve))
                    if avail >= amount_cents:
                        legs += [Leg(from_reserve, -amount_cents, "reserve settlement"),
                                 Leg(to_reserve, amount_cents, "reserve settlement")]
                    else:
                        overdraft = amount_cents - avail
                        clearing = self._ensure_bank_clearing_payable(int(f[0]), f[2])
                        if avail > 0:
                            legs.append(Leg(from_reserve, -avail, "reserve settlement"))
                        legs.append(Leg(clearing, -overdraft, "interbank clearing overdraft"))
                        legs.append(Leg(to_reserve, amount_cents, "reserve settlement"))
                else:
                    legs += [Leg(from_reserve, -amount_cents, "reserve settlement"),
                             Leg(to_reserve, amount_cents, "reserve settlement")]
        return self.post(tick, kind, legs, memo=memo)

    def deposit_settlement_legs(
        self, source_id: int, payouts: list[tuple[int, int]], *, before_txn_id: int | None = None,
    ) -> list[Leg]:
        """Canonical reserve legs for one atomic multi-recipient deposit payment.

        Historical verification reconstructs available reserves before the
        recorded transaction and never creates a clearing account.
        """
        source = self.store.query_one("SELECT bank_id,kind,currency_code FROM accounts WHERE id=?", (source_id,))
        if source is None or not source["bank_id"] or source["kind"] not in ("checking", "savings"):
            return []
        source_bank = int(source["bank_id"])
        from_reserve = self._bank_reserve(source_bank)
        if from_reserve is None:
            return []
        available = None
        legs = []
        for target_id, amount in payouts:
            if amount <= 0:
                continue
            target = self.store.query_one("SELECT bank_id,kind,currency_code FROM accounts WHERE id=?", (target_id,))
            if (target is None or not target["bank_id"] or target["bank_id"] == source_bank
                    or target["kind"] not in ("checking", "savings")):
                continue
            to_reserve = self._bank_reserve(int(target["bank_id"]))
            if to_reserve is None:
                continue
            reserve_part = amount
            if self.enforce_non_negative_balances:
                if available is None:
                    available = max(0, self.balance(from_reserve) if before_txn_id is None else int(self.store.scalar(
                        "SELECT COALESCE(SUM(delta_cents),0) FROM ledger_entries WHERE account_id=? AND txn_id<?",
                        (from_reserve, before_txn_id))))
                reserve_part = min(available, amount)
                available -= reserve_part
            if reserve_part:
                legs.append(Leg(from_reserve, -reserve_part, "reserve settlement"))
            if reserve_part < amount:
                clearing = (self._ensure_bank_clearing_payable(source_bank, source["currency_code"])
                            if before_txn_id is None else self._bank_clearing_payable(source_bank, source["currency_code"]))
                if clearing is None:
                    raise LedgerError("recorded interbank settlement lacks clearing account")
                legs.append(Leg(clearing, reserve_part - amount, "interbank clearing overdraft"))
            legs.append(Leg(to_reserve, amount, "reserve settlement"))
        return legs

    def _bank_clearing_payable(self, bank_id: int, currency_code: str) -> Optional[int]:
        currency = str(currency_code or "USD").upper()
        row = self.store.query_one(
            "SELECT id FROM accounts WHERE owner_type='bank' AND owner_id=? "
            "AND kind='clearing_payable' AND currency_code=? ORDER BY id LIMIT 1",
            (int(bank_id), currency),
        )
        return int(row["id"]) if row is not None else None

    def _ensure_bank_clearing_payable(self, bank_id: int, currency_code: str) -> int:
        currency = str(currency_code or "USD").upper()
        existing = self._bank_clearing_payable(bank_id, currency)
        if existing is not None:
            return existing
        return self.create_account(
            "bank",
            int(bank_id),
            "clearing_payable",
            bank_id=int(bank_id),
            label=f"bank:{int(bank_id)}:clearing_payable",
            currency_code=currency,
        )

    def transfer_matches_legs(
        self,
        actual_legs: dict[int, int],
        source: Any,
        target: Any,
        amount_cents: int,
        *,
        base_expected: Optional[dict[int, int]] = None,
    ) -> bool:
        """Verify that posted ledger legs match a Ledger.transfer settlement.

        Always accepts standard reserve-only interbank legs. When
        `enforce_non_negative_balances` is enabled, also accepts a split
        between `from_reserve` (`0 <= avail < amount_cents`) and the source
        bank's `clearing_payable` account (`overdraft = amount_cents - avail > 0`).
        """
        amount = int(amount_cents)
        base = (
            {int(k): int(v) for k, v in base_expected.items()}
            if base_expected is not None
            else {int(source["id"]): -amount, int(target["id"]): amount}
        )
        actual = {int(k): int(v) for k, v in actual_legs.items()}
        cross_bank = (
            bool(source["bank_id"])
            and bool(target["bank_id"])
            and int(source["bank_id"]) != int(target["bank_id"])
            and source["kind"] in ("checking", "savings")
            and target["kind"] in ("checking", "savings")
        )
        if not cross_bank:
            return actual == {k: v for k, v in base.items() if v}

        from_reserve = self._bank_reserve(int(source["bank_id"]))
        to_reserve = self._bank_reserve(int(target["bank_id"]))
        if not (from_reserve and to_reserve):
            return actual == {k: v for k, v in base.items() if v}

        reserve_only = dict(base)
        reserve_only[from_reserve] = reserve_only.get(from_reserve, 0) - amount
        reserve_only[to_reserve] = reserve_only.get(to_reserve, 0) + amount
        if actual == {k: v for k, v in reserve_only.items() if v}:
            return True

        if not self.enforce_non_negative_balances:
            return False

        currency = str(source["currency_code"] or "USD").upper()
        clearing_id = self._bank_clearing_payable(int(source["bank_id"]), currency)
        if clearing_id is None:
            return False

        base_clearing = base.get(clearing_id, 0)
        overdraft = base_clearing - actual.get(clearing_id, 0)
        if not (0 < overdraft <= amount):
            return False

        avail = amount - overdraft
        split_expected = dict(base)
        if avail > 0:
            split_expected[from_reserve] = split_expected.get(from_reserve, 0) - avail
        split_expected[clearing_id] = base_clearing - overdraft
        split_expected[to_reserve] = split_expected.get(to_reserve, 0) + amount
        return actual == {k: v for k, v in split_expected.items() if v}

    def _bank_reserve(self, bank_id: int) -> Optional[int]:
        gen = int(getattr(self.store, "_rollback_generation", 0))
        if self._bank_reserve_cache_gen != gen:
            self._bank_reserve_cache.clear()
            self._bank_reserve_cache_gen = gen
        cached = self._bank_reserve_cache.get(bank_id)
        if cached is not None:
            return cached
        v = self.store.scalar("SELECT reserve_account_id FROM banks WHERE id=?", (bank_id,))
        if v is not None:
            res = int(v)
            self._bank_reserve_cache[bank_id] = res
            return res
        return None

    # ── reconciliation (PRD R1) ──────────────────────────────────────────────
    def reconcile(self) -> tuple[bool, dict]:
        """Return (ok, diagnostics). Checks:
          1. grand sum of all balances == 0 per currency (double-entry conservation);
          2. each account's materialised balance == sum of its ledger deltas;
          3. under non-negativity enforcement, no non-external account has balance < 0.
        """
        currency_sums = {
            str(cur or "USD"): int(total or 0)
            for cur, total in self.store.query_tuples(
                "SELECT currency_code, COALESCE(SUM(balance_cents),0) AS total "
                "FROM accounts GROUP BY currency_code"
            )
        }
        grand = sum(currency_sums.values())
        mismatches = self.store.query_tuples(
            "SELECT a.id, a.label, a.balance_cents, COALESCE(le.total_cents,0) "
            "FROM accounts a "
            "LEFT JOIN account_ledger_totals le ON le.account_id = a.id "
            "WHERE a.balance_cents <> COALESCE(le.total_cents,0)"
        )
        liability_marks = ",".join("?" for _ in LIABILITY_ACCOUNT_KINDS)
        neg_clause = f" AND owner_type <> 'central_bank' AND kind NOT IN ({liability_marks})"
        if self.allow_negative_equity:
            neg_clause += " AND kind <> 'equity'"
        negatives = self.store.query_tuples(
            "SELECT id, label, kind, balance_cents FROM accounts "
            f"WHERE is_external=0 AND balance_cents < 0{neg_clause} ORDER BY id",
            tuple(sorted(LIABILITY_ACCOUNT_KINDS)),
        )
        currencies_conserved = all(value == 0 for value in currency_sums.values())
        non_negative_ok = (len(negatives) == 0) if self.enforce_non_negative_balances else True
        ok = currencies_conserved and (len(mismatches) == 0) and non_negative_ok
        diag = {
            "grand_sum_cents": grand,
            "conserved": currencies_conserved,
            "currency_sums": currency_sums,
            "account_mismatches": [
                {"account_id": int(mid), "label": label,
                 "stored": int(bal), "recomputed": int(recomputed)}
                for mid, label, bal, recomputed in mismatches
            ],
            "non_negative_enforced": self.enforce_non_negative_balances,
            "negative_non_external_accounts": [
                {"account_id": int(aid), "label": label,
                 "kind": kind, "balance_cents": int(bal)}
                for aid, label, kind, bal in negatives
            ],
        }
        return ok, diag

    def total_deposits_cents(self) -> int:
        return int(self.store.scalar(
            "SELECT COALESCE(SUM(balance_cents),0) FROM accounts WHERE kind IN ('checking','savings')",
            default=0))
