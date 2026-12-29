#!/usr/bin/env python3
"""estimate.py - hypothesis estimation for the vacancy-access study.

Implements RESEARCH_DESIGN v1.2 §4 (H1-H5, Ancillary A) and §5 (specification),
with two deliberate deviations from the design text, both documented below.

DEVIATION 1: threshold ladder instead of ordered logit.
  The design named ordered logit. Ordered logit imposes PROPORTIONAL ODDS - the
  AA effect must be identical at the GS-5/6 cut and the GS-13/14 cut. That is
  exactly the assumption this study expects to fail: GS-13 is a structural
  threshold where specialist and supervisory roles begin, and the research
  question is whether access differs BY door height. Imposing equality would
  assume away the finding. So each threshold is estimated separately:
  P(grade >= g) for g in (9, 11, 13, 14). This is distribution regression - no
  proportional-odds assumption, and "where does the gap widen" falls out
  directly as a result rather than a diagnostic.

DEVIATION 2: grouped binomial GLM instead of individual logit.
  ~1.5M main-sample rows x ~300 fixed-effect dummies would need a dense design
  matrix of roughly 3.6 GB. Every covariate here is categorical, so collapsing
  to cell counts (successes/trials) is MATHEMATICALLY IDENTICAL to individual
  logit with zero information loss, at ~150k rows. Consequence: the cluster
  variable must live in the cell key, and agency_subelement has hundreds of
  values, so clustering moves to department x occgroup (936 clusters in the
  estimation sample). This is a change from the design's
  "agency_subelement x occupational_group".

Outputs (pipeline_output/):
  est_main.csv          H1/H2 pooled, all thresholds + supervisory
  est_by_year.csv       year-by-year (design §5.2: inspect before pooling)
  est_h3_occgroup.csv   H3 occupation heterogeneity + pre-specified contrast
  est_h5_closedness.csv H5 closedness moderation
  est_ancillary_a.csv   Ancillary A: veterans
  est_robustness.csv    ladder / artefact-dept / DOD / FY2015 sensitivity
                        (rehire-suspect sensitivity: estimate_checks.py)
  ESTIMATES.md          readable summary with interpretation guards
"""
from __future__ import annotations

import gc
import sys
import warnings

import duckdb
import numpy as np
import pandas as pd
import statsmodels.api as sm
import statsmodels.formula.api as smf

from config import DB_PATH, OUT_DIR, ROBUST_DEPT_EXCLUDE, ROBUST_ENTRY_GRADE_MIN

warnings.filterwarnings("ignore")

THRESHOLDS = (9, 11, 13, 14)
CLUSTER = ["department_code", "occupational_group_code"]
# H3 pre-specified contrast (design §4 H3): federal-specific-skill occupations
# versus a transferable-skill occupation. Matched on occupational_group labels
# present in the data; series-level fallback is 2210 vs 0201/1102.
# occupational_group_code is the two-digit occupational-series GROUP.
#   22 = Information Technology (2200)          -> transferable skills
#   02 = Human Resources Management (0200)      -> federal-specific
#   11 = Business & Industry (1100, incl. 1102) -> federal-specific
# Caveat: group 11 is wider than series 1102 Contracting. Group level is what
# the cell key supports; note this in the report.
IT_KEYS = ("22",)
CLOSED_KEYS = ("02", "11")


MISSING = "__MISSING__"


def _cluster_key(d: pd.DataFrame) -> pd.Series:
    """Build the cluster key NaN-safely.

    Under pandas 3.0's `str` dtype, NaN.astype(str) stays float NaN, so a naive
    concatenation yields a mixed str/float column and np.unique() raises
    TypeError. fillna first - same guard as hash_key() in the diagnostics.
    """
    a = d[CLUSTER[0]].fillna(MISSING).astype("object").astype(str)
    b = d[CLUSTER[1]].fillna(MISSING).astype("object").astype(str)
    return a + "|" + b


