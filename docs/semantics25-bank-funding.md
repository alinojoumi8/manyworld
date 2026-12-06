# Semantics 25: cash-funded credit under stress (MW-30)

## Contract

The existing lending, repayment, liquidity support and bank-failure model is
unchanged unless a run explicitly provides `bank_funding` with engine semantics
25. Both study arms retain the same underwriting constraints; they differ only
in which **existing** bank cash balances may finance a new loan.

- `reserves_only`: lend only from reserves above the projected reserve floor.
- `capital_supplemented`: when reserves alone do not suffice, transfer the exact
  shortfall out of the bank's existing equity cash account before disbursement.
  Retain the declared minimum cash capital buffer against the projected active
  loan book. No transfer is made on rejection. In the nightly liquidity sweep,
  the supplemented bank can also mobilize spare cash capital against the exact
  reserve shortfall, without crossing that same capital buffer. Uncovered
  shortfalls proceed to the existing liquidity-support and failure path.
  Outstanding nightly central-bank requests are retired only when the floor
  is met; deposit-transfer requests retain their separately recorded outflow.
  Settlement retires only the matching customer/source/destination request
  atomically, even if the retried amount changed, so an already completed
  transfer cannot later attract central-bank support. A pending outflow is
  limited to the customer's currently available source cash.
  Approved partial support cannot exceed the specific remaining shortfall,
  and interbank donors retain their own declared reserve floor.
- Reserve floor: ceiling of the bank's configured reserve requirement times
  projected deposit balances including the proposed loan, plus unpaid clearing
  obligations. Lending is restricted to deposits at the same open bank, in its
  currency, so these projections have the same borrower and bank counterparties.
- Require verified borrower cash backing at origination, after subtracting the
  pledges already supporting active loans. The pledge is **not** a lock or
  escrow; subsequent spending can leave it impaired. At ordinary default only
  actual remaining cash can be seized. At firm bankruptcy the existing senior
  bank waterfall may recover additional available cash. Charge-offs use the
  remaining capital cash; report any portion not absorbed by that wallet.
  Estate settlement retains the pre-existing estate claim and accounting loss
  treatment (including possible capital deficit), to preserve its recovery
  contract. A deficit blocks further capital-funded lending or support.
- Firm repayment capacity: signed settled operating cash flows over the declared
  trailing window (excluding same-day and later entries), scaled to a 30-tick
  payment period. Compare with existing and proposed scheduled debt service.
  Financing and endowments do not qualify as revenue. Settled tuition,
  insurance premiums and claims, medical fees, and cross-border sale/purchase
  legs are included alongside goods, inputs and wages. Firm loans must have an
  active borrower and positive operating evidence when coverage is required.
- Record the underwriting inputs, decision and reason; approval records the
  loan and funding/disbursement transaction references. Borrower cash and
  account evidence remains in the local recorded research artifact, not the
  observer event payload; private bank snapshots and capital-support cash
  amounts are similarly redacted.
  Existing transaction and
  event tables are already part of canonical replay/hash contract v14, so there
  is no new schema or reinterpretation of historical history.

This is a deliberately simplified cash-stock model. Deposits remain modeled
cash accounts; the dedicated equity wallet is not regulatory/accounting equity,
collateral is not secured by a real lien, and there is no endogenous deposit
creation, risk-weighted regulatory capital, or forecast of real bank behavior.
The opt-in floor constrains lending, not a guarantee of continued solvency.

## Reproduction

```bash
source .venv/bin/activate
python -m pytest -q tests/test_semantics25_bank_funding.py
python -m research.bank_funding_experiment --output /path/to/new/study
```

The experiment holds the seed, credit request, actual supplier sale, loan terms
and other policies fixed. The output directory contains each recorded world,
its separate replay and validated export, and the comparison with canonical
hashes and source checksums. It does not overwrite an earlier study.

For enabled profiles, the participant loan form and native bounded options use
the borrower's actual deposit bank and expose a whole-cent cash collateral
pledge. A pledge does not move cash or imply a successful loan. The scripted
founder requests an affordable pledge rather than silently assuming collateral.
The bank's live underwriting decision remains authoritative at execution.
Prepared bank approvals use the same projected reserve and capital floors as
origination to bound total principal. Borrower cash flow, collateral and
identity still require live underwriting. Entrepreneurship-enabled worlds
continue to require the supplied startup pitch authorization; unavailable
credit is not a bypass of that contract.
