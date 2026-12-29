#!/usr/bin/env python3
"""incumbent_checks.py - checks on the same-age incumbent comparison.

Run after build_analysis.py (needs pipeline_output/fwd.duckdb and the September
employment files in fwd_cache/):
    python incumbent_checks.py

The comparison in verify_02.py uses the median grade of people employed in the
same department, occupational group and age band at the end of the same fiscal
year. Two features of that benchmark could matter:
  1  It includes people who entered during the year.
     Check: use the September file of the year before.
  2  A two-digit occupational group mixes jobs with different grade ranges.
     Check: use the four-digit occupational series instead.

Outputs (pipeline_output/): checks_incumbents.csv (by age band),
checks_incumbents_pooled.csv (ages 25 and over)
"""
from __future__ import annotations

import sys

import duckdb
import pandas as pd

from config import CACHE_DIR, DB_PATH, GRADES_0115, OUT_DIR

MIN_INCUMBENTS = 10
SPECS = {
    "original (same year, occupational group)": ("occupational_group_code", 0, ""),
    "same year, FY2016-FY2024 only": ("occupational_group_code", 0, "AND e.fy >= 2016"),
    "year before, occupational group": ("occupational_group_code", 1, "AND e.fy >= 2016"),
    "same year, occupational series": ("occupational_series_code", 0, ""),
    "year before, occupational series": ("occupational_series_code", 1, "AND e.fy >= 2016"),
}


def main() -> int:
    files = sorted(str(p) for p in CACHE_DIR.glob("employment_*09.parquet"))
    if not files:
        sys.exit("no September employment files in fwd_cache/")
    con = duckdb.connect()
    con.execute("SET memory_limit='5GB'")
    con.execute(f"ATTACH '{DB_PATH}' AS f (READ_ONLY)")
    grades = ",".join(f"'{g}'" for g in GRADES_0115)
    con.execute(f"""
CREATE TEMP TABLE stock AS
SELECT CAST(substr(snapshot_yyyymm, 1, 4) AS INT) AS fy, department_code,
       occupational_group_code, occupational_series_code, age_bracket,
       TRY_CAST(grade AS INT) AS g, count(*) AS n
FROM read_parquet({files}, union_by_name = true)
WHERE pay_plan_code = 'GS' AND grade IN ({grades})
  AND position_occupied LIKE '%COMPETITIVE%' AND work_schedule = 'FULL-TIME'
GROUP BY ALL""")
    total = con.execute("""SELECT count(*) FROM f.entry_records
WHERE in_main_sample AND stratum IN ('AA','AC') AND grade_num IS NOT NULL""").fetchone()[0]
    out, pooled = [], []
    for name, (occ, lag, where) in SPECS.items():
        # median() of a repeated value list equals the record-level median
        con.execute(f"""
CREATE OR REPLACE TEMP TABLE d AS
WITH bench AS (
  SELECT fy + {lag} AS fy, department_code, {occ} AS occ, age_bracket,
         median(g) AS inc, count(*) AS n_inc
  FROM (SELECT * FROM stock, unnest(range(n)))
  GROUP BY ALL HAVING count(*) >= {MIN_INCUMBENTS})
SELECT e.stratum, e.age_bracket, e.grade_num - b.inc AS diff
FROM f.entry_records e JOIN bench b
  ON e.fy = b.fy AND e.department_code = b.department_code
 AND e.{occ} = b.occ AND e.age_bracket = b.age_bracket
WHERE e.in_main_sample AND e.stratum IN ('AA','AC')
  AND e.grade_num IS NOT NULL {where}""")
        sql = """SELECT {keys} count(*) AS n, median(diff) AS median_diff,
  avg(diff) AS mean_diff, 100 * avg((diff < 0)::INT) AS below,
  100 * avg((diff = 0)::INT) AS equal, 100 * avg((diff > 0)::INT) AS above
FROM d {where} GROUP BY ALL ORDER BY ALL"""
        r = con.execute(sql.format(keys="stratum, age_bracket,", where="")).fetchdf()
        r.insert(0, "benchmark", name)
        out.append(r)
        p = con.execute(sql.format(
            keys="stratum,", where="WHERE TRY_CAST(regexp_extract(age_bracket, "
            "'(\\d+)', 1) AS INT) >= 25")).fetchdf()
        p.insert(0, "benchmark", name)
        pooled.append(p)
        print(f"\n== {name}: {len(r)} rows, {int(r.n.sum()):,} matched entrants "
              f"({r.n.sum() / total:.1%} of the estimation sample)")
        print(r.drop(columns="benchmark").to_string(
            index=False, float_format=lambda v: f"{v:.2f}"))
        print(p.drop(columns="benchmark").to_string(
            index=False, float_format=lambda v: f"{v:.2f}"), flush=True)
    pd.concat(out).to_csv(OUT_DIR / "checks_incumbents.csv", index=False)
    pd.concat(pooled).to_csv(OUT_DIR / "checks_incumbents_pooled.csv", index=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
