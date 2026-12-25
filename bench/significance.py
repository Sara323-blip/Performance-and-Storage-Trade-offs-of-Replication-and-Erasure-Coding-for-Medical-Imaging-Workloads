"""Significance tests and effect sizes of the main campaign, on one value per repetition.

  python -m bench.significance results/<run_id>

Each erasure-coded configuration is compared with replication: Welch t-test (unequal variances), Holm's
correction over the comparisons of one measure, Hedges' g, 95% confidence interval of the difference, and an
exact permutation test as a check. The erasure-coded configurations are also compared with each other
(Welch one-way ANOVA, then all pairs with Holm). A positive difference means the second one is slower.

Needs scipy, only on the computer that analyses the results. Writes into results/<run_id>/summaries/:
  significance.csv   every comparison
  table_sig.tex      the rows of the paper's significance table (read-only, mixed read, mixed write)
"""
import itertools
import math
import os
import statistics as st
import sys

from .aggregate import one_rep, read_rows
from .common import load_settings, summarize, write_csv

BASE = "repl-3"
MEASURES = ["read_mean", "read_p95", "read_cold_mean", "mixed_read_mean", "mixed_write_mean"]
TABLE_MEASURES = ["read_mean", "mixed_read_mean", "mixed_write_mean"]


def rep_values(rep_dir):
    m = one_rep(rep_dir)
    cold = os.path.join(rep_dir, "read_cold.csv")
    if os.path.exists(cold):
        m["read_cold_mean"] = summarize([float(r["ms"]) for r in read_rows(cold) if r["ok"] == "True"])["mean"]
    return m


def load(run_dir):
    """{config: [values of rep 1, values of rep 2, ...]}; kept failed or interrupted attempts are ignored."""
    e1 = os.path.join(run_dir, "e1")
    root = e1 if os.path.isdir(e1) else run_dir
    data = {}
    for cfg in load_settings()["configs"]:
        cdir = os.path.join(root, cfg)
        if not os.path.isdir(cdir):
            continue
        reps = [rep_values(os.path.join(cdir, r)) for r in sorted(os.listdir(cdir))
                if r.startswith("rep") and r[3:].isdigit() and os.path.exists(os.path.join(cdir, r, "mixed.csv"))]
        if reps:
            data[cfg] = reps
    return data


def holm(ps):
    order = sorted(range(len(ps)), key=lambda i: ps[i])
    adjusted, running = [0.0] * len(ps), 0.0
    for rank, i in enumerate(order):
        running = max(running, min(1.0, (len(ps) - rank) * ps[i]))
        adjusted[i] = running
    return adjusted


def compare(a, b):
    """b minus a: difference, 95% confidence interval, Hedges' g, Welch p, exact permutation p."""
    from scipy import stats
    diff = st.mean(b) - st.mean(a)
    test = stats.ttest_ind(b, a, equal_var=False)
    lo, hi = test.confidence_interval()
    na, nb = len(a), len(b)
    pooled = math.sqrt(((na - 1) * st.variance(a) + (nb - 1) * st.variance(b)) / (na + nb - 2))
    g = diff / pooled * (1 - 3 / (4 * (na + nb - 2) - 1)) if pooled else float("nan")
    both, hits, total = a + b, 0, 0
    for idx in itertools.combinations(range(na + nb), na):
        chosen = set(idx)
        x = [both[i] for i in chosen]
        y = [both[i] for i in range(na + nb) if i not in chosen]
        total += 1
        hits += abs(st.mean(y) - st.mean(x)) >= abs(diff) - 1e-9
    return {"diff_ms": diff, "ci_low": lo, "ci_high": hi, "hedges_g": g, "p": float(test.pvalue),
            "p_permutation": hits / total}