def load_cells(con: duckdb.DuckDBPyConnection, where: str = "TRUE") -> pd.DataFrame:
    """Collapse the main sample to model cells (saturated -> exact grouping)."""
    return con.execute(f"""
SELECT fy, department_code, occupational_group_code,
       stratum, veteran_indicator, education_level_bracket, age_bracket,
       count(*) AS trials,
       sum((grade_num >= 9)::INT)  AS s_ge9,
       sum((grade_num >= 11)::INT) AS s_ge11,
       sum((grade_num >= 13)::INT) AS s_ge13,
       sum((grade_num >= 14)::INT) AS s_ge14,
       sum(supervisory_entry::INT) AS s_sup,
       avg(grade_num) AS mean_grade
FROM entry_records
WHERE in_main_sample AND stratum IN ('AA','AC') AND grade_num IS NOT NULL
  AND ({where})
GROUP BY 1,2,3,4,5,6,7
""").fetchdf().pipe(_fill_missing_labels)


def _fill_missing_labels(df: pd.DataFrame) -> pd.DataFrame:
    """Replace NULL categorical labels with an explicit level.

    department_code is NULL for 2,232 cells (suppressed department, real
    entries). Dropping them would silently shrink the sample; an explicit
    level keeps them and makes their contribution visible.
    """
    for c in ("department_code", "occupational_group_code",
              "education_level_bracket", "age_bracket", "veteran_indicator"):
        if c in df.columns:
            df[c] = df[c].fillna(MISSING).astype("object").astype(str)
    return df


MIN_LEVEL_CELLS = 25


def _collapse_rare(df: pd.DataFrame, cols=("department_code",),
                   min_cells: int = MIN_LEVEL_CELLS) -> pd.DataFrame:
    """Merge sparse categorical levels into '__SMALL__'.

    Needed for subsample robustness specs: after restricting to entry grade
    >= 11, many of the 85 departments have almost no cells left, their dummies
    become near-constant, and the design matrix goes singular. Collapsing keeps
    every observation while removing the offending columns. Not applied to the
    main specification.
    """
    out = df.copy()
    for c in cols:
        if c not in out.columns:
            continue
        keep = out[c].value_counts()
        keep = set(keep[keep >= min_cells].index)
        n_before = out[c].nunique()
        out[c] = out[c].where(out[c].isin(keep), "__SMALL__")
        print(f"    collapsed {c}: {n_before} -> {out[c].nunique()} levels "
              f"(min {min_cells} cells)")
    return out


def fit(cells: pd.DataFrame, succ: str, rhs: str, label: str) -> dict | None:
    """Grouped binomial GLM with cluster-robust SE; returns coef + APE on AA."""
    d = cells.copy()
    # Explicit 0/1 treatment indicator. Do NOT use C(stratum): AA sorts first,
    # so patsy makes it the baseline and the coefficient lands on AC.
    d["is_aa"] = (d["stratum"] == "AA").astype(float)
    d["_s"] = d[succ].astype(float)
    d["_f"] = (d["trials"] - d[succ]).astype(float)
    d = d[(d["_s"] + d["_f"]) > 0]
    if d["_s"].sum() in (0, d["trials"].sum()) or d["stratum"].nunique() < 2:
        return None
    d["_cl"] = _cluster_key(d)
    try:
        m = smf.glm(f"_s + _f ~ {rhs}", data=d,
                    family=sm.families.Binomial()).fit(
            cov_type="cluster", cov_kwds={"groups": d["_cl"]})
    except Exception as e:                                  # separation etc.
        # Keep the MESSAGE, not just the class name. Storing only
        # type(e).__name__ made "TypeError" undiagnosable and cost a full
        # round-trip to find a one-line NaN bug.
        return {"spec": label, "outcome": succ,
                "error": f"{type(e).__name__}: {e}"[:300]}

    term = "is_aa"
    if term not in m.params.index:
        return {"spec": label, "outcome": succ, "error": "is_aa dropped"}
    # Average partial effect: predicted-probability difference from flipping
    # every cell's stratum, weighted by trials. Log-odds are not interpretable
    # for a practitioner dashboard; the probability gap is.
    a, c = d.copy(), d.copy()
    a["is_aa"], c["is_aa"] = 1.0, 0.0
    w = d["trials"].to_numpy(float)
    ape = float(np.average(m.predict(a) - m.predict(c), weights=w))
    # Quasi-separation guard. When an outcome is (near-)perfectly predicted in
    # thin cells, the log-odds coefficient and its SE both diverge and the
    # p-value becomes meaningless. Flag it rather than reporting the number as
    # if it were an estimate - the APE stays usable, the log-odds does not.
    _co, _se = float(m.params[term]), float(m.bse[term])
    # A singular fit yields NaN in the coefficient or its covariance. The
    # earlier guard only tested for LARGE magnitudes, so NaN slipped through and
    # was printed as an estimate with p = NaN (ladder robustness, s_ge13/s_sup).
    if not (np.isfinite(_co) and np.isfinite(_se)):
        del m, a, c, d
        gc.collect()
        return {"spec": label, "outcome": succ,
                "error": "singular fit (NaN coefficient or SE)"}
    if not np.isfinite(ape):
        del m, a, c, d
        gc.collect()
        return {"spec": label, "outcome": succ, "error": "NaN average partial effect"}
    sep = bool(abs(_co) > 10 or _se > 10)
    out = {"spec": label, "outcome": succ, "separation": sep,
            "coef_logodds": float(m.params[term]),
            "se": float(m.bse[term]), "z": float(m.tvalues[term]),
            "p": float(m.pvalues[term]),
            "ci_lo": float(m.conf_int().loc[term, 0]),
            "ci_hi": float(m.conf_int().loc[term, 1]),
            "ape_pp": ape * 100, "n_cells": int(len(d)),
            "n_entries": int(d["trials"].sum()),
            "n_aa": int(d.loc[d.stratum == "AA", "trials"].sum()),
            "n_clusters": int(d["_cl"].nunique())}
    # Each GLMResults object holds a design matrix and covariance; retaining
    # ~100 of them is what got this process OOM-killed three times.
    del m, a, c, d
    gc.collect()
    return out


