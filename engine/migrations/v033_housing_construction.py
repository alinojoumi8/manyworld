"""Prospective material-backed construction terms, deliveries and paid household days."""

NAME = "housing_material_construction"
TABLES = {"construction_material_terms", "construction_material_deliveries", "housing_rent_days", "housing_rent_settlements"}
SQL = """
CREATE TABLE construction_material_terms (
    project_id INTEGER PRIMARY KEY REFERENCES construction_projects(id),
    tick INTEGER NOT NULL CHECK(tick>=0),
    product_key TEXT NOT NULL CHECK(length(product_key) BETWEEN 1 AND 96),
    units_per_work INTEGER NOT NULL CHECK(units_per_work BETWEEN 1 AND 1000),
    daily_rent_cents INTEGER CHECK(daily_rent_cents BETWEEN 1 AND 1000000000)
);
CREATE TABLE construction_material_deliveries (
    contribution_id INTEGER PRIMARY KEY REFERENCES construction_contributions(id),
    supplier_firm_id INTEGER NOT NULL REFERENCES production_sites(firm_id),
    tick INTEGER NOT NULL CHECK(tick>=0),
    quantity INTEGER NOT NULL CHECK(quantity>0),
    unit_price_cents INTEGER NOT NULL CHECK(unit_price_cents>0),
    supplier_account_id INTEGER NOT NULL REFERENCES accounts(id),
    transaction_id INTEGER NOT NULL UNIQUE REFERENCES transactions(id)
);
CREATE INDEX ix_construction_material_sales ON construction_material_deliveries(supplier_firm_id,tick);
CREATE TABLE housing_rent_days (
    id INTEGER PRIMARY KEY,
    tick INTEGER NOT NULL CHECK(tick>=0),
    project_id INTEGER NOT NULL REFERENCES construction_material_terms(project_id),
    household_id INTEGER NOT NULL REFERENCES households(id),
    payer_agent_id INTEGER NOT NULL REFERENCES agents(id),
    recipient_agent_id INTEGER NOT NULL REFERENCES agents(id),
    payer_account_id INTEGER NOT NULL REFERENCES accounts(id),
    recipient_account_id INTEGER NOT NULL REFERENCES accounts(id),
    amount_cents INTEGER NOT NULL CHECK(amount_cents>0),
    transaction_id INTEGER NOT NULL UNIQUE REFERENCES transactions(id),
    CHECK(payer_agent_id<>recipient_agent_id),
    UNIQUE(project_id,tick),
    UNIQUE(household_id,tick),
    UNIQUE(payer_agent_id,tick)
);
CREATE INDEX ix_housing_rent_days_tick ON housing_rent_days(tick,project_id);
CREATE TABLE housing_rent_settlements (
    rent_id INTEGER PRIMARY KEY REFERENCES housing_rent_days(id),
    tick INTEGER NOT NULL CHECK(tick>=0),
    members_json TEXT NOT NULL CHECK(json_valid(members_json) AND json_type(members_json)='array')
);
"""
for table in sorted(TABLES):
    SQL += f"""
CREATE TRIGGER {table}_immutable BEFORE UPDATE ON {table}
BEGIN SELECT RAISE(ABORT,'housing and construction journal is immutable'); END;
CREATE TRIGGER {table}_no_delete BEFORE DELETE ON {table}
BEGIN SELECT RAISE(ABORT,'housing and construction journal is permanent'); END;
"""


def verify(conn) -> None:
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    objects = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('trigger','index')")}
    if not TABLES <= tables or not ({"ix_construction_material_sales", "ix_housing_rent_days_tick"} | {
        f"{table}_{suffix}" for table in TABLES for suffix in ("immutable", "no_delete")
    }) <= objects:
        raise RuntimeError("housing construction schema lacks journals or constraints")
