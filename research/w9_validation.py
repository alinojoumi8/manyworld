"""W9 planning and independent ACS reference data; not a simulation calibration input."""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import statistics
from typing import Iterable

from research.artifacts import publish_json

ACS_TABLE = "B23001"
ACS_GEOGRAPHY = "0100000US"
ACS_SOURCE_URL = ("https://www2.census.gov/programs-surveys/acs/summary_file/2022/"
                  "table-based-SF/data/1YRData/acsdt1y2022-b23001.dat")
ACS_METADATA_URL = "https://api.census.gov/data/2022/acs/acs1/groups/B23001.json"
ACS_SOURCE_SHA256 = "9884c6e33ee83615de07497dbe2810e4aa0485a482898c26ed33a7f0c128a30a"
ACS_METADATA_SHA256 = "ef92f695890ec776914d6933e6f5d67845f5bac7a6b1971211afe1a25ae79ccf"
# The groups cover contiguous ages, independently of the simulator's results.
AGE_BANDS = {
    "25_54": ("25 to 29", "30 to 34", "35 to 44", "45 to 54"),
    "55_64": ("55 to 59", "60 and 61", "62 to 64"),
}
MEASURE_SUFFIXES = {
    "population": "",
    "armed_forces": "!!In labor force:!!In Armed Forces",
    "civilian_employed": "!!In labor force:!!Civilian:!!Employed",
}


def extract_acs_employment(summary_lines: Iterable[str], metadata: dict) -> dict:
    """Select only the US national row and exact declared estimate/MOE cells."""
    labels: dict[str, list[str]] = {}
    for key, value in metadata["variables"].items():
        if key.startswith(ACS_TABLE + "_") and key.endswith("E"):
            labels.setdefault(value["label"], []).append(key)
    reader = csv.DictReader(summary_lines, delimiter="|")
    fields = reader.fieldnames or []
    if len(fields) != len(set(fields)) or "GEO_ID" not in fields:
        raise ValueError("ACS summary file needs unique fields and GEO_ID")
    rows = [row for row in reader if row["GEO_ID"] == ACS_GEOGRAPHY]
    if len(rows) != 1 or None in rows[0]:
        raise ValueError("expected exactly one complete US national row")
    national = rows[0]
    result = {}
    for cohort, ages in AGE_BANDS.items():
        cells = []
        totals = dict.fromkeys(MEASURE_SUFFIXES, 0)
        for sex in ("Male", "Female"):
            for age in ages:
                for measure, suffix in MEASURE_SUFFIXES.items():
                    label = f"Estimate!!Total:!!{sex}:!!{age} years:{suffix}"
                    matches = labels.get(label, [])
                    if len(matches) != 1:
                        raise ValueError(f"expected one ACS estimate for {label}")
                    estimate_variable = matches[0]
                    number = estimate_variable.split("_")[1][:-1]
                    moe_variable = estimate_variable[:-1] + "M"
                    expected_moe = label.replace("Estimate", "Margin of Error", 1)
                    if metadata["variables"].get(moe_variable, {}).get("label") != expected_moe:
                        raise ValueError(f"missing corresponding ACS MOE for {estimate_variable}")
                    try:
                        estimate = int(national[f"{ACS_TABLE}_E{number}"])
                        moe = int(national[f"{ACS_TABLE}_M{number}"])
                    except (KeyError, TypeError, ValueError) as exc:
                        raise ValueError(f"missing/noninteger ACS cell {estimate_variable}") from exc
                    if estimate < 0 or moe < 0:
                        raise ValueError(f"unavailable ACS cell {estimate_variable}")
                    totals[measure] += estimate
                    cells.append({"sex": sex, "age": age, "measure": measure,
                                  "estimate_variable": estimate_variable, "estimate": estimate,
                                  "moe_variable": moe_variable, "published_moe_90": moe})
        denominator = totals["population"] - totals["armed_forces"]
        numerator = totals["civilian_employed"]
        if not 0 <= numerator <= denominator or denominator <= 0:
            raise ValueError(f"invalid ACS employment denominator for {cohort}")
        result[cohort] = {"civilian_population": denominator, "civilian_employed": numerator,
                          "fraction": numerator / denominator, "source_cells": cells,
                          "combined_moe": None,
                          "combined_moe_limitation": "Published component MOEs retained; no combined ratio MOE asserted."}
    return result


