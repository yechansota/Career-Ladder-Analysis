#!/usr/bin/env python3
"""estimate_checks.py - checks on the main threshold models in estimate.py.

Run after build_analysis.py (needs pipeline_output/fwd.duckdb):
    python estimate_checks.py

What it answers
  A  Can an independent solver reproduce estimate.py?
     Sparse IRLS instead of statsmodels; same model, same cluster-robust SE.
  B  Confidence intervals for the percentage-point gaps (delta method), and how
     much they widen when standard errors are clustered by department instead of
     department x occupational group. Because Defense holds 44% of transfers,
     a leave-one-department-out jackknife is reported as well.
  C  Does the sample rule for prior service matter? The main sample removes
     nonveteran new hires with recorded service but cannot do the same for
     veterans, whose recorded service may be military. Two symmetric versions:
     keep everybody, or remove every new hire with recorded service.
  D  Do finer job and employer controls matter? Four-digit occupational series
     and agency subelement replace the two-digit group and department.
  E  Overlap: compare transfers with new hires only inside identical cells.
  F  Age-grade slopes with Defense excluded, saved to a file, plus the same
     split for departments with at least 200 employees.
  G  Veteran difference on each entry path from one pooled model, so that the
     transfer path has a standard error of its own.

Outputs (pipeline_output/): checks_models.csv, checks_exact_cells.csv,
checks_removed_records.csv, checks_slopes.csv, checks_veterans.csv
"""
from __future__ import annotations

import sys

import duckdb
import numpy as np
import pandas as pd
from scipy import linalg, sparse, stats

from config import DB_PATH, OUT_DIR

OUTCOMES = {"s_ge9": "grade_num >= 9", "s_ge11": "grade_num >= 11",
            "s_ge13": "grade_num >= 13", "s_ge14": "grade_num >= 14",
            "s_sup": "supervisory_entry"}
MISSING = "__MISSING__"
BASE = ["veteran_indicator", "education_level_bracket", "age_bracket",
        "occupational_group_code", "department_code", "fy"]
OCC_YEAR = ("occupational_group_code", "fy")
CELL_CLUSTER = ["department_code", "occupational_group_code"]

MAIN = "stratum IN ('AA','AC')"
WITH_REMOVED = "stratum IN ('AA','AC','AC_REHIRE_SUSPECT')"
STRICT = "(stratum = 'AA' OR (stratum = 'AC' AND NOT coalesce(los > 0, FALSE)))"


def load_cells(con, where: str, extra: tuple = ()) -> pd.DataFrame:
    keys = BASE + [c for c in extra if c not in BASE]
    sums = ", ".join(f"sum(({v})::INT) AS {k}" for k, v in OUTCOMES.items())
    d = con.execute(f"""
SELECT (stratum = 'AA')::INT AS is_aa, {', '.join(keys)},
       count(*) AS trials, {sums}
FROM entry_records
WHERE in_main_sample AND grade_num IS NOT NULL AND {where}
GROUP BY ALL ORDER BY ALL""").fetchdf()
    for c in keys:
        d[c] = d[c].astype(object).where(d[c].notna(), MISSING).astype(str)
    return d


def _dummies(codes: np.ndarray, first: int) -> sparse.csr_matrix:
    """Dummy columns for integer codes, leaving out codes below `first`."""
    n = codes.max() + 1 if len(codes) else 0
    m = sparse.csr_matrix((np.ones(len(codes)), (np.arange(len(codes)), codes)),
                          shape=(len(codes), n))
    return m[:, first:]


def design(d: pd.DataFrame, factors: list, interact) -> sparse.csr_matrix:
    parts = [sparse.csr_matrix(d["is_aa"].to_numpy(float)[:, None]),
             sparse.csr_matrix(np.ones((len(d), 1)))]
    for f in factors:
        parts.append(_dummies(pd.factorize(d[f], sort=True)[0], 1))
    if interact:
        a, b = (pd.factorize(d[c], sort=True)[0] for c in interact)
        k = pd.factorize(a * (b.max() + 1) + b)[0]
        k = np.where((a == 0) | (b == 0), 0, k + 1)
        k = np.unique(k, return_inverse=True)[1]
        parts.append(_dummies(k, 1))
    return sparse.hstack(parts, format="csr")


def informative(d, outcome, factors, interact) -> np.ndarray:
    """Cells left after dropping factor levels with only successes or failures.

    Such levels are predicted perfectly (their coefficients diverge), so they
    carry no information on is_aa and their marginal effect is zero. They stay
    in the weights of the average marginal effect.
    """
    keep = np.ones(len(d), bool)
    keys = [d[f] for f in factors]
    if interact:
        keys.append(d[interact[0]] + "|" + d[interact[1]])
    s, n = d[outcome].to_numpy(float), d["trials"].to_numpy(float)
    codes = [pd.factorize(k)[0] for k in keys]
    while True:
        before = keep.sum()
        for c in codes:
            a = np.bincount(c[keep], s[keep], c.max() + 1)
            b = np.bincount(c[keep], n[keep], c.max() + 1)
            keep &= ((a > 0) & (a < b))[c]
        if keep.sum() == before:
            return keep


