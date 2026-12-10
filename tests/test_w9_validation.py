"""W9 pilot sizing and frozen independent employment reference contracts."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from research.w9_validation import (
    ACS_GEOGRAPHY, AGE_BANDS, MEASURE_SUFFIXES,
    build_acs_holdout, extract_acs_employment, pilot_sample_size,
)


def _synthetic_source():
    variables, cells = {}, {"GEO_ID": ACS_GEOGRAPHY}
    i = 0
    for ages in AGE_BANDS.values():
        for sex in ("Male", "Female"):
            for age in ages:
                for measure, suffix in MEASURE_SUFFIXES.items():
                    i += 1
                    number = f"{i:03d}"
                    label = f"Estimate!!Total:!!{sex}:!!{age} years:{suffix}"
                    variables[f"B23001_{number}E"] = {"label": label}
                    variables[f"B23001_{number}M"] = {"label": label.replace("Estimate", "Margin of Error", 1)}
                    cells[f"B23001_E{number}"] = {"population": 100, "armed_forces": 10, "civilian_employed": 72}[measure]
                    cells[f"B23001_M{number}"] = 3
    def line(row):
        return "|".join(str(row[k]) for k in cells) + "\n"
    return ["|".join(cells) + "\n",
            line({**cells, "GEO_ID": "different"}), line(cells)], {"variables": variables}


def test_acs_reference_uses_only_national_cells_and_civilian_denominator():
    lines, metadata = _synthetic_source()
    moments = extract_acs_employment(lines, metadata)
    assert moments["25_54"]["civilian_population"] == 720
    assert moments["25_54"]["civilian_employed"] == 576
    assert moments["55_64"]["civilian_population"] == 540
    for moment in moments.values():
        assert moment["fraction"] == .8
        assert moment["combined_moe"] is None
        assert all(cell["published_moe_90"] == 3 for cell in moment["source_cells"])


def test_acs_missing_duplicate_and_unavailable_data_fail_closed():
    lines, metadata = _synthetic_source()
    with pytest.raises(ValueError, match="exactly one"):
        extract_acs_employment(lines[:2], metadata)
    with pytest.raises(ValueError, match="exactly one"):
        extract_acs_employment(lines + [lines[-1]], metadata)
    with pytest.raises(ValueError, match="corresponding ACS MOE"):
        extract_acs_employment(lines, {"variables": {k:v for k,v in metadata["variables"].items() if not k.endswith("M")}})
    damaged = lines[:-1] + [lines[-1].replace("|100|", "|-1|", 1)]
    with pytest.raises(ValueError, match="unavailable ACS cell"):
        extract_acs_employment(damaged, metadata)


def test_acs_pinned_snapshot_is_separate_from_fitting_inputs(tmp_path):
    root = Path(__file__).resolve().parents[1]
    snapshot = json.loads((root/"research/data/acs-employment-2022-w9-holdout.json").read_text())
    manifest = (root/"config/data-manifest.yaml").read_text()
    assert snapshot["role"] == "holdout_reference_only"
    assert "acs-employment-2022-w9-holdout" not in manifest
    assert snapshot["source"]["source_sha256"] not in manifest
    assert snapshot["moments"]["25_54"]["civilian_population"] == 128890596
    assert snapshot["moments"]["25_54"]["civilian_employed"] == 103424856
    assert snapshot["moments"]["55_64"]["civilian_population"] == 42118741
    assert snapshot["moments"]["55_64"]["civilian_employed"] == 27174816
    for moment in snapshot["moments"].values():
        assert moment["fraction"] == moment["civilian_employed"] / moment["civilian_population"]
        assert all(c["published_moe_90"] >= 0 for c in moment["source_cells"])
    fake = tmp_path/"not-pinned"; fake.write_text("not exact source")
    with pytest.raises(ValueError, match="checksum mismatch"):
        build_acs_holdout(fake, fake)


def test_sample_size_provisional_only_and_zero_variance_unresolved():
    mean = pilot_sample_size([.9, 1, .9, 1, 1], lower=0, upper=1, half_width=.05)
    assert mean["provisional_n"] == 30
    assert mean["bounded_variance_normal_sensitivity_n"] == 385
    paired = pilot_sample_size([0,0,0,0,0], lower=-1, upper=1,
                               half_width=.05, detectable_difference=.1)
    assert paired["provisional_n"] is None
    assert paired["bounded_variance_normal_sensitivity_n"] == 1537
    missing = pilot_sample_size([0,.1,.2,.3,None], lower=-1, upper=1, half_width=.05)
    assert missing["eligible_pilot_units"] == 4 and missing["provisional_n"] is None


@pytest.mark.parametrize("values", [[True, .1], [float("nan")], [1.1], [-.1]])
def test_sample_size_invalid_values_are_not_silently_dropped(values):
    with pytest.raises(ValueError, match="finite outcome bounds"):
        pilot_sample_size(values, lower=0, upper=1, half_width=.05)


def test_sample_size_accounts_for_precision_and_power():
    values = [-.8, -.5, 0, .5, .8]
    precision = pilot_sample_size(values, lower=-1, upper=1, half_width=.2)
    power = pilot_sample_size(values, lower=-1, upper=1, half_width=.2, detectable_difference=.05)
    assert power["provisional_n"] > precision["provisional_n"]


def test_pilot_summary_keeps_mismatched_seed_and_failed_assignment_visible():
    from research.w9_pilot import SEEDS, ARMS, DAYS, summarize
    rows = [
        {"seed": seed, "arm": arm, "execution_status": "completed", "tick": DAYS,
         "genesis_sha256": str(seed), "outcome": {"25_54": {"fraction": .9}, "55_64": {"fraction": 1.0}},
         "per_day_wall_seconds": [.1], "rss_per_day_bytes": [100], "source_bytes": 200,
         "provider_counts": {"scripted": 1}, "produced_units": 0, "cost_usd": 0,
         "database_integrity": True, "action_counts": {"do_nothing": 1 if arm == ARMS[0] else 2}}
        for seed in SEEDS for arm in ARMS
    ]
    rows[1]["genesis_sha256"] = "mismatch"
    rows[3]["execution_status"] = "failed"
    rows[4]["outcome"]["55_64"]["fraction"] = None
    result = summarize(rows)
    assert result["assigned_worlds"] == 10 and result["completed_worlds"] == 9
    assert result["excluded_primary_pairs"] == list(SEEDS[:2])
    assert result["paired_sizing"]["eligible_pilot_units"] == 3
    assert result["paired_sizing"]["provisional_n"] is None
    assert result["excluded_older_pairs"] == list(SEEDS[:3])
    assert result["pairs_with_different_action_counts"] == list(SEEDS[2:])
    rows[6]["cost_usd"] = .1
    assert summarize(rows)["excluded_primary_pairs"] == [*SEEDS[:2], SEEDS[3]]
    with pytest.raises(ValueError, match="every assigned world"):
        summarize(rows[:-1])


def test_pilot_fails_before_a_non_scripted_adapter_call():
    from research.w9_pilot import ScriptedOnly
    guard = ScriptedOnly()
    guard.validate_config({"llm": {"default_route": {"provider": "scripted"}, "routes": {}}})
    with pytest.raises(ValueError, match="only the scripted"):
        guard.validate_config({"llm": {"default_route": {"provider": "mock"}, "routes": {}}})
    with pytest.raises(ValueError, match="only the scripted"):
        guard.validate_config({"llm": {"default_route": {"provider": "scripted"}, "routes": {"decision": {"provider": "mock"}}}})
