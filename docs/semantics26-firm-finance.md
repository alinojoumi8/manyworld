# Semantics 26 — firm cash flow, disclosure and securities (MW-31)

## Information and accounting contract

Select `runs/firm-finance-rehearsal.yaml` for this prospective daily-world
contract. Semantics 1–25 continue to use their recorded observations and action
behavior. There is no new schema or change to the hash-contract-v14 table set.

- A listed security's decision catalog reports its currency, prior completed
  day's latest distinct-party execution or actual IPO clearing price, and the
  latest permitted issuer-published disclosure. Each observation has a date
  and source identity. Until a price or disclosure exists, it is absent, not
  zero or a synthetic first price. Same-day publication, trades and listing
  changes become visible in the following morning information set.
- The controller may use the existing `publish_disclosure` action to publish
  measured facts only during the active execution day (not a committed or future day).
  The normal scripted founder reviews publication when there
  is no previous disclosure or it is at least 30 days old, without replacing an
  otherwise needed household decision; typed and participant
  paths offer the same authorized choice. There is no automatic omniscient
  release. Published cash-per-share is explicitly a stale-able cash heuristic,
  **not** book equity, a guaranteed redemption value, or a fair-value estimate.
  Prepared autonomous cash-acquisition consideration likewise ranks and prices
  eligible targets only by completed public cash disclosures, subject to the
  acquirer's own affordable cash. Without a publication there is no automatic
  price proposal; authorized actors may still negotiate explicit terms.
- The publication records the existing sale event IDs and a ledger-entry
  frontier at execution. The cash-flow period includes actual settled legs
  through that frontier, not later same-day settlements. Opening cash plus
  signed operating inflow/outflow, primary-equity proceeds, debt proceeds,
  debt settlement and other net legs equals closing cash. Operating categories
  reuse the Semantics 25 definition. Transfers/other unknown categories remain
  separate; financing is not earned revenue. The legacy `revenue_cents` and
  sale-event references cover recorded retail `goods_sale` totals, not total
  accrual revenue or wholesale supplier sales. Fulfilled supplier sales are
  included in settled operating cash inflow. Published aggregates contain no
  loan counterparties, private cap table, term-sheet contents, or entry IDs.
- The public catalog and Jev observation expose only allowed published fields.
  Raw live cash, wallet/debt balances, inventories and hidden books do not enter
  the listed-equity catalog. Public goods offers are still public offers;
  the operator/controller's existing private context does not become public.
  Observer event pages, live tick, causal views and agent action results
  omit new private accounting links, including modern merger, VC and trade
  settlement IDs. Participant completion events and status/history endpoints
  likewise show publication/merger status rather than private raw results.
  The disclosure row and publication event commit atomically.
  Uncommitted publications are not exposed by event feeds or causal lookups;
  observer action results report publication status, not the disclosure facts.
  After commit the public event and next morning listing expose the published
  facts. An upgraded fork preserves the originating legacy event/action shape.

## Corporate actions and private research receipt

`research.firm_finance.firm_finance_receipt(store, firm_id, tick)` is a private
operator-only receipt for a committed tick. It reads dated founder/float,
inheritance, estate sales, equity funding, IPO allocation, trade, disclosure,
loan and corporate-action journals. It checks primary equity and credit cash
legs, links each secondary trade directly to its settlement transaction and compares cash journals without treating a secondary sale
as issuer funding, and reconstructs per-holder quantities. At the terminal
committed day it compares with the actual cap table, outstanding shares,
issuer cash and active principal. It rejects duplicate cash references,
unrecognized share movements and settlement accounts belonging to other
holders. The receipt verifies canonical same-currency transfers including
required interbank reserve and clearing legs, not just the two wallet legs;
secondary trade settlement must also use the issuer's currency and each
trade transaction must have exactly one claim across all issuers.
Executed trade quantities are linked to their recorded buy and sell orders;
at the terminal committed day they must account for every filled share,
including partial and cancelled orders. Historical order rows only retain
their current remainder, so a historical receipt checks a bounded prefix
rather than asserting that a later fill was already present.
It rejects negative ownership at completed-day boundaries and requires
at least one feasible nonnegative ordering of that day's ownership movements,
preserving each source journal's recorded sequence and any common event
order explicitly linked to a primary issuance, trade or estate sale. It
detects circular transfers and sales before recorded issuance without opening
shares, but does not claim that unrelated journal IDs establish intraday order.
A missing or contradictory receipt is an
error rather than a made-up historical balance. Historical debt reconciliation
requires the explicit Semantics 25 bank funding contract inherited by the
rehearsal profile, including uniquely claimed bank charge-offs to the
currency's loss sink and dated closure evidence for historical noncash defaults.
A loan marked closed in the selected snapshot without its committed closure
receipt fails closed. If only partially persisted active-day state is
available, retry after commit rather than certify a pending closure.
An upgraded fork retains its original historical payloads. The private receipt
requires complete versioned finance evidence for the issuer and will reject
inherited records that lack it (for example, pre-26 merger ownership frontiers);
it does not fabricate missing history. Replay of those legacy records is unchanged.
A tracked persisted day batch reads its actual committed database snapshot,
not tentative writer rows. In-memory write batches cannot provide a separate
committed snapshot and reject receipt requests until release or rollback.
Mutable entity details likewise require an available completed-day snapshot;
when individual phases have committed, the endpoint returns 409 until the
day finishes rather than assigning those rows to the prior day.
A partially persisted active-day diagnostic without a
separate completed-day snapshot does not certify mutable terminal balances:
acceptance requires a committed snapshot with `terminal_reconciled=True`. The private receipt is not a public API or model
input. Read a recorded database
without writing it using `python -m research.firm_finance --database PATH --firm-id 1 --tick 5`.
Keep its holder-level records in private evidence storage.
Disclosure cash is reconciled to the trusted ledger-entry frontier recorded
at publication; each disclosure must match exactly one publication event.
The journals do not independently establish the intraday
ordering of arbitrary ledger entries against that event; this is a
reconciliation check, not proof against a coherently falsified frontier.

