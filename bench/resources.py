"""Turn the raw sampler counters into per-phase resource use.

Each run directory holds:
  phases.csv                        phase,start_unix,end_unix  (written by the client)
  hosts/<server>/resources.csv      raw counters from bench/sampler.sh, one row per second
  hosts/client/resources.csv        the same for the client machine (Linux only)

Output: resources.csv in the run directory, one row per (machine, phase) with
  cpu_pct (whole machine), iowait_pct, mem_used_mb (mean), net_rx_mbs, net_tx_mbs, disk_read_mbs,
  disk_write_mbs, minio_cpu_pct (100 = one core), samples.
Clock differences between machines are not corrected here; the preflight check records them.

  python -m bench.resources results/<run_id>      (every run directory below it)
"""
import csv
import os
import sys

CLK_TCK = 100          # jiffies per second on Linux
SECTOR = 512


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def load_samples(path):
    with open(path) as f:
        rows = list(csv.DictReader(f))
    return [{k: _f(v) for k, v in r.items()} for r in rows]


def load_phases(path):
    with open(path) as f:
        return [(r["phase"], float(r["start_unix"]), float(r["end_unix"])) for r in csv.DictReader(f)]


def phase_usage(samples, start, end):
    """Resource use between start and end from the samples just before/inside the window."""
    inside = [s for s in samples if s["ts"] is not None and start <= s["ts"] <= end]
    before = [s for s in samples if s["ts"] is not None and s["ts"] < start]
    pts = ([before[-1]] if before else []) + inside
    if len(pts) < 2:
        return None
    a, b = pts[0], pts[-1]
    dt = b["ts"] - a["ts"]
    if dt <= 0:
        return None
    cpu_keys = ["cpu_user", "cpu_nice", "cpu_system", "cpu_idle", "cpu_iowait", "cpu_irq", "cpu_softirq", "cpu_steal"]

    def d(k):
        return (b[k] - a[k]) if (a.get(k) is not None and b.get(k) is not None) else None

    total = sum(d(k) or 0 for k in cpu_keys)
    out = {"samples": len(pts), "seconds": round(dt, 2)}
    if total > 0:
        out["cpu_pct"] = 100.0 * (1 - (d("cpu_idle") + (d("cpu_iowait") or 0)) / total)
        out["iowait_pct"] = 100.0 * (d("cpu_iowait") or 0) / total
    mem = [s["mem_total_kb"] - s["mem_available_kb"] for s in pts
           if s.get("mem_total_kb") is not None and s.get("mem_available_kb") is not None]
    if mem:
        out["mem_used_mb"] = sum(mem) / len(mem) / 1024
    for k, name, scale in (("net_rx_bytes", "net_rx_mbs", 1), ("net_tx_bytes", "net_tx_mbs", 1),
                           ("disk_read_sectors", "disk_read_mbs", SECTOR), ("disk_write_sectors", "disk_write_mbs", SECTOR)):
        v = d(k)
        if v is not None:
            out[name] = v * scale / dt / 1e6
    ut, st = d("minio_utime"), d("minio_stime")
    if ut is not None and st is not None and ut >= 0 and st >= 0:
        out["minio_cpu_pct"] = 100.0 * (ut + st) / CLK_TCK / dt
    return out


COLS = ["machine", "phase", "seconds", "samples", "cpu_pct", "iowait_pct", "mem_used_mb", "net_rx_mbs", "net_tx_mbs",
        "disk_read_mbs", "disk_write_mbs", "minio_cpu_pct"]


def summarize_run(run_dir):
    phases_path = os.path.join(run_dir, "phases.csv")
    hosts_dir = os.path.join(run_dir, "hosts")
    if not (os.path.exists(phases_path) and os.path.isdir(hosts_dir)):
        return 0
    phases = load_phases(phases_path)
    rows = []
    for machine in sorted(os.listdir(hosts_dir)):
        p = os.path.join(hosts_dir, machine, "resources.csv")
        if not os.path.exists(p):
            continue
        samples = load_samples(p)
        for name, a, b in phases:
            u = phase_usage(samples, a, b)
            if u:
                rows.append({"machine": machine, "phase": name, **u})
    with open(os.path.join(run_dir, "resources.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: (round(v, 3) if isinstance(v, float) else v) for k, v in r.items()})
    return len(rows)


def summarize_tree(root):
    n = 0
    for dirpath, _dirs, files in os.walk(root):
        if "phases.csv" in files:
            n += 1 if summarize_run(dirpath) else 0
    return n


if __name__ == "__main__":
    for root in sys.argv[1:]:
        print(f"{root}: resources.csv written for {summarize_tree(root)} runs")
