"""Reconcile a committed W5 cohort boundary from an exported research bundle."""
from __future__ import annotations

from pathlib import Path

from .export_bundle import validate_bundle
from .export_storage import ExportBundleError, ExportLimits, ExportResources


def cohort_report(bundle: str | Path, tick: int, *, database=None,
                  limits: ExportLimits | None = None) -> dict:
    """Reconstruct living cohorts and custody without trusting stored totals.

    Supports the closed-world census of Semantics 15–20. Age bands describe
    eligibility, not school enrollment, retirement status or employment.
    Pass the original read-only database for exact source/Parquet validation;
    otherwise the result establishes archive consistency only.
    """
    if type(tick) is not int or tick < 0:
        raise ExportBundleError("cohort tick must be a nonnegative integer")
    path = Path(bundle).resolve()
    manifest = validate_bundle(path, database=database, limits=limits)
    tables = ("run_meta", "agents", "person_lifecycle", "parent_child_relations",
              "households", "household_memberships", "guardianships", "population_census")
    if not set(tables) <= set(manifest["tables"]):
        raise ExportBundleError("cohort report requires persistent household records")
    with ExportResources(path.parent, limits) as resources, resources.duckdb() as reader:
        for table in tables:
            reader.read_parquet(str(path / f"{table}.parquet"),
                                hive_partitioning=False).create_view(table)
        meta = reader.execute("SELECT tick, active_tick, CAST(json_extract(config_json, "
                              "'$.engine_semantics_version') AS INTEGER) FROM run_meta").fetchall()
        if (len(meta) != 1 or meta[0][2] not in range(15, 21)
                or meta[0][1] is not None or tick > meta[0][0]):
            raise ExportBundleError("cohort report requires a committed Semantics 15–20 boundary")

        # All persistent identities (including the deceased) retain their
        # original agent record and birth provenance through the export tip.
        invalid = reader.execute("""SELECT 1 FROM person_lifecycle p FULL JOIN agents a ON p.agent_id=a.id
            WHERE p.agent_id IS NULL OR a.id IS NULL OR p.origin_tick IS DISTINCT FROM a.arrived_tick
            OR p.death_tick IS DISTINCT FROM a.died_tick OR (p.death_tick IS NULL) IS DISTINCT FROM (a.alive=1)
            OR p.origin NOT IN ('genesis','birth','arrival','engine_created') OR p.origin IS NULL
            OR p.birth_tick>p.origin_tick OR p.origin_tick>? OR p.death_tick>?
            OR (p.origin='genesis' AND p.origin_tick<>0)
            OR (p.origin='birth' AND (p.birth_tick<>p.origin_tick OR p.birth_key IS NULL OR p.legacy_dependents<>0))
            OR (p.origin<>'birth' AND p.birth_key IS NOT NULL)
            OR (a.alive=1 AND a.age IS DISTINCT FROM ((? - p.birth_tick) // 365)) LIMIT 1""",
                                 [meta[0][0]]*3).fetchone()
        missing_parent = reader.execute("""SELECT 1 FROM person_lifecycle p WHERE p.origin='birth'
            AND NOT EXISTS (SELECT 1 FROM parent_child_relations r JOIN person_lifecycle a
            ON a.agent_id=r.parent_agent_id WHERE r.child_agent_id=p.agent_id
            AND r.formed_tick=p.birth_tick AND a.origin_tick<=r.formed_tick
            AND p.birth_key=concat('birth:', r.formed_tick, ':', r.parent_agent_id)
            AND (r.formed_tick-a.birth_tick)//365>=18
            AND (a.death_tick IS NULL OR a.death_tick>=r.formed_tick)) LIMIT 1""").fetchone()
        if invalid or missing_parent:
            raise ExportBundleError("cohort person identity does not reconcile")

        # At a committed day's end intervals are half-open, including births
        # that day and excluding deaths, ended custody and prior memberships.
        reader.execute("""CREATE TEMP TABLE people AS SELECT agent_id, origin,
            floor(birth_tick / 365)::BIGINT AS birth_year,
            (? - birth_tick) // 365 AS age, legacy_dependents
            FROM person_lifecycle WHERE origin_tick <= ? AND (death_tick IS NULL OR death_tick > ?)""",
                       [tick, tick, tick])
        for name, table, start, end in (
                ("homes", "households", "formed_tick", "dissolved_tick"),
                ("members", "household_memberships", "joined_tick", "left_tick"),
                ("custody", "guardianships", "started_tick", "ended_tick")):
            reader.execute(f"CREATE TEMP TABLE {name} AS SELECT * FROM {table} "
                           f"WHERE {start} <= ? AND ({end} IS NULL OR {end} > ?)", [tick, tick])

        invalid = reader.execute("""SELECT 1 FROM people p LEFT JOIN members m USING(agent_id)
            LEFT JOIN homes h ON h.id=m.household_id
            GROUP BY p.agent_id, p.age HAVING count(m.id)<>1 OR count(h.id)<>1
            OR count(*) FILTER (WHERE (p.age<18) IS DISTINCT FROM (m.role='dependent'))>0
            OR p.age<0 LIMIT 1""").fetchone()
        dangling = reader.execute("""SELECT 1 FROM members m LEFT JOIN people p USING(agent_id)
            WHERE p.agent_id IS NULL UNION ALL SELECT 1 FROM homes h LEFT JOIN members m
            ON h.id=m.household_id WHERE m.id IS NULL LIMIT 1""").fetchone()
        if invalid or dangling:
            raise ExportBundleError("cohort household membership does not reconcile")
        invalid = reader.execute("""SELECT 1 FROM custody g
            LEFT JOIN people c ON c.agent_id=g.child_agent_id
            LEFT JOIN people a ON a.agent_id=g.guardian_agent_id
            LEFT JOIN members cm ON cm.agent_id=c.agent_id
            LEFT JOIN members am ON am.agent_id=a.agent_id
            GROUP BY g.child_agent_id HAVING count(*)<>1 OR count(*) FILTER (
            WHERE c.agent_id IS NULL OR a.agent_id IS NULL OR c.age>=18 OR a.age<18
            OR cm.household_id IS DISTINCT FROM am.household_id)>0 LIMIT 1""").fetchone()
        if invalid:
            raise ExportBundleError("cohort guardianship does not reconcile")

        # Independent counts from the origin and interval journals, not from
        # population_census. Keep legacy dependent estimates separate.
        closing, legacy = reader.execute("SELECT count(*), coalesce(sum(legacy_dependents),0) FROM people").fetchone()
        births, arrivals, other, deaths = reader.execute("""SELECT
            count(*) FILTER (WHERE origin='birth' AND origin_tick=?),
            count(*) FILTER (WHERE origin='arrival' AND origin_tick=?),
            count(*) FILTER (WHERE origin='engine_created' AND origin_tick=?),
            count(*) FILTER (WHERE death_tick=?) FROM person_lifecycle""", [tick]*4).fetchone()
        opening = closing if tick == 0 else reader.execute("""SELECT count(*) FROM person_lifecycle
            WHERE origin_tick<? AND (death_tick IS NULL OR death_tick>=?)""", [tick, tick]).fetchone()[0]
        unassigned = reader.execute("""SELECT count(*) FROM people p LEFT JOIN custody g
            ON p.agent_id=g.child_agent_id WHERE p.age<18 AND g.id IS NULL""").fetchone()[0]
        households = reader.execute("SELECT count(*) FROM homes").fetchone()[0]
        counts = dict(opening_population=opening, births=births, arrivals=arrivals,
                      other_entries=other, deaths=deaths, closing_population=closing,
                      active_households=households, unassigned_minors=unassigned,
                      legacy_dependents=legacy)
        recorded = reader.execute("SELECT " + ",".join(counts) +
                                  " FROM population_census WHERE tick=?", [tick]).fetchall()
        previous = reader.execute("SELECT closing_population FROM population_census WHERE tick=?",
                                  [tick - 1]).fetchall()
        if (closing != opening + births + arrivals + other - deaths
                or recorded != [tuple(counts.values())] or (tick and previous != [(opening,)])):
            raise ExportBundleError("cohort census does not reconcile")

        rows = reader.execute("""SELECT origin, birth_year,
            CASE WHEN age<6 THEN 'under_6' WHEN age<18 THEN '6_to_17' ELSE '18_plus' END AS age_band,
            count(*) AS people_count, count(*) FILTER (WHERE age<18 AND g.id IS NULL) AS unassigned
            FROM people p LEFT JOIN custody g ON p.agent_id=g.child_agent_id
            GROUP BY 1,2,3 ORDER BY 1,2,3""")
        cohorts = []
        while (row := rows.fetchone()) is not None:
            resources.record_size(row)
            resources.check()
            cohorts.append(dict(zip(("origin", "birth_year", "age_band", "people", "unassigned_minors"), row)))
        return {"format": "w5-cohort-report-v1", "bundle_sha256": manifest["bundle_sha256"],
                "tick": tick, "source_validated": database is not None,
                "census": counts, "cohorts": cohorts}