IPO allocation reconciles issued quantity times clearing price to the issuer's
ledger proceeds. Startup funding terms and recorded settlement must agree
on currency; issued shares must also match the recorded equity/convertible
formula and the pre-issuance outstanding shares in common event order.
The same equity ratio check applies to VC issuance. A retired issuer cannot
close an accepted funding round.
Bankruptcy extinguishes shares and cancels open orders and unclosed IPO commitments;
dated ownership movements after extinguishment are rejected.
historical snapshots still include the earlier security. The existing cash
merger closes the target listing, cancels resting orders and open IPO commitments, verifies the target
cap table and records exact holder-level consideration/rounding and ownership
journal frontiers with the balanced same-currency cash transaction. Holders
are ordered by type and ID, with the final holder receiving the rounding
remainder; the receipt independently reconstructs that order. Cross-bank
deposit payouts settle reserves and, if required by the ledger guard, clearing
payables in that same transaction. The receipt reconstructs available reserves
immediately before the recorded settlement; it does not accept an arbitrary
clearing split. Primary issuance and ordinary trades after closing are invalid;
later estate succession remains a distinct recorded movement. The
proposal defaults to the acquirer's settlement currency and rejects
mismatched firm currencies; closing rechecks both firms and every holder,
using an existing same-currency wallet when a holder's primary account
has a different currency.
Escheated shares settle in the same-currency government treasury. The
private receipt checks terminal firm status, requires one dated closing per
target and one closing receipt whose parties and price match the agreement,
and uses the closing event itself
to order preceding VC issuances,
so an intervening operational report does not change exact economic replay.
Ownership feasibility is checked separately before and after the recorded
closing frontier. It
reconstructs the payout owners at closing, even when a later same-day
succession changes the retained holdings. Missing settlement accounts fail
closed rather than silently paying a different owner. The underlying target cap table is retained by the
existing merger mechanism (it is **not** a continuing publicly tradable asset).
The receipt does not claim a comprehensive legal acquisition of every target
asset/liability or that share-price change constitutes real production.

No dividend or split mutation is introduced by this link slice; those require
separately specified payout/share-unit, estate custody and return-adjustment
contracts before any total-return claims. Report cash-funded financing and
observed execution marks separately. No real-company valuation or empirical
predictions follow from this synthetic model.

## Paired timing rehearsal

```bash
python -m pytest -q tests/test_semantics26_firm_finance.py
python -m research.firm_finance_experiment --output /path/to/new-evidence-dir
```

The fixed initial declaration, issuer and investor, supplier order, decision
rule and daily schedule are identical; only the authorized issuer publication
day changes (2 vs 4). Non-observer economic seats explicitly decline actions
in both arms. Verify the actual 20-unit, 4,000-cent supplier purchase and its
settlement transaction; only the declared observing investor and issuer
controller place orders. Observers submit the same two-share order rule **only**
when the completed-day disclosure is visible. Check actual market fill timing and linked accepted order participants/limits,
committed issuer cash, financing and share records, exact source/replay
comparison, PRNG state, identical disclosed facts and order anchor across arms,
and exclusively scripted source calls with zero paid provider cost. The experiment is a local
wiring/known-answer rehearsal, not statistical evidence that disclosure has a
particular magnitude or direction of market impact.

## Separate intraday decision (defer)

Keep daily matching unchanged for W8/W9. A proposed future scheduler must
specify deterministic session and sequence IDs, submission/expiry and message
visibility boundaries, one daily aggregation, reserve and share revalidation,
corporate-action order handling, and replay/scale budgets. A benchmark must
first justify the added mechanism and declare what simulated time means.
Neither daily observations nor any future simulated session IDs certify
wall-clock latency arbitrage, HFT, or real market microstructure.