def build_acs_holdout(summary_file: Path, metadata_file: Path) -> dict:
    """Reproduce the frozen reference from exact public input bytes."""
    summary_bytes = summary_file.read_bytes()
    metadata_bytes = metadata_file.read_bytes()
    if (hashlib.sha256(summary_bytes).hexdigest() != ACS_SOURCE_SHA256
            or hashlib.sha256(metadata_bytes).hexdigest() != ACS_METADATA_SHA256):
        raise ValueError("ACS holdout source checksum mismatch")
    moments = extract_acs_employment(io.StringIO(summary_bytes.decode("utf-8"), newline=""),
                                     json.loads(metadata_bytes))
    return {
        "contract": "w9-acs-employment-holdout-v1",
        "role": "holdout_reference_only",
        "source": {"agency": "U.S. Census Bureau", "survey": "2022 ACS 1-year estimates",
                   "table": ACS_TABLE, "geography": ACS_GEOGRAPHY, "source_url": ACS_SOURCE_URL,
                   "metadata_url": ACS_METADATA_URL, "source_sha256": ACS_SOURCE_SHA256,
                   "metadata_sha256": ACS_METADATA_SHA256},
        "definition": "Civilian employed / (all population - Armed Forces), all published sexes in age band",
        "limitations": [
            "Independent reference, not used for world initialization, behavior or calibration.",
            "ACS annual survey estimates differ from fictional daily worlds in population, time basis and institutions.",
            "No empirical fitness assertion until comparability, uncertainty, and experimental design are established.",
        ],
        "moments": moments,
    }


def pilot_sample_size(values: list[float | None], *, lower: float, upper: float,
                      half_width: float, detectable_difference: float | None = None,
                      minimum: int = 30) -> dict:
    """Transparent approximate sizing from independent eligible pilot units.

    Bounded-range sensitivity uses the maximal population variance; it is not
    a distribution-free CI or power guarantee. Zero pilot variance is not an
    estimate of zero required sample size.
    """
    if (not all(type(v) in (int, float) and math.isfinite(v) for v in (lower, upper, half_width))
            or not lower < upper or half_width <= 0):
        raise ValueError("invalid outcome bounds or precision")
    if detectable_difference is not None and (type(detectable_difference) not in (int, float)
            or not math.isfinite(detectable_difference) or detectable_difference <= 0):
        raise ValueError("detectable difference must be finite and positive")
    if type(minimum) is not int or minimum < 5:
        raise ValueError("minimum must be at least five independent units")
    eligible = []
    for v in values:
        if v is None:
            continue
        if type(v) not in (int, float) or not math.isfinite(v) or not lower <= v <= upper:
            raise ValueError("pilot value outside declared finite outcome bounds")
        eligible.append(v)
    z = statistics.NormalDist().inv_cdf(.975)
    z_power = statistics.NormalDist().inv_cdf(.8)
    def estimate(sd: float) -> int:
        precision = (z * sd / half_width) ** 2
        power = ((z + z_power) * sd / detectable_difference) ** 2 if detectable_difference else 0
        return max(minimum, math.ceil(max(precision, power)))
    sd = statistics.stdev(eligible) if len(eligible) >= 2 else None
    usable = len(eligible) >= 5 and sd is not None and sd > 0
    return {"status": "provisional_same_design_only" if usable else "insufficient_pilot_variation_or_coverage",
            "assigned_pilot_units": len(values), "eligible_pilot_units": len(eligible),
            "pilot_sd": sd, "alpha_two_sided": .05, "power": .8 if detectable_difference else None,
            "half_width": half_width, "detectable_difference": detectable_difference,
            "pilot_sd_inflation": 1.5, "minimum": minimum,
            "provisional_n": estimate(1.5 * sd) if usable and sd is not None else None,
            "bounded_variance_normal_sensitivity_n": estimate((upper - lower) / 2),
            "limitation": "Approximate planning only; independent units, matching design and fresh disjoint seeds required."}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary-file", type=Path, required=True)
    parser.add_argument("--metadata", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    publish_json(args.output, build_acs_holdout(args.summary_file, args.metadata))


if __name__ == "__main__":
    main()