def independent(X) -> sparse.csr_matrix:
    """Drop empty and linearly dependent columns (pivoted Cholesky of X'X)."""
    g = (X.T @ X).toarray()
    scale = np.sqrt(np.where(np.diag(g) > 0, np.diag(g), 1))
    _, piv, rank, _ = linalg.lapack.dpstrf(g / np.outer(scale, scale), tol=1e-9)
    cols = np.sort(piv[:rank] - 1)
    if cols[0] != 0:
        raise ValueError("is_aa is collinear with the controls")
    return X[:, cols]


def fit(X, s, n, eta=None, max_iter=60, tol=1e-11):
    """Binomial logit by IRLS. Returns coefficients and fitted probabilities."""
    if eta is None:
        eta = np.log((s + .5) / (n - s + .5))
    old = np.inf
    for _ in range(max_iter):
        p = 1 / (1 + np.exp(-eta))
        w = n * p * (1 - p)
        XtW = X.multiply(w[:, None]).tocsr().T
        beta = linalg.solve((XtW @ X).toarray(), XtW @ eta + X.T @ (s - n * p),
                            assume_a="pos")
        eta = np.clip(X @ beta, -25, 25)
        p = 1 / (1 + np.exp(-eta))
        dev = -2 * float(np.sum(s * np.log(p) + (n - s) * np.log1p(-p)))
        if abs(old - dev) < tol * (abs(dev) + 1):
            return beta, p
        old = dev
    raise RuntimeError("IRLS did not converge")


def ame(X, beta, n, total):
    """Average marginal effect of is_aa and its gradient; weights sum to total."""
    base = np.clip(X @ beta - X[:, 0].toarray().ravel() * beta[0], -25, 25)
    p1, p0 = 1 / (1 + np.exp(-(base + beta[0]))), 1 / (1 + np.exp(-base))
    w = n / total
    g1, g0 = w * p1 * (1 - p1), w * p0 * (1 - p0)
    grad = X.T @ (g1 - g0)
    grad[0] = g1.sum()
    return float(w @ (p1 - p0)), grad


def cluster_cov(X, s, n, p, g, G, N):
    """Cluster-robust covariance; g holds integer cluster codes 0..G-1."""
    bread = linalg.inv((X.T @ X.multiply((n * p * (1 - p))[:, None])).toarray())
    A = sparse.csr_matrix((np.ones(len(g)), (g, np.arange(len(g)))),
                          shape=(G, len(g)))
    scores = (A @ X.multiply((s - n * p)[:, None])).toarray()
    corr = G / (G - 1) * (N - 1) / (N - X.shape[1])
    return corr * bread @ (scores.T @ scores) @ bread


