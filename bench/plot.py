"""Figures for the paper from summary.csv (mean and 95% CI over repetitions).

  python -m bench.plot results/<run_id> --out ../ec_paper/Figures
Writes fig_latency.png (read-only, mixed read, mixed write) and fig_overhead.png (measured vs expected).
"""
import argparse
import csv
import os

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from .common import load_settings

ORDER = ["repl-3", "ec-4+2", "ec-5+2", "ec10-8+2", "ec10-7+3", "ec10-6+4"]
SHORT = {"repl-3": "Repl-3", "ec-4+2": "EC 4+2", "ec-5+2": "EC 5+2",
         "ec10-8+2": "EC 8+2\n(10 dr.)", "ec10-7+3": "EC 7+3\n(10 dr.)", "ec10-6+4": "EC 6+4\n(10 dr.)"}
COL = {"repl-3": "#c44e52", "ec-4+2": "#4c72b0", "ec-5+2": "#55a868", "ec10-8+2": "#8172b3",
       "ec10-7+3": "#937860", "ec10-6+4": "#ccb974"}


def load(run_dir):
    with open(os.path.join(run_dir, "summary.csv")) as f:
        rows = {r["config"]: r for r in csv.DictReader(f)}
    return [c for c in ORDER if c in rows], rows


def val(rows, cfg, key):
    m = float(rows[cfg][key])
    ci = rows[cfg][key + "_ci95"]
    return m, (float(ci) if ci not in ("", "nan") else 0.0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    out = a.out or a.run_dir
    os.makedirs(out, exist_ok=True)
    cfgs, rows = load(a.run_dir)
    settings = load_settings()

    fig, axes = plt.subplots(1, 3, figsize=(10, 3.2))
    for ax, (key, title) in zip(axes, [("read_mean", "Read-only: read"), ("mixed_read_mean", "Mixed: read"),
                                       ("mixed_write_mean", "Mixed: write")]):
        ys = [val(rows, c, key) for c in cfgs]
        ax.bar(range(len(cfgs)), [y[0] for y in ys], yerr=[y[1] for y in ys], capsize=2,
               color=[COL[c] for c in cfgs], edgecolor="white")
        ax.set_xticks(range(len(cfgs)))
        ax.set_xticklabels([SHORT[c] for c in cfgs], fontsize=6)
        ax.set_title(title, fontsize=9)
        ax.set_ylabel("Mean latency (ms)" if ax is axes[0] else "")
        ax.grid(axis="y", alpha=0.3)
        ax.set_axisbelow(True)
    fig.tight_layout()
    fig.savefig(os.path.join(out, "fig_latency.png"), dpi=300, bbox_inches="tight")
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(5, 3.0))
    exp = {}
    for c in cfgs:
        cfg = settings["configs"][c]
        exp[c] = 200.0 if cfg["type"] == "replication" else cfg["m"] / cfg["k"] * 100
    xs = range(len(cfgs))
    ax.bar([x - 0.2 for x in xs], [exp[c] for c in cfgs], 0.4, color="#bbbbbb", label="Expected (m/k)")
    ax.bar([x + 0.2 for x in xs], [val(rows, c, "overhead_pct")[0] for c in cfgs], 0.4,
           color=[COL[c] for c in cfgs], label="Measured on disk")
    ax.set_xticks(list(xs))
    ax.set_xticklabels([SHORT[c] for c in cfgs], fontsize=6)
    ax.set_ylabel("Storage overhead (%)")
    ax.legend(fontsize=7)
    ax.grid(axis="y", alpha=0.3)
    ax.set_axisbelow(True)
    fig.tight_layout()
    fig.savefig(os.path.join(out, "fig_overhead.png"), dpi=300, bbox_inches="tight")
    plt.close(fig)
    print("wrote fig_latency.png, fig_overhead.png in", out)


if __name__ == "__main__":
    main()