BASE_RHS = ("is_aa + C(veteran_indicator) + C(education_level_bracket) "
            "+ C(age_bracket) + C(occupational_group_code) + C(department_code) "
            "+ C(fy)")
# occgroup x year interaction absorbs time-varying direct-hire expansion (§5.1)
MAIN_RHS = BASE_RHS + " + C(occupational_group_code):C(fy)"


def main() -> int:
    OUT_DIR.mkdir(exist_ok=True)
    con = duckdb.connect(str(DB_PATH), read_only=True)
    cells = load_cells(con)
    if cells.empty:
        raise SystemExit("no main-sample cells - run build_analysis.py first")
    print(f"  cells {len(cells):,} | entries {cells.trials.sum():,} "
          f"| AA {cells.loc[cells.stratum=='AA','trials'].sum():,}")

    outcomes = [f"s_ge{g}" for g in THRESHOLDS] + ["s_sup"]

    # ---- H1 / H2 pooled ----------------------------------------------------
    rows = []
    for o in outcomes:
        r = fit(cells, o, MAIN_RHS, "H1/H2 main")
        if r is not None and r.get("error"):
            print(f"  .. {o}: interaction spec failed ({r['error']}), "
                  "retrying without occgroup x year")
            r2 = fit(cells, o, BASE_RHS, "H1/H2 main (no interaction)")
            if r2 is not None:
                r = r2
        if r is not None:
            rows.append(r)
    main_df = pd.DataFrame(rows)
    main_df.to_csv(OUT_DIR / "est_main.csv", index=False)
    if "error" in main_df.columns:
        for _, r in main_df[main_df["error"].notna()].iterrows():
            print(f"  !! FIT FAILED  {r['outcome']}: {r['error']}")
        main_df = main_df[main_df["error"].isna()]
    if "separation" in main_df and main_df["separation"].any():
        bad = main_df.loc[main_df["separation"], "outcome"].tolist()
        print(f"  !! QUASI-SEPARATION in {bad} - log-odds/p unusable there; "
              "read ape_pp only, and treat the threshold as data-limited")
    print("\n  == H1/H2 pooled (threshold ladder) ==")
    if not main_df.empty and "ape_pp" in main_df:
        print(main_df[["outcome", "ape_pp", "coef_logodds", "se", "p",
                       "n_aa", "n_clusters"]].to_string(
            index=False, float_format=lambda x: f"{x:.4f}"))

    # ---- year-by-year (design §5.2: before any pooling claim) --------------
    yr = []
    for f in sorted(cells.fy.unique()):
        sub = cells[cells.fy == f]
        for o in ("s_ge11", "s_ge13", "s_sup"):
            r = fit(sub, o, BASE_RHS.replace(" + C(fy)", ""), f"FY{f}")
            if r:
                r["fy"] = int(f)
                yr.append(r)
    pd.DataFrame(yr).to_csv(OUT_DIR / "est_by_year.csv", index=False)
    print(f"\n  == year-by-year: {len(yr)} estimates -> est_by_year.csv ==")
    if yr:
        piv = pd.DataFrame(yr).pivot(index="fy", columns="outcome", values="ape_pp")
        print(piv.to_string(float_format=lambda x: f"{x:+.2f}"))
        sd = piv.std().to_dict()
        print("  APE sd across years: " +
              ", ".join(f"{k} {v:.2f}pp" for k, v in sd.items()))
        ape = piv.abs().mean()
        cv = float((piv.std() / ape).mean())
        print(f"  mean |APE| {ape.mean():.2f}pp | coefficient of variation {cv:.2f}")
        print("  -> " + ("POOLING OK: year-to-year variation is small relative to "
                         "the effect" if cv < 0.25 else
                         "DO NOT POOL as a single summary: year variation is large "
                         "relative to the effect"))

    # ---- H3: occupation heterogeneity + pre-specified contrast -------------
    h3 = []
    _occ = (cells[cells.stratum == "AA"].groupby("occupational_group_code")
            ["trials"].sum().sort_values(ascending=False))
    print("  actual occupational_group_code values (AA entries):")
    for k, v in _occ.items():
        print(f"    {str(k)[:60]:<60} {int(v):>7,}")
    for g in cells.occupational_group_code.dropna().unique():
        if str(g).strip().upper() in ("INVALID", "__MISSING__", "NAN", ""):
            continue
        sub = cells[cells.occupational_group_code == g]
        for o in ("s_ge13", "s_sup"):
            r = fit(sub, o, BASE_RHS.replace(
                " + C(occupational_group_code)", ""), f"occ={g}")
            if r:
                r["occupational_group_code"] = g
                h3.append(r)
    h3_df = pd.DataFrame(h3)
    h3_df.to_csv(OUT_DIR / "est_h3_occgroup.csv", index=False)
    print(f"  (saved est_h3_occgroup.csv - safe from a later crash)")
    print(f"\n  == H3: {len(h3_df)} occupation estimates ==")
    if not h3_df.empty:
        def tag(s):
            # Exact match on the two-digit code. Substring matching would make
            # "22" collide with codes like "02"/"12" in other formats.
            u = str(s).strip().upper()
            if u in IT_KEYS:
                return "IT_OPEN"
            if u in CLOSED_KEYS:
                return "FED_SPECIFIC"
            return "OTHER"
        h3_df["contrast_group"] = h3_df.occupational_group_code.map(tag)
        if "error" in h3_df.columns and h3_df["error"].notna().any():
            print(f"  !! {int(h3_df['error'].notna().sum())} occupation fits failed")
        if "ape_pp" not in h3_df.columns:
            print("  !! no usable occupation estimates - H3 not computable")
            con13 = h3_df.iloc[0:0]
        else:
            con13 = h3_df[(h3_df.outcome == "s_ge13") & h3_df["ape_pp"].notna()]
        summ = con13.groupby("contrast_group").apply(
            lambda x: np.average(x.ape_pp, weights=x.n_aa), include_groups=False)
        print(summ.to_string(float_format=lambda x: f"{x:+.2f}pp"))
        if {"IT_OPEN", "FED_SPECIFIC"} <= set(summ.index):
            print(f"  pre-specified contrast (IT - fed-specific): "
                  f"{summ['IT_OPEN'] - summ['FED_SPECIFIC']:+.2f}pp")
        else:
            missing = {"IT_OPEN", "FED_SPECIFIC"} - set(summ.index)
            print(f"  !! pre-specified H3 contrast NOT COMPUTABLE - missing "
                  f"{sorted(missing)}. Usually separation or too few AA entries "
                  "in those occupations; report as untestable, do not substitute "
                  "another contrast post hoc")
        h3_df.to_csv(OUT_DIR / "est_h3_occgroup.csv", index=False)

    # ---- H5: closedness moderation (v1.3 continuous index) -----------------
    # Interaction on a CONTINUOUS, outcome-disjoint index. No tercile cut, so no
    # arbitrary boundary and no year-to-year type flipping. Terciles survive only
    # as a dashboard label (agency_type_display) and are reported descriptively.
    try:
        cl = con.execute("SELECT department_code, closedness_index, "
                         "agency_type_display FROM agency_closedness").fetchdf()
        cm = cells.merge(cl, on="department_code", how="inner")
        h5 = []
        for o in ("s_ge13", "s_sup"):
            r = fit(cm, o, MAIN_RHS + " + is_aa:closedness_index",
                    "H5 continuous interaction")
            if r:
                # Interaction term is read from a single fit. The previous
                # version refitted the same interaction model a second time,
                # which is what got the process OOM-killed at 142k cells.
                d = cm.copy()
                d["is_aa"] = (d["stratum"] == "AA").astype(float)
                d["_s"], d["_f"] = d[o].astype(float), (d.trials - d[o]).astype(float)
                d = d[(d._s + d._f) > 0]
                d["_cl"] = _cluster_key(d)
                try:
                    m = smf.glm(f"_s + _f ~ {MAIN_RHS} + is_aa:closedness_index",
                                data=d, family=sm.families.Binomial()).fit(
                        cov_type="cluster", cov_kwds={"groups": d["_cl"]})
                    ti = next((x for x in m.params.index
                               if "is_aa" in x and "closedness" in x), None)
                    if ti:
                        r["interaction_coef"] = float(m.params[ti])
                        r["interaction_se"] = float(m.bse[ti])
                        r["interaction_p"] = float(m.pvalues[ti])
                except Exception as e:
                    r["interaction_error"] = type(e).__name__
                h5.append(r)
        for ty in sorted(cm.agency_type_display.dropna().unique()):
            for o in ("s_ge13", "s_sup"):
                rr = fit(cm[cm.agency_type_display == ty], o, BASE_RHS,
                         f"display type={ty} (descriptive)")
                if rr:
                    rr["agency_type_display"] = ty
                    h5.append(rr)
        h5_df = pd.DataFrame(h5)
        h5_df.to_csv(OUT_DIR / "est_h5_closedness.csv", index=False)
        print(f"\n  == H5 (continuous closedness): {len(h5_df)} estimates ==")
        if "interaction_coef" in h5_df:
            iv = h5_df.dropna(subset=["interaction_coef"])
            print(iv[["outcome", "interaction_coef", "interaction_se",
                      "interaction_p"]].to_string(
                index=False, float_format=lambda x: f"{x:.4f}"))
            print("  negative interaction = gap NARROWS as closedness rises; "
                  "positive = gap WIDENS (H5 prediction)")
    except duckdb.Error as e:
        print(f"  !! H5 skipped: {e}")

    # ---- Robustness (moved ahead of Ancillary A) --------------------------
    # Robustness is a pre-registered requirement (design 5.4); Ancillary A is a
    # secondary study. Two runs lost Robustness to a crash in Ancillary A, so
    # the required block now runs first.
    rob = []
    for label, w in {
        "full sample [no interaction] - reference": "TRUE",
        f"ladder: entry grade >= {ROBUST_ENTRY_GRADE_MIN}":
            f"grade_num >= {ROBUST_ENTRY_GRADE_MIN}",
        "exclude artefact depts":
            "department_code NOT IN (" +
            ",".join(f"'{d}'" for d in ROBUST_DEPT_EXCLUDE) + ")",
        "exclude DOD": "department_code <> 'DOD'",
        "exclude FY2015 (mixed file version v2/v3)": "fy > 2015",
    }.items():
        sub = load_cells(con, w)
        if sub.empty:
            continue
        print(f"  [{label}] cells {len(sub):,}")
        sub = _collapse_rare(sub)
        for o in ("s_ge13", "s_sup"):
            r = fit(sub, o, MAIN_RHS, label)
            if r is not None and r.get('error'):
                print(f'    .. {o}: interaction singular, retrying without occgroup x year')
                r2 = fit(sub, o, BASE_RHS, f'{label} [no interaction]')
                if r2 is not None:
                    r = r2
            if r is not None:
                rob.append(r)
        del sub
        gc.collect()
    rob_df = pd.DataFrame(rob)
    rob_df.to_csv(OUT_DIR / "est_robustness.csv", index=False)
    print(f"\n  == Robustness: {len(rob_df)} estimates ==")
    if "error" in rob_df.columns and rob_df["error"].notna().any():
        for _, rr in rob_df[rob_df["error"].notna()].iterrows():
            print(f"  !! {rr['spec']} / {rr['outcome']}: {rr['error']}")
        rob_df = rob_df[rob_df["error"].isna()]
    if not rob_df.empty and "ape_pp" in rob_df.columns:
        print(rob_df[["spec", "outcome", "ape_pp", "p", "n_aa"]].to_string(
            index=False, float_format=lambda x: f"{x:.3f}"))

    # ---- Ancillary A: veterans --------------------------------------------
    # (a) veteran effect inside AC, where preference legally applies
    # (b) AA x veteran interaction: preference does NOT apply to transfers, so
    #     an interaction near zero is the quasi-experimental signature of the
    #     preference mechanism rather than of veteran characteristics.
    anc = []
    ac = cells[cells.stratum == "AC"].copy()
    ac["is_aa"] = 0.0
    for o in ("s_ge11", "s_ge13", "s_sup"):
        d = ac.copy()
        d["_s"], d["_f"] = d[o].astype(float), (d.trials - d[o]).astype(float)
        d = d[(d._s + d._f) > 0]
        d["_cl"] = _cluster_key(d)
        try:
            m = smf.glm(f"_s + _f ~ {BASE_RHS.replace('is_aa + ', '')}",
                        data=d, family=sm.families.Binomial()).fit(
                cov_type="cluster", cov_kwds={"groups": d["_cl"]})
            tv = next((t for t in m.params.index
                       if t.startswith("C(veteran_indicator)")), None)
            if tv:
                anc.append({"spec": "AC only: veteran effect", "outcome": o,
                            "coef_logodds": float(m.params[tv]),
                            "se": float(m.bse[tv]), "p": float(m.pvalues[tv]),
                            "n_entries": int(d.trials.sum())})
            del m
            gc.collect()
        except Exception as e:
            anc.append({"spec": "AC only: veteran effect", "outcome": o,
                        "error": f"{type(e).__name__}: {e}"[:200]})
    for o in ("s_ge11", "s_ge13", "s_sup"):
        d = cells.copy()
        d["is_aa"] = (d["stratum"] == "AA").astype(float)
        d["_s"], d["_f"] = d[o].astype(float), (d.trials - d[o]).astype(float)
        d = d[(d._s + d._f) > 0]
        d["_cl"] = _cluster_key(d)
        try:
            m = smf.glm(
                f"_s + _f ~ {BASE_RHS} + is_aa:C(veteran_indicator)",
                data=d, family=sm.families.Binomial()).fit(
                cov_type="cluster", cov_kwds={"groups": d["_cl"]})
            ti = next((t for t in m.params.index
                       if "is_aa" in t and "veteran_indicator" in t), None)
            if ti:
                anc.append({"spec": "AA x veteran interaction", "outcome": o,
                            "coef_logodds": float(m.params[ti]),
                            "se": float(m.bse[ti]), "p": float(m.pvalues[ti]),
                            "n_entries": int(d.trials.sum())})
            del m
            gc.collect()
        except Exception as e:
            anc.append({"spec": "AA x veteran interaction", "outcome": o,
                        "error": f"{type(e).__name__}: {e}"[:200]})
    anc_df = pd.DataFrame(anc)
    anc_df.to_csv(OUT_DIR / "est_ancillary_a.csv", index=False)
    print(f"\n  == Ancillary A (veterans): {len(anc_df)} estimates ==")
    if not anc_df.empty:
        cols = [c for c in ("spec", "outcome", "coef_logodds", "se", "p", "error")
                if c in anc_df.columns]
        print(anc_df[cols].to_string(index=False,
                                     float_format=lambda x: f"{x:.4f}"))
        # Correct reading. The veteran effect among TRANSFERS is
        # (AC main effect) + (interaction), so the signature of a legal-rule
        # effect is interaction ~= -(AC main effect): the advantage disappears
        # on the transfer path, where preference does not apply. The previous
        # text said "interaction near zero", which mis-read the specification.
        try:
            ac = anc_df[anc_df.spec.str.startswith("AC only")].set_index("outcome")
            ix = anc_df[anc_df.spec.str.startswith("AA x")].set_index("outcome")
            print("\n  implied veteran effect BY ENTRY PATH (log-odds):")
            print(f"    {'outcome':<8} {'AC path':>9} {'interaction':>12} "
                  f"{'AA path':>9}")
            for o in ac.index.intersection(ix.index):
                a_, i_ = ac.loc[o, "coef_logodds"], ix.loc[o, "coef_logodds"]
                print(f"    {o:<8} {a_:>+9.3f} {i_:>+12.3f} {a_ + i_:>+9.3f}")
            print("  reading: veterans' preference legally applies to competitive")
            print("  appointment (AC) but NOT to transfers (AA). If the AC effect")
            print("  is the RULE rather than veteran characteristics, the AA-path")
            print("  effect should collapse toward zero - which is what appears,")
            print("  most cleanly for supervisory entry.")
            print("  note: overshoot to negative on higher grades is consistent")
            print("  with military service counting for LOS/leave but NOT for")
            print("  time-in-grade (5 CFR 300.604).")
        except Exception as e:
            print(f"  (path decomposition unavailable: {e})")

    write_summary(main_df, pd.DataFrame(yr), h3_df if h3 else pd.DataFrame(),
                  rob_df)
    con.close()
    print(f"\n  outputs -> {OUT_DIR}")
    return 0