def welch_anova(groups):
    """p-value of Welch's one-way ANOVA (does not assume equal variances)."""
    from scipy import stats
    k = len(groups)
    w = [len(x) / st.variance(x) for x in groups]
    total = sum(w)
    grand = sum(wi * st.mean(x) for wi, x in zip(w, groups)) / total
    between = sum(wi * (st.mean(x) - grand) ** 2 for wi, x in zip(w, groups)) / (k - 1)
    h = sum((1 - wi / total) ** 2 / (len(x) - 1) for wi, x in zip(w, groups))
    f = between / (1 + 2 * (k - 2) / (k * k - 1) * h)
    return float(stats.f.sf(f, k - 1, (k * k - 1) / (3 * h)))


def analyse(data):
    """One row per comparison. Configurations with fewer than two repetitions are left out."""
    rows = []
    for measure in MEASURES:
        values = {c: [r[measure] for r in reps if measure in r] for c, reps in data.items()}
        values = {c: v for c, v in values.items() if len(v) >= 2}
        ec = [c for c in values if c != BASE]
        families = []
        if BASE in values:
            families.append(("vs_replication", [(BASE, c) for c in ec]))
        families.append(("ec_pairs", list(itertools.combinations(ec, 2))))
        for family, pairs in families:
            results = [compare(values[a], values[b]) for a, b in pairs]
            welch = holm([r["p"] for r in results])
            perm = holm([r["p_permutation"] for r in results])
            for (a, b), r, p_w, p_p in zip(pairs, results, welch, perm):
                rows.append({"measure": measure, "family": family, "first": a, "second": b,
                             "n_first": len(values[a]), "n_second": len(values[b]), **r,
                             "p_holm": p_w, "p_permutation_holm": p_p})
        if len(ec) >= 3:
            rows.append({"measure": measure, "family": "ec_anova", "first": "all EC", "second": "",
                         "p": welch_anova([values[c] for c in ec])})
    return rows


def fmt_p(p):
    return "$<$0.001" if p < 0.001 else f"{p:.3f}"


def table_rows(rows):
    """Lines of the paper table: difference, g and Holm p for read-only, mixed read and mixed write."""
    configs = load_settings()["configs"]
    by_key = {(r["measure"], r["second"]): r for r in rows if r["family"] == "vs_replication"}
    lines = []
    for cfg, c in configs.items():
        if cfg == BASE or not any((m, cfg) in by_key for m in TABLE_MEASURES):
            continue
        cells = [c["label"].replace(" (10 drives)", "")]
        for m in TABLE_MEASURES:
            r = by_key.get((m, cfg))
            cells += [f"{r['diff_ms']:+.2f}", f"{r['hedges_g']:.1f}", fmt_p(r["p_holm"])] if r else ["", "", ""]
        lines.append(" & ".join(cells) + r" \\")
    return lines


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    run_dir = sys.argv[1]
    data = load(run_dir)
    if not data:
        sys.exit(f"no repetitions found in {run_dir}")
    rows = analyse(data)
    out = os.path.join(run_dir, "summaries")
    cols = ["measure", "family", "first", "second", "n_first", "n_second", "diff_ms", "ci_low", "ci_high",
            "hedges_g", "p", "p_holm", "p_permutation", "p_permutation_holm"]
    write_csv(os.path.join(out, "significance.csv"), cols, [[r.get(k, "") for k in cols] for r in rows])
    with open(os.path.join(out, "table_sig.tex"), "w") as f:
        f.write("\n".join(table_rows(rows)) + "\n")
    print("Repetitions per configuration: " + ", ".join(f"{c}={len(v)}" for c, v in data.items()))
    for r in rows:
        if r["family"] == "vs_replication":
            print(f"{r['measure']:17s} {r['second']:9s} {r['diff_ms']:+7.2f} ms [{r['ci_low']:+.2f}, "
                  f"{r['ci_high']:+.2f}]  g={r['hedges_g']:+.1f}  p_holm={r['p_holm']:.4f}")
        elif r["family"] == "ec_anova":
            print(f"{r['measure']:17s} all EC configurations, Welch ANOVA p={r['p']:.4f}")
    print(f"written: {out}/significance.csv and table_sig.tex")


if __name__ == "__main__":
    main()