def estimate(d, outcome, label, factors=None, interact=OCC_YEAR,
             cluster=None, jackknife=False) -> list:
    factors = factors or BASE
    total, N = float(d["trials"].sum()), len(d)
    codes = {k: pd.factorize(d[c].agg("|".join, axis=1))[0] for k, c in
             (cluster or {"department x occupation": CELL_CLUSTER}).items()}
    dep = d["department_code"].to_numpy()
    keep = informative(d, outcome, factors, interact)
    e = d[keep].reset_index(drop=True)
    X = independent(design(e, factors, interact))
    s, n = e[outcome].to_numpy(float), e["trials"].to_numpy(float)
    beta, p = fit(X, s, n)
    a, grad = ame(X, beta, n, total)
    n_all, n_t = int(total), int(d.loc[d.is_aa == 1, "trials"].sum())
    rows = []
    for name, g in codes.items():
        G = g.max() + 1
        V = cluster_cov(X, s, n, p, g[keep], G, N)
        # normal quantile for many clusters (as in estimate.py), t for few
        q = stats.norm.ppf(.975) if G > 200 else stats.t.ppf(.975, G - 1)
        se, se_a = np.sqrt(V[0, 0]), np.sqrt(grad @ V @ grad)
        rows.append(dict(spec=label, outcome=outcome, cluster=name, n_clusters=G,
                         logodds=beta[0], se=se, odds_ratio=np.exp(beta[0]),
                         or_lo=np.exp(beta[0] - q * se), or_hi=np.exp(beta[0] + q * se),
                         ape_pp=100 * a, ape_se=100 * se_a,
                         ape_lo=100 * (a - q * se_a), ape_hi=100 * (a + q * se_a),
                         n_entries=n_all, n_aa=n_t))
    if jackknife:
        reps = []
        eta = np.zeros(N)                       # starting values for the refits
        eta[keep] = np.clip(X @ beta, -10, 10)
        for g in np.unique(dep):
            k = dep != g
            sub = d[k].reset_index(drop=True)
            m = informative(sub, outcome, factors, interact)
            e = sub[m].reset_index(drop=True)
            Xg = independent(design(e, factors, interact))
            sg, ng = e[outcome].to_numpy(float), e["trials"].to_numpy(float)
            b, _ = fit(Xg, sg, ng, eta=eta[k][m])
            reps.append((g, b[0], ame(Xg, b, ng, float(sub["trials"].sum()))[0]))
        r = pd.DataFrame(reps, columns=["dep", "b", "a"])
        G = len(r)
        q = stats.t.ppf(.975, G - 1)
        se = np.sqrt((G - 1) / G * ((r.b - beta[0]) ** 2).sum())
        se_a = np.sqrt((G - 1) / G * ((r.a - a) ** 2).sum())
        rows.append(dict(spec=label, outcome=outcome,
                         cluster="department, leave-one-out jackknife", n_clusters=G,
                         logodds=beta[0], se=se, odds_ratio=np.exp(beta[0]),
                         or_lo=np.exp(beta[0] - q * se), or_hi=np.exp(beta[0] + q * se),
                         ape_pp=100 * a, ape_se=100 * se_a,
                         ape_lo=100 * (a - q * se_a), ape_hi=100 * (a + q * se_a),
                         n_entries=n_all, n_aa=n_t,
                         loo_min=100 * r.a.min(), loo_max=100 * r.a.max(),
                         loo_max_dropped=r.dep[r.a.idxmax()],
                         loo_min_dropped=r.dep[r.a.idxmin()]))
    for x in rows:
        print(f"  {label[:52]:<52} {outcome:<7} {x['cluster'][:24]:<24} "
              f"{x['ape_pp']:6.2f} [{x['ape_lo']:5.2f}, {x['ape_hi']:5.2f}]  "
              f"OR {x['odds_ratio']:.2f} [{x['or_lo']:.2f}, {x['or_hi']:.2f}]",
              flush=True)
    return rows


def exact_cells(d, keys, label) -> dict:
    """Weighted difference inside identical cells that hold both groups."""
    g = d.groupby(keys + ["is_aa"], as_index=False)[["trials", "s_ge13"]].sum()
    t = g[g.is_aa == 1].merge(g[g.is_aa == 0], on=keys, suffixes=("_t", "_c"),
                              how="left")
    m = t[t.trials_c.notna()]
    w = m.trials_t / m.trials_t.sum()
    return dict(cells=label, transfers=int(t.trials_t.sum()),
                matched_share=float(m.trials_t.sum() / t.trials_t.sum()),
                transfers_ge13=100 * float(w @ (m.s_ge13_t / m.trials_t)),
                new_hires_ge13=100 * float(w @ (m.s_ge13_c / m.trials_c)),
                gap_pp=100 * float(w @ (m.s_ge13_t / m.trials_t
                                        - m.s_ge13_c / m.trials_c)))


def veteran_paths(d) -> pd.DataFrame:
    """Veteran log-odds difference among new hires and among transfers."""
    out = []
    vet = d.veteran_indicator == "Y"
    for path, on in (("new hires", d.is_aa == 0), ("transfers", d.is_aa == 1)):
        x = d.copy()
        # first column: veteran on this path; the factor holds the other cells
        x["path"] = np.where(on, "this path", np.where(vet, "other, veteran", "other"))
        x["is_aa"] = (vet & on).astype(int)
        x["veteran_missing"] = (x.veteran_indicator == MISSING).astype(str)
        f = [c for c in BASE if c != "veteran_indicator"] + ["path", "veteran_missing"]
        f = [c for c in f if x[c].nunique() > 1]
        for o in ("s_ge11", "s_ge13", "s_sup"):
            e = estimate(x, o, f"veteran difference, {path}", factors=f,
                         interact=None)[0]
            z = e["logodds"] / e["se"]
            out.append(dict(path=path, outcome=o, logodds=e["logodds"], se=e["se"],
                            p=2 * stats.norm.sf(abs(z))))
    return pd.DataFrame(out)


def slopes() -> pd.DataFrame:
    f = OUT_DIR / "extensions" / "v2_slope_by_dept.csv"
    if not f.exists():
        print("  slopes skipped: run verify_02.py first")
        return pd.DataFrame()
    s = pd.read_csv(f)
    out = []
    for label, x in (("all departments", s),
                     ("excluding Defense", s[s.department_code != "DOD"]),
                     ("at least 200 employees", s[s.stock >= 200]),
                     ("at least 200 employees, excluding Defense",
                      s[(s.stock >= 200) & (s.department_code != "DOD")])):
        hi = x.log_size > x.log_size.median()
        t = stats.ttest_ind(x.slope[hi], x.slope[~hi], equal_var=False)
        out.append(dict(sample=label, n_departments=len(x),
                        larger=x.slope[hi].mean(), smaller=x.slope[~hi].mean(),
                        welch_t=t.statistic, welch_p=t.pvalue))
    return pd.DataFrame(out)


