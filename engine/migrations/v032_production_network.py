"""Physical supplier, recipe, and durable capital journals (Semantics 23)."""

NAME = "physical_production_network"
TABLES = frozenset({
    "production_sites", "production_recipe_inputs", "supplier_orders",
    "production_capital", "production_batches", "production_input_uses",
    "production_capital_uses", "production_retail_sales",
})

SQL = """
CREATE TABLE production_sites (
    firm_id INTEGER PRIMARY KEY REFERENCES firms(id),
    product_key TEXT NOT NULL CHECK(length(product_key) BETWEEN 1 AND 96),
    opening_inventory INTEGER NOT NULL CHECK(opening_inventory>=0),
    resource_units INTEGER CHECK(resource_units>=0),
    capital_product_key TEXT,
    machine_daily_units INTEGER,
    machine_lifetime_units INTEGER,
    CHECK((capital_product_key IS NULL AND machine_daily_units IS NULL AND machine_lifetime_units IS NULL)
       OR (capital_product_key IS NOT NULL AND machine_daily_units IS NOT NULL AND machine_lifetime_units IS NOT NULL
           AND machine_daily_units>0 AND machine_lifetime_units>=machine_daily_units))
);
CREATE TABLE production_recipe_inputs (
    firm_id INTEGER NOT NULL REFERENCES production_sites(firm_id),
    product_key TEXT NOT NULL CHECK(length(product_key) BETWEEN 1 AND 96),
    units_per_output INTEGER NOT NULL CHECK(units_per_output>0),
    PRIMARY KEY(firm_id,product_key)
);
CREATE TABLE supplier_orders (
    id INTEGER PRIMARY KEY,
    tick INTEGER NOT NULL CHECK(tick>=0),
    actor_id INTEGER NOT NULL REFERENCES agents(id),
    request_key TEXT NOT NULL CHECK(length(request_key) BETWEEN 1 AND 96),
    buyer_firm_id INTEGER NOT NULL REFERENCES production_sites(firm_id),
    supplier_firm_id INTEGER NOT NULL REFERENCES production_sites(firm_id),
    product_key TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK(quantity>0),
    unit_price_cents INTEGER NOT NULL CHECK(unit_price_cents>0),
    currency_code TEXT NOT NULL,
    buyer_account_id INTEGER NOT NULL REFERENCES accounts(id),
    supplier_account_id INTEGER NOT NULL REFERENCES accounts(id),
    status TEXT NOT NULL CHECK(status IN ('fulfilled','refused')),
    reason TEXT,
    transaction_id INTEGER UNIQUE REFERENCES transactions(id),
    CHECK(buyer_firm_id<>supplier_firm_id),
    CHECK((status='fulfilled' AND reason IS NULL AND transaction_id IS NOT NULL)
       OR (status='refused' AND reason IS NOT NULL AND transaction_id IS NULL)),
    UNIQUE(actor_id,request_key)
);
CREATE INDEX ix_supplier_orders_buyer_product ON supplier_orders(buyer_firm_id,product_key,status,id);
CREATE INDEX ix_supplier_orders_seller ON supplier_orders(supplier_firm_id,status,tick);
CREATE TABLE production_capital (
    id INTEGER PRIMARY KEY,
    firm_id INTEGER NOT NULL REFERENCES production_sites(firm_id),
    actor_id INTEGER NOT NULL REFERENCES agents(id),
    request_key TEXT NOT NULL CHECK(length(request_key) BETWEEN 1 AND 96),
    installed_tick INTEGER NOT NULL CHECK(installed_tick>=0),
    order_id INTEGER NOT NULL REFERENCES supplier_orders(id),
    UNIQUE(actor_id,request_key)
);
CREATE INDEX ix_production_capital_order ON production_capital(order_id);
CREATE INDEX ix_production_capital_firm ON production_capital(firm_id,installed_tick,id);
CREATE TABLE production_batches (
    id INTEGER PRIMARY KEY,
    tick INTEGER NOT NULL CHECK(tick>=1),
    firm_id INTEGER NOT NULL REFERENCES production_sites(firm_id),
    desired_units INTEGER NOT NULL CHECK(desired_units>=0),
    material_capacity INTEGER CHECK(material_capacity>=0),
    resource_capacity INTEGER CHECK(resource_capacity>=0),
    capital_capacity INTEGER CHECK(capital_capacity>=0),
    produced_units INTEGER NOT NULL CHECK(produced_units>=0 AND produced_units<=desired_units),
    material_cost_cents INTEGER NOT NULL CHECK(material_cost_cents>=0),
    capital_use_cost_cents INTEGER NOT NULL CHECK(capital_use_cost_cents>=0),
    CHECK((material_capacity IS NULL)<>(resource_capacity IS NULL)),
    CHECK(material_capacity IS NULL OR produced_units<=material_capacity),
    CHECK(resource_capacity IS NULL OR produced_units<=resource_capacity),
    CHECK(capital_capacity IS NULL OR produced_units<=capital_capacity),
    UNIQUE(firm_id,tick)
);
CREATE TABLE production_input_uses (
    batch_id INTEGER NOT NULL REFERENCES production_batches(id),
    order_id INTEGER NOT NULL REFERENCES supplier_orders(id),
    quantity INTEGER NOT NULL CHECK(quantity>0),
    PRIMARY KEY(batch_id,order_id)
);
CREATE INDEX ix_production_input_uses_order ON production_input_uses(order_id);
CREATE TABLE production_capital_uses (
    batch_id INTEGER NOT NULL REFERENCES production_batches(id),
    capital_id INTEGER NOT NULL REFERENCES production_capital(id),
    quantity INTEGER NOT NULL CHECK(quantity>0),
    cost_cents INTEGER NOT NULL CHECK(cost_cents>=0),
    PRIMARY KEY(batch_id,capital_id)
);
CREATE INDEX ix_production_capital_uses_asset ON production_capital_uses(capital_id);
CREATE TABLE production_retail_sales (
    id INTEGER PRIMARY KEY,
    tick INTEGER NOT NULL CHECK(tick>=0),
    firm_id INTEGER NOT NULL REFERENCES production_sites(firm_id),
    buyer_agent_id INTEGER NOT NULL REFERENCES agents(id),
    buyer_account_id INTEGER NOT NULL REFERENCES accounts(id),
    seller_account_id INTEGER NOT NULL REFERENCES accounts(id),
    quantity INTEGER NOT NULL CHECK(quantity>0),
    unit_price_cents INTEGER NOT NULL CHECK(unit_price_cents>0),
    transaction_id INTEGER NOT NULL UNIQUE REFERENCES transactions(id)
);
CREATE INDEX ix_production_retail_sales_firm ON production_retail_sales(firm_id,tick);
"""
for _table in sorted(TABLES):
    SQL += f"""
CREATE TRIGGER {_table}_immutable BEFORE UPDATE ON {_table}
BEGIN SELECT RAISE(ABORT,'production network journal is immutable'); END;
CREATE TRIGGER {_table}_no_delete BEFORE DELETE ON {_table}
BEGIN SELECT RAISE(ABORT,'production network journal is permanent'); END;
"""


def verify(conn) -> None:
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    objects = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('trigger','index')")}
    indexes = {"ix_supplier_orders_buyer_product","ix_supplier_orders_seller","ix_production_capital_order",
               "ix_production_capital_firm","ix_production_input_uses_order","ix_production_capital_uses_asset",
               "ix_production_retail_sales_firm"}
    if not TABLES <= tables or not (indexes | {
        f"{table}_{suffix}" for table in TABLES for suffix in ("immutable", "no_delete")
    }) <= objects:
        raise RuntimeError("production network schema is missing required journals or constraints")
