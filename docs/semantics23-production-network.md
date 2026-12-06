# Semantics 23 — Physical production, suppliers and capital

MW-28 implements a local, same-currency, opt-in physical production network.
Select `engine_semantics_version: 23` and declare `production_network.sites`
at fresh-world genesis. Semantics 1–20 and 22 keep their recorded behavior;
21 remains an unsupported population draft. W6 education remains available
under 23: a school workplace cannot simultaneously be a production site.

## Contracts

All quantities are whole units of a declared firm's existing output product.
Each registered firm has one immutable output identity, recorded opening
finished inventory, and either:

- A finite **source reserve** (e.g., ore stock not yet extracted, or a
  declared pool of equipment not yet prepared for sale). Delivered worker
  time converts one reserve unit into one saleable unit; the reserve declines
  exactly. Genesis inventory is separate and explicitly recorded.
- A recipe requiring positive whole units of named products per output.
  Its material stock starts empty and comes only from funded purchases.

The optional capital contract names a different supplier product, daily
output capacity per installed machine, and lifetime supported output units.
A machine is not usable until an authorized controller installs a previously
purchased unit from the oldest available paid lot. Installation converts that unit from purchased stock into one
immutable capital receipt. On subsequent days each machine has both a daily
limit and a remaining lifetime; each output uses one lifetime unit. Exhausted
machines require purchased replacement units. No free equipment or maintenance
credit is created.

At NIGHT_CLOSE the existing delivered-minutes and integer carry contract
computes labor-supported desired output. A registered firm's actual output is
the minimum of labor, material or reserve capacity, and (where declared)
installed capital. Every attempt, including zero output, records the
limiting capacities and exact quantities. Inputs are consumed FIFO from
fulfilled supplier orders. Equipment acquisition is paid once; usage cost is
allocated by the exact difference of cumulative integer fractions of purchase
cost over lifetime. Usage cost is **not** another ledger cash charge.

Unregistered firms retain the pre-existing system-input purchase, including
its old price and inventory behavior. This distinction is intentional.
Registered firms cannot use the older untyped cross-border shipment path.
Transport and spatial construction remain distinct later work.

## Commands

- `purchase_production_input{buyer_firm_id,supplier_firm_id,quantity,unit_price_cents,request_key}`:
  controller of the buyer may accept a distinct local supplier's posted quote
  for an input explicitly named in its recipe or capital contract. Both
  firms must be active and have real same-currency accounts. Orders are
  all-or-nothing; insufficient cash/stock or a changed expected quote is
  refused and recorded. No partial payment or material delivery happens on
  refusal. Completed and refused order requests are idempotent by actor/key;
  mismatched retries are refused. Request keys use Unicode NFC identity in
  both receipt lookup and canonical hashing, including command-length validation.
  Registered product identifiers must already use NFC spelling so purchase
  matching and canonical hashing cannot disagree.
- `install_production_capital{firm_id,request_key}`: controller installs one
  purchased capital unit. A duplicate successful request is a readback,
  not another machine. Both purchase and installation commands require EXECUTION. Installation is effective from the following day.
  An unavailable input creates no installation.
- Ordinary `set_price`, `buy_goods`, and labor actions continue using existing
  authorization. Registered suppliers accept positive bounded integer-cent
  quotes; paid retail sales also have immutable reconciliation receipts.

Supplier payments move actual cash from the buyer firm to the supplier firm,
through the ledger (including bank settlement); they reduce supplier finished
stock and increase buyer purchased units. Full audits reconstruct opening
plus produced minus supplier and retail sales (including nonnegative stock
at every historical day), labor-supported output and fractional carry recomputed
from delivered allocation receipts, exact FIFO purchase-lot usage, installed
capital life and allocated cost, production limits, and signed ledger legs.
Phase failures halt through the normal reconciliation boundary. No receipts
are rewritten. Schema 32 adds eight permanent journals. Hash-contract-v13
classifies them as authoritative; earlier empty extensions remain compatible. An explicitly migrated copy records its
new schema version and consequently a changed run-metadata digest; the original
source and its exact canonical hashes remain untouched.
Default research export redacts arbitrary order and installation keys in the dedicated journals; authorized recorded action evidence remains part of the existing research contract.

The participant/native decision context shows controlled sites and actual
supplier quotes; catalog identities include exact order terms and reject stale
choices rather than redirecting a purchase. Actions recheck the current terms.
Explicit external administrative cancellations and bound connection-status
changes record ordered CONTROL receipts under 23, so cancelled submissions,
Commons writes and any replacement replay in source event order at the completed-day
boundary. Modeled Commons feed deliveries record their actual frontier (including
empty deliveries); reactions and posts before that frontier are restored first.
A replay-only submission lineage field is excluded from the prospective v13 digest. The City place inspector
shows historical stock, recipe, daily output limits, paid supplier flows and
capital at the selected completed tick. A missing batch is shown as missing,
not as invented output.

## Reproduce the bounded comparison

Activate the project virtualenv, then:

```sh
python -m research.production_network_experiment --output reports/out/production-network-NEW
```

The script runs the same five-day seed-1 profile in two arms. The treatment
doubles the materials firm's posted input quote. Both arms share opening
stocks, reserve quantities, equipment, fixed input and consumer budget
policies, and half cost pass-through into the manufacturer's offered retail
price. It deliberately requests an unavailable supplier quantity. Every
order and sale is a real engine receipt. Both arms interrupt after the
third day's NIGHT_CLOSE, resume, reconcile, export and compare exact recorded
replay without modifying the source.

Report quantities, actual sale prices, stockouts, and batch contribution at
the posted quote (actual consumed material and allocated capital cost).
This contribution excludes opening-stock cost, wages, taxes and other
expenses; it is **not realized profit**. The experiment uses no paid provider,
does not estimate an empirical price, and is not long-horizon acceptance.