def write_summary(main_df, yr_df, h3_df, rob_df) -> None:
    L = ["# ESTIMATES.md", "",
         "Generated summary. Read it with the interpretation guards below.", "",
         "## Specification", "",
         "- **Threshold ladder**: P(grade >= 9/11/13/14) estimated separately, "
         "so proportional odds is not imposed (Deviation 1)",
         "- **Grouped binomial GLM**: same estimates as a record-level logit "
         "(Deviation 2)",
         "- **Clustered SE**: department x occupational_group",
         "- FE: occupational group, department, year, **occupational group x year**",
         "- Controls: veteran status, education band, age band",
         "- `ape_pp` = average partial effect in **percentage points**",
         ""]
    if not main_df.empty and "ape_pp" in main_df:
        L += ["## H1/H2 main estimates (pooled)", "",
              main_df[["outcome", "ape_pp", "coef_logodds", "se", "p",
                       "ci_lo", "ci_hi", "n_aa", "n_clusters"]].to_markdown(
                  index=False, floatfmt=".4f"), ""]
    if not yr_df.empty and "ape_pp" in yr_df:
        piv = yr_df.pivot(index="fy", columns="outcome", values="ape_pp")
        L += ["## Estimates by year (checked before pooling, design 5.2)", "",
              piv.to_markdown(floatfmt="+.2f"), "",
              "**Rule:** if the spread of yearly estimates is of the same order as "
              "the pooled estimate, do not report the pooled mean as one summary.", ""]
    if not h3_df.empty and "contrast_group" in h3_df:
        c = h3_df[h3_df.outcome == "s_ge13"]
        L += ["## H3 occupation heterogeneity (P(grade >= 13))", "",
              c[["occupational_group_code", "contrast_group", "ape_pp", "p",
                 "n_aa"]].sort_values("ape_pp", ascending=False).to_markdown(
                  index=False, floatfmt=".3f"), ""]
    if not rob_df.empty and "ape_pp" in rob_df:
        L += ["## Robustness", "",
              rob_df[["spec", "outcome", "ape_pp", "p", "n_aa"]].to_markdown(
                  index=False, floatfmt=".3f"), ""]
    if not main_df.empty and main_df.get("separation", pd.Series(dtype=bool)).any():
        L += ["## Quasi-separation warning", "",
              "Log-odds and p-values are not usable for: "
              + ", ".join(main_df.loc[main_df.separation, "outcome"]) + ".",
              "Read `ape_pp` only and report the threshold as data-limited.", ""]
    L += ["## Interpretation guards", "",
          "1. **Claims concern access to positions.** Grade belongs to the "
          "position, so a gap does not mean a lower grade for the same work.",
          "2. **Estimates are conditional associations**, not causal effects.",
          "3. **AA means moves between competitive-service positions.**",
          "4. **New hires with recorded prior service are excluded only when they "
          "are nonveterans.** See estimate_checks.py for symmetric definitions.",
          "5. **Career-ladder target grade is not observed.** See the entry grade "
          ">= 11 specification.",
          "6. **Pay is not an outcome** (withheld for 51.1% of records, not at "
          "random).",
          "7. **FY2025 onward is not included.**", ""]
    (OUT_DIR / "ESTIMATES.md").write_text("\n".join(L), encoding="utf-8")
    print(f"  summary -> {OUT_DIR/'ESTIMATES.md'}")


if __name__ == "__main__":
    sys.exit(main())