def main() -> int:
    con = duckdb.connect(str(DB_PATH), read_only=True)
    rows = []

    print("\n[A, B] main sample")
    d = load_cells(con, MAIN)
    both = {"department x occupation": CELL_CLUSTER, "department": ["department_code"]}
    for o in OUTCOMES:
        rows += estimate(d, o, "main model", cluster=both, jackknife=True)

    print("\n[C] prior-service rule")
    for label, w in (("removed records kept as new hires", WITH_REMOVED),
                     ("all new hires with recorded service removed", STRICT)):
        x = load_cells(con, w)
        for o in OUTCOMES:
            rows += estimate(x, o, label)
    no_vet = [f for f in BASE if f != "veteran_indicator"]
    for label, w in (("main", MAIN), ("removed records kept", WITH_REMOVED),
                     ("recorded service removed", STRICT)):
        x = load_cells(con, w)
        for v in sorted(x.veteran_indicator.unique()):
            sub = x[x.veteran_indicator == v].reset_index(drop=True)
            if sub.is_aa.nunique() < 2 or len(sub) < 1000:
                continue
            for o in ("s_ge13", "s_sup"):
                rows += estimate(sub, o, f"veteran={v}, {label}", factors=no_vet,
                                 interact=None)

    print("\n[D] finer job and employer controls")
    x = load_cells(con, MAIN, ("occupational_series_code", "agency_subelement_code"))
    fine = {"occupational series": ["occupational_series_code"],
            "agency subelement": ["agency_subelement_code"],
            "occupational series and agency subelement":
                ["occupational_series_code", "agency_subelement_code"]}
    for label, add in fine.items():
        f = [c for c in BASE if not (
            c == "occupational_group_code" and "occupational_series_code" in add)
            and not (c == "department_code" and "agency_subelement_code" in add)] + add
        x2 = x.groupby(["is_aa"] + sorted(set(f + BASE)), as_index=False)[
            ["trials"] + list(OUTCOMES)].sum()
        for o in ("s_ge13", "s_sup"):
            rows += estimate(x2, o, f"controls: {label}", factors=f)
    # does the Defense difference survive the finer job control?
    # (withheld departments dropped too, as in the estimate.py specification)
    x2 = x[~x.department_code.isin(["DOD", MISSING])].reset_index(drop=True)
    f = [c for c in BASE if c != "occupational_group_code"] + ["occupational_series_code"]
    for o in ("s_ge13", "s_sup"):
        rows += estimate(x2, o, "controls: series, Defense excluded", factors=f)
    pd.DataFrame(rows).to_csv(OUT_DIR / "checks_models.csv", index=False)

    print("\n[E] identical cells, GS-13 or above")
    e = pd.DataFrame([
        exact_cells(x, BASE, "department, occupational group, year, education, "
                             "age, veteran status"),
        exact_cells(x, BASE + ["occupational_series_code"],
                    "the same, plus occupational series"),
        exact_cells(x, BASE + ["occupational_series_code", "agency_subelement_code"],
                    "the same, plus occupational series and agency subelement")])
    print(e.to_string(index=False, float_format=lambda v: f"{v:.3f}"))
    e.to_csv(OUT_DIR / "checks_exact_cells.csv", index=False)

    print("\n[C] raw entry grades by group")
    r = con.execute("""
SELECT stratum, veteran_indicator, (los > 0) AS recorded_service, count(*) AS n,
       median(grade_num) AS median_grade,
       100 * avg((grade_num >= 13)::INT) AS ge13_pct,
       100 * avg(supervisory_entry::INT) AS supervisory_pct
FROM entry_records WHERE in_main_sample AND grade_num IS NOT NULL
GROUP BY ALL ORDER BY ALL""").fetchdf()
    print(r.to_string(index=False, float_format=lambda v: f"{v:.2f}"))
    r.to_csv(OUT_DIR / "checks_removed_records.csv", index=False)

    print("\n[G] veteran difference by entry path, one pooled model")
    v = veteran_paths(load_cells(con, MAIN))
    print(v.to_string(index=False, float_format=lambda t: f"{t:.4f}"))
    v.to_csv(OUT_DIR / "checks_veterans.csv", index=False)

    print("\n[F] age-grade slopes by department size")
    sl = slopes()
    if not sl.empty:
        print(sl.to_string(index=False, float_format=lambda v: f"{v:.4f}"))
        sl.to_csv(OUT_DIR / "checks_slopes.csv", index=False)
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
