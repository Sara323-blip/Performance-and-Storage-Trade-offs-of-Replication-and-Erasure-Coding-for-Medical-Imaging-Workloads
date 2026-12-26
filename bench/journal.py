"""Journal campaign on separate machines: one command runs every stage, in order, and can resume.

  python -m bench.journal --hosts hosts.yaml                 # normally started by ./run_everything.sh
  python -m bench.journal --hosts hosts.yaml --quick         # short version of everything (checks the setup)
  python -m bench.journal --hosts hosts.yaml --run-id ID     # continue an interrupted run

Stages (in this order; each finished task is recorded in results/<run_id>/state.json and skipped on resume):
  preflight      checks machines, disks, sudo, clocks, tools          (always runs, writes preflight.json)
  install        copies MinIO, mc and the helper scripts to the servers, checks versions
  hwinfo         hardware and software record of every machine       -> hardware/
  baseline       iperf3 (network) and fio (disks)                    -> baseline/
  dataset        DICOM datasets for every object size, with checksums -> datasets_manifest.json
  smoke          one short run of every experiment; the campaign stops if any of them fails
  sampler_check  one configuration without and with resource sampling
  e1             main campaign in randomised rounds                   -> e1/<config>/rep<k>/
  e2             degraded reads, three failure methods                 -> e2/<config>/rep<k>/
  e4             concurrency and object size                           -> e4/<config>/<size>/rep<k>/
  healing        rebuild time of a wiped drive (EC only)               -> healing/<config>/rep<k>/
  summaries      tables from the raw files                             -> summaries/
  collect        everything in one zip                                 -> results/<run_id>.zip

Rules: a task that fails is recorded (incidents.log, state.json) and is NOT repeated automatically; its files
are kept. A task interrupted half-way (power cut, Ctrl-C) is started again on resume, and its partial
files are kept next to it as <dir>.interrupted-<n>.
"""
import argparse
import csv
import datetime
import hashlib
import json
import os
import platform
import random
import shlex
import shutil
import subprocess
import sys
import time
import traceback
import zipfile
from contextlib import contextmanager

from . import resources
from .cluster import LocalSampler, RemoteCluster, Tracer, mc_version
from .common import ROOT, Store, dataset_files, load_settings, make_client, summarize, write_csv
from .hosts import load_hosts, plan_nodes
from .remote import RemoteError, make_transport
from .workloads import PREFIX, mixed_workload, raw_bytes, read_workload, upload_dataset

BENCH = os.path.join(ROOT, "bench")
STAGES = ["preflight", "install", "hwinfo", "baseline", "dataset", "smoke", "sampler_check",
          "e1", "e2", "e4", "healing", "repeat", "summaries",
          "collect"]
REPLACE_KEYS = ("configs", "datasets", "sizes", "methods", "down_counts", "concurrency", "reads")


# ---------------------------------------------------------------------------------------- helpers
def merge(base, over):
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict) and k not in REPLACE_KEYS:
            out[k] = merge(out[k], v)
        else:
            out[k] = v
    return out


def load_journal(quick):
    with open(os.path.join(ROOT, "journal.json")) as f:
        j = json.load(f)
    return merge(j, j["quick"]) if quick else j


def now():
    return datetime.datetime.now().strftime("%H:%M:%S")


class Phases:
    """Start and end time (client clock) of every phase of a run, to match with the resource samples."""

    def __init__(self):
        self.rows = []

    @contextmanager
    def __call__(self, name):
        a = time.time()
        try:
            yield
        finally:
            self.rows.append((name, f"{a:.3f}", f"{time.time():.3f}"))

    def save(self, out_dir):
        write_csv(os.path.join(out_dir, "phases.csv"), ["phase", "start_unix", "end_unix"], self.rows)


class AbortCampaign(RuntimeError):
    pass


# ---------------------------------------------------------------------------------------- campaign
class Campaign:
    def __init__(self, args):
        self.args = args
        self.settings = load_settings()
        self.j = load_journal(args.quick)
        self.jq = merge(load_journal(False), load_journal(False)["quick"])     # settings for the smoke tests
        self.hosts = load_hosts(args.hosts)
        if self.hosts.runtime == "docker" and not self.hosts.docker_image:
            self.hosts.docker_image = self.settings["image"]          # the image pinned in configs.json
        self.t = make_transport(self.hosts)
        self.run_id = args.run_id or time.strftime("%Y%m%d-%H%M%S") + ("-quick" if args.quick else "")
        self.run_dir = os.path.join(getattr(args, "results_root", None) or os.path.join(ROOT, "results"), self.run_id)
        os.makedirs(self.run_dir, exist_ok=True)
        self.state_path = os.path.join(self.run_dir, "state.json")
        self.state = {"done": {}, "failed": {}, "started": {}}
        if os.path.exists(self.state_path):
            with open(self.state_path) as f:
                self.state = json.load(f)
        self.caps = {"sudo": False, "netdrop": False, "drop_caches": False}
        self.skipped_configs = {}

    # -- logging and state ---------------------------------------------------------------------
    def log(self, msg):
        print(f"[{now()}] {msg}", flush=True)

    def incident(self, msg):
        self.log("INCIDENT: " + msg)
        with open(os.path.join(self.run_dir, "incidents.log"), "a") as f:
            f.write(f"{datetime.datetime.now().isoformat(timespec='seconds')} {msg}\n")

    def save_state(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f, indent=1)
        os.replace(tmp, self.state_path)

    def task(self, tid, fn, out_dir=None, fatal=False):
        """Run one task once. Finished tasks are skipped; failed ones are kept and not retried."""
        if tid in self.state["done"]:
            return True
        if tid in self.state["failed"] and not self.args.retry_failed:
            self.log(f"skip {tid} (failed earlier; use --retry-failed to try again)")
            return False
        if out_dir and os.path.exists(out_dir) and (tid in self.state["started"] or tid in self.state["failed"]):
            k = 1
            tag = "failed" if tid in self.state["failed"] else "interrupted"
            while os.path.exists(f"{out_dir}.{tag}-{k}"):
                k += 1
            os.rename(out_dir, f"{out_dir}.{tag}-{k}")
            self.incident(f"{tid}: earlier attempt kept as {os.path.basename(out_dir)}.{tag}-{k}")
        self.state["started"][tid] = datetime.datetime.now().isoformat(timespec="seconds")
        self.save_state()
        self.log(f"=== {tid} ===")
        t0 = time.time()
        try:
            fn()
        except KeyboardInterrupt:
            self.log(f"interrupted during {tid}; run the same command again to continue")
            raise
        except Exception as e:
            self.state["failed"][tid] = {"error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-3000:]}
            self.state["started"].pop(tid, None)
            self.save_state()
            self.incident(f"{tid} FAILED: {type(e).__name__}: {e}")
            if fatal:
                raise AbortCampaign(f"{tid} failed: {e}")
            return False
        self.state["done"][tid] = round(time.time() - t0, 1)
        self.state["started"].pop(tid, None)
        self.state["failed"].pop(tid, None)
        self.save_state()
        return True

    # -- plan -------------------------------------------------------------------------------------
    def runnable_configs(self, names):
        out = []
        for n in names:
            cfg = self.settings["configs"][n]
            planned, why = plan_nodes(cfg, self.hosts)
            if planned is None:
                self.skipped_configs[n] = why
            else:
                out.append(n)
        return out

    def make_plan(self):
        path = os.path.join(self.run_dir, "plan.json")
        if os.path.exists(path):
            with open(path) as f:
                plan = json.load(f)
            self.skipped_configs = plan.get("skipped_configs", {})
            return plan
        rng = random.Random(self.j["seed"])
        configs = self.runnable_configs(self.j["configs"])
        ec = [c for c in configs if self.settings["configs"][c]["type"] == "ec"]
        e1 = []
        for r in range(1, self.j["e1"]["rounds"] + 1):
            order = configs[:]
            rng.shuffle(order)
            e1 += [{"config": c, "rep": r, "position": i + 1} for i, c in enumerate(order)]
        e2 = [{"config": c, "rep": r} for c in configs for r in range(1, self.j["e2"]["repetitions"] + 1)]
        rng.shuffle(e2)
        e4 = [{"config": c, "size": s, "rep": r} for c in configs for s in self.j["e4"]["sizes"]
              for r in range(1, self.j["e4"]["repetitions"] + 1)]
        rng.shuffle(e4)
        heal = [{"config": c, "rep": r} for c in ec for r in range(1, self.j["healing"]["repetitions"] + 1)]
        rng.shuffle(heal)
        rj = self.j["repeat"]
        rep_cfgs = self.runnable_configs(rj["configs"])
        repeat = [{"config": c, "rep": r} for c in rep_cfgs for r in range(1, rj["repetitions"] + 1)]
        rng.shuffle(repeat)
        plan = {"seed": self.j["seed"], "quick": self.args.quick, "configs": configs,
                "skipped_configs": self.skipped_configs, "e1": e1, "e2": e2, "e4": e4, "healing": heal,
                "repeat": repeat}
        with open(path, "w") as f:
            json.dump(plan, f, indent=1)
        if self.skipped_configs:
            for c, why in self.skipped_configs.items():
                self.incident(f"configuration {c} is skipped: {why}")
        return plan

    # -- small building blocks ----------------------------------------------------------------------
    def cluster(self, name):
        return RemoteCluster(name, self.settings["configs"][name], self.settings, self.hosts, self.t, log=self.log)

    def dataset_dir(self, size, j=None):
        d = (j or self.j)["datasets"][size]
        return os.path.join(ROOT, "datasets", f"{size}-n{d['count']}-s{d['seed']}")

    def noretry_store(self, cfg, eps, seed):
        s = self.settings
        return Store(cfg, s, client_factory=lambda ep: make_client(ep, s["user"], s["password"], no_retry=True),
                     seed=seed, eps=eps)

    def _safe(self, what, fn):
        try:
            fn()
        except Exception as e:
            self.incident(f"{what}: {type(e).__name__}: {e}")

    @contextmanager
    def fresh_cluster(self, name, out_dir, ph, sample=True, tag=None):
        """Start a clean cluster, check its layout, sample resources; always clean up afterwards."""
        cl = self.cluster(name)
        os.makedirs(out_dir, exist_ok=True)
        tag = tag or f"{self.run_id}-{os.getpid()}"
        meta = {"config": name, "servers": [s.name for s in cl.nodes], "drives_per_server": cl.per_node,
                "urls": cl.urls(), "started": datetime.datetime.now().isoformat(timespec="seconds"),
                "sampling": sample}
        local = None
        cl.teardown(wipe=True)
        try:
            with ph("start"):
                cl.start()
                meta["ready_sec"] = round(cl.wait_ready(), 1)
            cl.check_layout(out_dir)
            if sample:
                cl.start_samplers(tag, self.j["sampler_interval_sec"])
                local = LocalSampler(os.path.join(BENCH, "sampler.sh"), self.j["sampler_interval_sec"],
                                     os.path.join(out_dir, "hosts", "client", "resources.csv"), log=self.log)
            yield cl, meta
        finally:
            meta["ended"] = datetime.datetime.now().isoformat(timespec="seconds")
            if sample:
                self._safe("stop samplers", lambda: cl.stop_samplers(tag, os.path.join(out_dir, "hosts")))
                if local:
                    local.stop()
            self._safe("fetch logs", lambda: cl.fetch_logs(os.path.join(out_dir, "hosts")))
            ph.save(out_dir)
            with open(os.path.join(out_dir, "run.json"), "w") as f:
                json.dump(meta, f, indent=1)
            self._safe("teardown", lambda: cl.teardown(wipe=True))

    def upload(self, cl, store, ds_dir, out_dir, ph, meta):
        before = cl.data_bytes()
        with ph("upload"):
            up = upload_dataset(store, ds_dir)
        write_csv(os.path.join(out_dir, "upload.csv"), ["key", "ms", "ok"], up)
        self.save_errors(store, out_dir)
        if not all(r[2] for r in up):
            raise RuntimeError(f"{sum(1 for r in up if not r[2])} uploads failed")
        time.sleep(2)                                   # let MinIO finish writing metadata
        after = cl.data_bytes()
        raw = raw_bytes(ds_dir)
        ov = {"before_bytes": before, "after_bytes": after, "raw_bytes": raw,
              "overhead_pct": ((after - before) / raw - 1.0) * 100.0 if raw else float("nan"),
              "ready_sec": meta.get("ready_sec")}
        with open(os.path.join(out_dir, "overhead.json"), "w") as f:
            json.dump(ov, f, indent=1)

    @staticmethod
    def save_errors(store, out_dir):
        """Error code of every failed attempt so far; the file exists only if something failed."""
        if store.errors:
            write_csv(os.path.join(out_dir, "errors.csv"), ["unix_time", "op", "key", "endpoint", "error"],
                      store.errors)

    # -- experiments ------------------------------------------------------------------------------------
    def run_standard(self, name, rep, out_dir, j, sample=True, extra_meta=None):
        """The ICCA procedure (upload, overhead, read-only, mixed) plus a cold read pass."""
        cfg = self.settings["configs"][name]
        read = merge(self.settings["read"], j.get("read", {}))
        mixed = merge(self.settings["mixed"], j.get("mixed", {}))
        ds = self.dataset_dir(j["default_dataset"], j)
        ph = Phases()
        with self.fresh_cluster(name, out_dir, ph, sample=sample) as (cl, meta):
            meta.update(extra_meta or {}, rep=rep, dataset=os.path.basename(ds))
            store = Store(cfg, self.settings, seed=rep, eps=cl.urls())
            self.upload(cl, store, ds, out_dir, ph, meta)
            with ph("read"):
                rows = read_workload(store, ds, read["reads"], read["warmup"], read["seed"] + rep, read["concurrency"])
            write_csv(os.path.join(out_dir, "read.csv"), ["i", "key", "endpoint", "ms", "ok"], rows)
            meta["cold_read"] = "not requested"
            if j["e1"].get("cold_read"):
                with ph("drop_caches"):
                    dropped = cl.drop_caches()
                if dropped:
                    keys = [PREFIX + n for n in dataset_files(ds)]
                    random.Random(read["seed"] + 1000 + rep).shuffle(keys)
                    with ph("read_cold"):
                        cold = []
                        for i, k in enumerate(keys):
                            ms, ep, ok = store.get(k)
                            cold.append((i, k, ep, ms, ok))
                    write_csv(os.path.join(out_dir, "read_cold.csv"), ["i", "key", "endpoint", "ms", "ok"], cold)
                    meta["cold_read"] = "done: every object read once after the page cache was dropped"
                else:
                    meta["cold_read"] = "skipped: page cache could not be dropped"
            with ph("mixed"):
                mrows, written = mixed_workload(store, ds, mixed["duration_sec"], mixed["warmup_sec"],
                                                mixed["read_pct"], mixed["seed"] + rep)
            write_csv(os.path.join(out_dir, "mixed.csv"), ["t_sec", "op", "ms", "ok"], mrows)
            self.save_errors(store, out_dir)
            for k in written:
                store.delete(k)

    def run_failure(self, name, rep, out_dir, j):
        cfg = self.settings["configs"][name]
        e2 = j["e2"]
        ds = self.dataset_dir(j["default_dataset"], j)
        keys = [PREFIX + n for n in dataset_files(ds)]
        ph = Phases()
        rows, summary = [], []
        rng = random.Random(j["seed"] * 100 + rep)
        with self.fresh_cluster(name, out_dir, ph) as (cl, meta):
            meta["rep"] = rep
            self.upload(cl, Store(cfg, self.settings, seed=rep, eps=cl.urls()), ds, out_dir, ph, meta)
            tracer = Tracer(cl, os.path.join(out_dir, "trace.jsonl"), log=self.log) if cfg["type"] == "ec" else None
            try:
                def one_pass(method, down, label, eps, fallback):
                    st = self.noretry_store(cfg, eps, seed=rep)
                    res = []
                    for i in range(e2["reads"]):
                        r = st.get_detailed(rng.choice(keys), fallback=fallback)
                        res.append(r)
                        rows.append((method, down, down * cl.per_node, label, i, r["endpoint"], round(r["ms"], 3),
                                     r["ok"], r["error"], r["attempts"]))
                    ok = [r["ms"] for r in res if r["ok"]]
                    s = summarize(ok)
                    summary.append({"method": method, "nodes_down": down, "drives_down": down * cl.per_node,
                                    "client": label, "reads": len(res), "failed": len(res) - len(ok),
                                    "mean_ms": s["mean"], "p50_ms": s["p50"], "p95_ms": s["p95"], "max_ms": s["max"],
                                    "recovery_sec": ""})

                with ph("healthy"):
                    one_pass("none", 0, "aware", cl.urls(), False)
                methods = [m for m in e2["methods"] if m != "netdrop" or self.caps["sudo"] or self.caps["netdrop"]
                           or self.t.kind == "docker"]
                if len(methods) < len(e2["methods"]):
                    meta["netdrop"] = "skipped: iptables not available (no sudo or no NET_ADMIN)"
                rng.shuffle(methods)
                for method in methods:
                    for down in e2["down_counts"]:
                        if down >= len(cl.nodes):
                            continue
                        victims, alive = cl.nodes[-down:], cl.nodes[:-down]
                        with ph(f"{method}-{down}-fail"):
                            for v in victims:
                                cl.fail(v, method)
                            time.sleep(e2["settle_sec"])
                        with ph(f"{method}-{down}-aware"):
                            one_pass(method, down, "aware", cl.urls(alive), False)
                        if down in e2.get("down_counts_unaware", []):
                            with ph(f"{method}-{down}-unaware"):
                                one_pass(method, down, "unaware", cl.urls(), True)
                        with ph(f"{method}-{down}-recovery"):
                            for v in victims:
                                cl.restore(v, method)
                            try:
                                rec = round(cl.wait_ready(timeout=e2["recovery_timeout_sec"]), 1)
                            except TimeoutError as e:
                                rec = None
                                self.incident(f"{name} rep{rep} {method} {down}: not recovered: {e}")
                        for srow in summary:
                            if srow["method"] == method and srow["nodes_down"] == down:
                                srow["recovery_sec"] = rec if rec is not None else "timeout"
                        if rec is None:
                            raise RuntimeError(f"cluster did not recover after {method} of {down} server(s)")
            finally:
                if tracer:
                    tracer.stop()
                write_csv(os.path.join(out_dir, "failure_reads.csv"),
                          ["method", "nodes_down", "drives_down", "client", "i", "endpoint", "ms", "ok", "error",
                           "attempts"], rows)
                if summary:
                    with open(os.path.join(out_dir, "failure_summary.csv"), "w", newline="") as f:
                        w = csv.DictWriter(f, fieldnames=list(summary[0]))
                        w.writeheader()
                        w.writerows(summary)

    def run_concurrency(self, name, size, rep, out_dir, j):
        cfg = self.settings["configs"][name]
        e4 = j["e4"]
        ds = self.dataset_dir(size, j)
        ph = Phases()
        with self.fresh_cluster(name, out_dir, ph) as (cl, meta):
            meta.update(rep=rep, size=size, dataset=os.path.basename(ds))
            store = Store(cfg, self.settings, seed=rep, eps=cl.urls())
            self.upload(cl, store, ds, out_dir, ph, meta)
            conc = list(e4["concurrency"])
            random.Random(j["seed"] + rep).shuffle(conc)
            meta["concurrency_order"] = conc
            for c in conc:
                with ph(f"read-c{c}"):
                    rows = read_workload(store, ds, e4["reads"][size], e4["warmup"], 7 + rep * 10 + c, c)
                write_csv(os.path.join(out_dir, f"read_c{c}.csv"), ["i", "key", "endpoint", "ms", "ok"], rows)
                self.save_errors(store, out_dir)

    def run_healing(self, name, rep, out_dir, j):
        cfg = self.settings["configs"][name]
        hj = j["healing"]
        ds = self.dataset_dir(j["default_dataset"], j)
        n_obj = len(dataset_files(ds))
        ph = Phases()
        with self.fresh_cluster(name, out_dir, ph) as (cl, meta):
            meta["rep"] = rep
            self.upload(cl, Store(cfg, self.settings, seed=rep, eps=cl.urls()), ds, out_dir, ph, meta)
            victim = cl.nodes[-1]
            before = cl.count_objects(victim, 0, PREFIX)
            with ph("stop-and-wipe"):
                cl.stop_node(victim)
                d = victim.data_dirs()[0]
                self.t.run(victim, f"rm -rf {d}; mkdir -p {d}", timeout=600)
            timeline, infos = [], []
            done_sec = None
            with ph("healing"):
                cl.start_node(victim)
                t0 = time.time()
                last_info = -1e9
                while time.time() - t0 < hj["timeout_sec"]:
                    t = time.time() - t0
                    try:
                        c = cl.count_objects(victim, 0, PREFIX)
                    except RemoteError:
                        c = None
                    timeline.append((round(t, 2), c))
                    if t - last_info >= 10:
                        last_info = t
                        try:
                            infos.append({"t": round(t, 1), "info": cl.mc_info()})
                        except Exception as e:
                            infos.append({"t": round(t, 1), "error": str(e)[:200]})
                    if c is not None and c >= n_obj:
                        done_sec = round(t, 2)
                        break
                    time.sleep(hj["poll_sec"])
            write_csv(os.path.join(out_dir, "healing_timeline.csv"), ["t_sec", "objects_on_drive"], timeline)
            with open(os.path.join(out_dir, "healing_info.jsonl"), "w") as f:
                for x in infos:
                    f.write(json.dumps(x) + "\n")
            res = {"victim": victim.name, "drive": victim.drives[0], "objects": n_obj, "objects_before_wipe": before,
                   "seconds_to_complete": done_sec, "completed": done_sec is not None,
                   "timeout_sec": hj["timeout_sec"],
                   "measure": "time from restart until every object has xl.meta on the wiped drive"}
            with open(os.path.join(out_dir, "healing.json"), "w") as f:
                json.dump(res, f, indent=1)
            if before != n_obj:
                self.incident(f"healing {name} rep{rep}: {before} of {n_obj} objects on the drive before the wipe")
            if done_sec is None:
                self.incident(f"healing {name} rep{rep}: not complete after {hj['timeout_sec']} s")

    def run_repeat(self, name, rep, out_dir, j):
        """Fresh cluster, upload, then check what is on disk and whether every server can read every object.

        The conference study excluded two runs (failed reads with less data on disk than expected, and more data
        than expected) without enough records to explain them. This repeats that start and keeps the evidence:
        error codes, bytes per object on every drive at three moments, and the server logs. No retries.
        """
        cfg = self.settings["configs"][name]
        settle = j["repeat"]["settle_sec"]
        ds = self.dataset_dir(j["default_dataset"], j)
        keys = [PREFIX + n for n in dataset_files(ds)]
        raw = raw_bytes(ds)
        ph = Phases()
        disk, reads, overhead = [], [], {}
        with self.fresh_cluster(name, out_dir, ph, sample=False) as (cl, meta):
            meta.update(rep=rep, dataset=os.path.basename(ds))
            before = cl.data_bytes()

            def measure(when):
                with ph(f"disk-{when}"):
                    overhead[when] = ((cl.data_bytes() - before) / raw - 1.0) * 100.0
                    disk.extend((when, *row) for row in cl.object_bytes(PREFIX))

            try:
                store = self.noretry_store(cfg, cl.urls(), seed=rep)
                with ph("upload"):
                    up = upload_dataset(store, ds)
                uploaded = time.time()
                write_csv(os.path.join(out_dir, "upload.csv"), ["key", "ms", "ok"], up)
                self.save_errors(store, out_dir)
                time.sleep(2)                           # the moment at which E1 measures the overhead
                measure("2s")
                time.sleep(max(0.0, settle - (time.time() - uploaded)))
                measure("settled")
                with ph("read-all"):
                    for url in cl.urls():
                        one = self.noretry_store(cfg, [url], seed=rep)
                        for k in keys:
                            r = one.get_detailed(k)
                            reads.append((url, k, round(r["ms"], 3), r["ok"], r["error"]))
                measure("after-reads")
                errors = sorted({e[4] for e in store.errors} | {r[4] for r in reads if r[4]})
                res = {"objects": len(keys), "uploads_failed": sum(1 for r in up if not r[2]),
                       "reads": len(reads), "reads_failed": sum(1 for r in reads if not r[3]),
                       "errors": ";".join(errors), "overhead_pct_2s": round(overhead["2s"], 3),
                       "overhead_pct_settled": round(overhead["settled"], 3),
                       "overhead_pct_after_reads": round(overhead["after-reads"], 3), "settle_sec": settle}
                with open(os.path.join(out_dir, "repeat.json"), "w") as f:
                    json.dump(res, f, indent=1)
                if res["uploads_failed"] or res["reads_failed"]:
                    self.incident(f"repeat {name} rep{rep}: {res['uploads_failed']} uploads and "
                                  f"{res['reads_failed']} reads failed ({res['errors']})")
            finally:
                write_csv(os.path.join(out_dir, "disk.csv"), ["when", "server", "drive", "object", "bytes"], disk)
                write_csv(os.path.join(out_dir, "read_all.csv"), ["endpoint", "key", "ms", "ok", "error"], reads)

    # -- stages ------------------------------------------------------------------------------------------
    def stage_preflight(self):
        rep = {"time": datetime.datetime.now().isoformat(timespec="seconds"), "transport": self.t.kind,
               "minio_runtime": self.hosts.runtime,
               "minio_release": self.hosts.minio_release or self.j["minio_release"],
               "minio_source": self.hosts.minio_source or None,
               "docker_image": self.hosts.docker_image if self.hosts.runtime == "docker" else None,
               "client": {"platform": platform.platform(), "python": sys.version.split()[0]}, "servers": {}}
        problems, warnings = [], []
        for mod in ("boto3", "yaml", "numpy", "pydicom"):
            try:
                __import__(mod)
            except ImportError:
                problems.append(f"client: Python package {mod} is missing (pip install -r requirements.txt)")
        mcv = mc_version(self.hosts, self.t)
        if not mcv:
            problems.append("client: the MinIO client `mc` does not run (tools/get_binaries.sh puts it in tools/bin)")
        else:
            rep["client"]["mc"] = mcv
        if self.t.kind == "ssh" and sys.platform != "linux":
            warnings.append("client: not Linux; client resources will not be sampled")
        sudo_all = True
        netdrop_all = drop_all = True
        for s in self.hosts.servers:
            r = {}
            try:
                t_a = time.time()
                out = self.t.run(s, "uname -m; date +%s.%N", timeout=30)
                t_b = time.time()
                arch, ts = out.stdout.split()[:2]
                r["arch"] = arch
                r["clock_offset_sec"] = round(float(ts) - (t_a + t_b) / 2, 3)
                if abs(r["clock_offset_sec"]) > 0.2:
                    warnings.append(f"{s.name}: clock differs from the client by {r['clock_offset_sec']} s "
                                    "(turn on time synchronisation, for example chrony)")
            except Exception as e:
                problems.append(f"{s.name}: cannot run commands ({e})")
                rep["servers"][s.name] = r
                continue
            for d in s.drives:
                chk = self.t.run(s, f"[ -d {d} ] && touch {d}/.mb_write_test && rm -f {d}/.mb_write_test && echo ok",
                                 check=False)
                if "ok" not in chk.stdout:
                    problems.append(f"{s.name}: drive {d} does not exist or is not writable by {self.hosts.user or 'this user'}")
                if self.t.kind == "ssh":
                    same = self.t.run(s, f"[ \"$(stat -c %d {d})\" = \"$(stat -c %d /)\" ] && echo root", check=False)
                    if "root" in same.stdout:
                        warnings.append(f"{s.name}: drive {d} is on the system disk; use a separate data disk")
                    free = self.t.run(s, f"df -Pk {d} | tail -n 1", check=False).stdout.split()
                    if len(free) >= 4 and free[3].isdigit() and int(free[3]) < 20 * 1024 * 1024:
                        warnings.append(f"{s.name}: drive {d} has less than 20 GB free")
            if self.hosts.runtime == "docker":
                dv = self.t.run(s, "docker version --format '{{.Server.Version}} {{.Server.Os}}' 2>&1", check=False)
                parts = dv.stdout.split()
                if dv.returncode != 0 or len(parts) != 2:
                    problems.append(f"{s.name}: Docker does not work for user {self.hosts.user} "
                                    f"({(dv.stdout or dv.stderr).strip()[-160:]}); install Docker and add the user to "
                                    "the `docker` group (see README_FOR_OPERATOR.md)")
                elif parts[1] != "linux":
                    problems.append(f"{s.name}: Docker runs {parts[1]}, but Linux is needed (host networking)")
                else:
                    r["docker"] = parts[0]
                    if self.t.run(s, "[ \"$(id -u)\" != 0 ] && echo ok", check=False).stdout.strip() != "ok":
                        warnings.append(f"{s.name}: logged in as root; the MinIO container will run as root")
            if self.t.kind == "ssh":
                ok = self.t.can_sudo(s)
                r["sudo"] = ok
                sudo_all &= ok
                for tool in ("iptables", "iperf3", "fio"):
                    have = self.t.run(s, f"command -v {tool} || ls /usr/sbin/{tool} /sbin/{tool} 2>/dev/null",
                                      check=False)
                    r[tool] = bool(have.stdout.strip())
                    if not r[tool]:
                        (warnings if tool != "iptables" else problems).append(
                            f"{s.name}: `{tool}` is not installed (see README_FOR_OPERATOR.md)")
            if self.t.kind == "k8s":
                r["pod"] = self.t.pod(s)
                ok = self.t.can_netdrop(s)
                r["iptables_net_admin"] = ok
                netdrop_all &= ok
                if not ok:
                    problems.append(f"{s.name}: iptables does not work in pod {r['pod']} (NET_ADMIN capability "
                                    "missing? see k8s/manifests.yaml)")
                ok = self.t.can_drop_caches(s)
                r["drop_caches"] = ok
                drop_all &= ok
                for tool in ("iperf3", "fio"):
                    if not self.t.run(s, f"command -v {tool}", check=False).stdout.strip():
                        warnings.append(f"{s.name}: `{tool}` is not in the server image")
            rep["servers"][s.name] = r
        if self.t.kind == "k8s":
            self.caps["netdrop"] = netdrop_all
            self.caps["drop_caches"] = drop_all
            if not drop_all:
                warnings.append("k8s: the server pods are not privileged; the page cache cannot be dropped and "
                                "cold reads are skipped (see k8s/make_manifests.py --privileged)")
        if self.t.kind == "ssh":
            self.caps["sudo"] = sudo_all
            if not sudo_all:
                msg = ("passwordless sudo for `iptables` and `tee /proc/sys/vm/drop_caches` is not available on every "
                       "server; it is needed to drop the page cache and to block the network (see README_FOR_OPERATOR.md)")
                if self.args.no_sudo:
                    warnings.append(msg + "; continuing without these two parts (--no-sudo)")
                    problems = [p for p in problems if "iptables" not in p]
                else:
                    problems.append(msg + ". Fix it, or run with --no-sudo to skip those parts.")
        for c, why in self.skipped_configs.items():
            warnings.append(f"configuration {c} will be skipped: {why}")
        rep["problems"], rep["warnings"], rep["caps"] = problems, warnings, self.caps
        with open(os.path.join(self.run_dir, "preflight.json"), "w") as f:
            json.dump(rep, f, indent=1)
        for w in warnings:
            self.log("warning: " + w)
        if problems:
            for p in problems:
                self.log("PROBLEM: " + p)
            raise AbortCampaign(f"pre-flight check found {len(problems)} problem(s); see above and preflight.json")
        self.log(f"pre-flight check passed ({len(self.hosts.servers)} servers, transport {self.t.kind})")

    def stage_install(self):
        want = self.hosts.minio_release or self.j["minio_release"]
        for s in self.hosts.servers:
            self.t.run(s, f"mkdir -p {self.hosts.workdir}/bin {self.hosts.workdir}/logs {self.hosts.workdir}/samples")
            for script in ("sampler.sh", "hwinfo.sh"):
                self.t.put(s, os.path.join(BENCH, script), f"{self.hosts.workdir}/{script}")
            if self.hosts.runtime == "docker":
                img = shlex.quote(self.hosts.docker_image)
                self.t.run(s, f"docker image inspect {img} > /dev/null 2>&1 || docker pull -q {img} > /dev/null",
                           timeout=1800)
                # `minio` on the server is a small wrapper that runs the program from the image, so that version
                # checks and hardware records work the same way in both runtimes
                wrapper = f"#!/bin/sh\nexec docker run --rm --entrypoint minio {img} \"$@\"\n"
                self.t.run(s, f"printf '%s' {shlex.quote(wrapper)} > {self.hosts.minio_bin} && "
                              f"chmod +x {self.hosts.minio_bin}")
            elif self.t.kind == "ssh":   # (k8s: MinIO and mc are in the server image)
                arch = self.t.run(s, "uname -m").stdout.strip()
                folder = {"x86_64": "linux-amd64", "aarch64": "linux-arm64"}.get(arch)
                src = os.path.join(ROOT, "tools", "bin", folder or "missing")
                if not folder or not os.path.exists(os.path.join(src, "minio")):
                    raise RuntimeError(f"{s.name}: no MinIO binary for {arch} in tools/bin/ "
                                       "(run tools/get_binaries.sh)")
                for b in ("minio", "mc"):
                    self.t.put(s, os.path.join(src, b), f"{self.hosts.workdir}/bin/{b}")
                self.t.run(s, f"chmod +x {self.hosts.workdir}/bin/minio {self.hosts.workdir}/bin/mc")
            ver = self.t.run(s, f"{self.hosts.minio_bin} --version | head -n 1").stdout.strip()
            if want not in ver:
                raise RuntimeError(f"{s.name}: MinIO version is '{ver}', expected {want}")
            self.log(f"  {s.name}: {ver}")

    def stage_hwinfo(self):
        out_dir = os.path.join(self.run_dir, "hardware")
        os.makedirs(out_dir, exist_ok=True)
        for s in self.hosts.servers:
            out = self.t.run(s, f"sh {self.hosts.workdir}/hwinfo.sh {self.hosts.minio_bin} {' '.join(s.drives)}",
                             check=False, timeout=60)
            with open(os.path.join(out_dir, f"{s.name}.txt"), "w") as f:
                f.write(out.stdout + (("\n--- errors ---\n" + out.stderr) if out.stderr.strip() else ""))
        out = subprocess.run(["sh", os.path.join(BENCH, "hwinfo.sh"), shutil.which("minio") or "minio"],
                             capture_output=True, text=True)
        with open(os.path.join(out_dir, "client.txt"), "w") as f:
            f.write(out.stdout)
        if self.t.kind == "k8s":
            for name, args in (("k8s_pods.txt", ["get", "pods", "-o", "wide"]),
                               ("k8s_pods.yaml", ["get", "pods", "-o", "yaml"]),
                               ("k8s_nodes.txt", ["get", "nodes", "-o", "wide"]),
                               ("k8s_nodes_describe.txt", ["describe", "nodes"])):
                k = subprocess.run(["kubectl", "-n", self.hosts.namespace, *args], capture_output=True, text=True)
                with open(os.path.join(out_dir, name), "w") as f:
                    f.write(k.stdout + k.stderr)
        self.log(f"  hardware records in {out_dir}")

    def stage_baseline(self):
        out_dir = os.path.join(self.run_dir, "baseline")
        os.makedirs(out_dir, exist_ok=True)
        if self.t.kind not in ("ssh", "k8s"):
            with open(os.path.join(out_dir, "SKIPPED.txt"), "w") as f:
                f.write("dry run: no network or disk baseline\n")
            self.log("  baseline skipped (dry run)")
            return
        have_iperf = shutil.which("iperf3") is not None
        for s in self.hosts.servers:
            d = os.path.join(out_dir, s.name)
            os.makedirs(d, exist_ok=True)
            ping = subprocess.run(["ping", "-c", "20", "-i", "0.2", s.address], capture_output=True, text=True)
            open(os.path.join(d, "ping.txt"), "w").write(ping.stdout + ping.stderr)
            if have_iperf:
                self.t.run(s, "iperf3 -s -1 -D", check=False)
                time.sleep(1)
                ip = subprocess.run(["iperf3", "-c", s.address, "-t", "10", "-J"], capture_output=True, text=True)
                open(os.path.join(d, "iperf3.json"), "w").write(ip.stdout or ip.stderr)
            for k, drive in enumerate(s.drives, 1):
                job = (f"mkdir -p {drive}/minio-bench-fio && "
                       f"for rw in write read randread; do bs=1M; [ $rw = randread ] && bs=64k; "
                       f"fio --name=$rw --directory={drive}/minio-bench-fio --rw=$rw --bs=$bs --size=1G --direct=1 "
                       f"--runtime=20 --time_based --output-format=json; done; rm -rf {drive}/minio-bench-fio")
                out = self.t.run(s, job, check=False, timeout=600)
                open(os.path.join(d, f"fio_drive{k}.json"), "w").write(out.stdout + out.stderr)
            self.log(f"  {s.name}: baseline done")
        if not have_iperf:
            self.incident("iperf3 is not installed on the client; network bandwidth not measured")

    def stage_dataset(self):
        manifest = {}
        sizes = set(self.j["datasets"]) | set(self.jq["datasets"])
        for size in sorted(sizes):
            for j in (self.j, self.jq):
                if size not in j["datasets"]:
                    continue
                d = j["datasets"][size]
                out = self.dataset_dir(size, j)
                if not (os.path.isdir(out) and len(dataset_files(out)) == d["count"]):
                    shutil.rmtree(out, ignore_errors=True)
                    self.log(f"  generating {os.path.basename(out)}")
                    subprocess.run([sys.executable, "-m", "bench.dataset", "--out", out, "--count", str(d["count"]),
                                    "--rows", str(d["rows"]), "--cols", str(d["cols"]), "--seed", str(d["seed"]),
                                    "--fixed-uids"], check=True, cwd=ROOT)
                files = {}
                for n in dataset_files(out):
                    with open(os.path.join(out, n), "rb") as f:
                        files[n] = hashlib.sha256(f.read()).hexdigest()
                manifest[os.path.basename(out)] = {"spec": d, "bytes": raw_bytes(out), "sha256": files}
        with open(os.path.join(self.run_dir, "datasets_manifest.json"), "w") as f:
            json.dump(manifest, f, indent=1)

    def stage_smoke(self):
        jq = self.jq
        base = os.path.join(self.run_dir, "smoke")
        smoke_cfgs = self.runnable_configs(jq["configs"])
        ec = [c for c in smoke_cfgs if self.settings["configs"][c]["type"] == "ec"]
        for c in smoke_cfgs:
            out = os.path.join(base, "e1", c)
            self.task(f"smoke/e1/{c}", lambda c=c, out=out: self.run_standard(c, 1, out, jq), out, fatal=True)
            self.check_files(out, ["upload.csv", "read.csv", "mixed.csv", "overhead.json", "phases.csv"])
        if ec:
            c = ec[0]
            out = os.path.join(base, "e2", c)
            self.task(f"smoke/e2/{c}", lambda: self.run_failure(c, 1, out, jq), out, fatal=True)
            self.check_files(out, ["failure_reads.csv", "failure_summary.csv"])
            out = os.path.join(base, "e4", c)
            size = jq["e4"]["sizes"][-1]
            self.task(f"smoke/e4/{c}", lambda: self.run_concurrency(c, size, 1, out, jq), out, fatal=True)
            out = os.path.join(base, "healing", c)
            self.task(f"smoke/healing/{c}", lambda: self.run_healing(c, 1, out, jq), out, fatal=True)
            self.check_files(out, ["healing.json"])
            out = os.path.join(base, "repeat", c)
            self.task(f"smoke/repeat/{c}", lambda: self.run_repeat(c, 1, out, jq), out, fatal=True)
            self.check_files(out, ["repeat.json", "disk.csv", "read_all.csv"])
        self.log("  smoke tests passed: every experiment ran once and wrote its files")

    def check_files(self, out_dir, names):
        missing = [n for n in names if not os.path.exists(os.path.join(out_dir, n))]
        if missing:
            raise AbortCampaign(f"{out_dir}: missing {', '.join(missing)}")

    def stage_sampler_check(self):
        c = self.j["sampler_check"]["config"]
        if c not in self.runnable_configs([c]):
            self.log(f"  sampler check skipped: {c} cannot run here")
            return
        for label, sample in (("without_sampling", False), ("with_sampling", True)):
            out = os.path.join(self.run_dir, "sampler_check", label)
            self.task(f"sampler_check/{label}", lambda out=out, sample=sample:
                      self.run_standard(c, 1, out, self.j, sample=sample), out)

    def stage_e1(self, plan):
        n = len(plan["e1"])
        for k, t in enumerate(plan["e1"], 1):
            out = os.path.join(self.run_dir, "e1", t["config"], f"rep{t['rep']}")
            self.task(f"e1/round{t['rep']}/{t['config']}",
                      lambda t=t, out=out, k=k: self.run_standard(t["config"], t["rep"], out, self.j,
                                                                  extra_meta={"round": t["rep"], "position": t["position"],
                                                                              "campaign_index": k, "campaign_runs": n}),
                      out)

    def stage_e2(self, plan):
        for t in plan["e2"]:
            out = os.path.join(self.run_dir, "e2", t["config"], f"rep{t['rep']}")
            self.task(f"e2/{t['config']}/rep{t['rep']}",
                      lambda t=t, out=out: self.run_failure(t["config"], t["rep"], out, self.j), out)

    def stage_e4(self, plan):
        for t in plan["e4"]:
            out = os.path.join(self.run_dir, "e4", t["config"], t["size"], f"rep{t['rep']}")
            self.task(f"e4/{t['config']}/{t['size']}/rep{t['rep']}",
                      lambda t=t, out=out: self.run_concurrency(t["config"], t["size"], t["rep"], out, self.j), out)

    def stage_healing(self, plan):
        for t in plan["healing"]:
            out = os.path.join(self.run_dir, "healing", t["config"], f"rep{t['rep']}")
            self.task(f"healing/{t['config']}/rep{t['rep']}",
                      lambda t=t, out=out: self.run_healing(t["config"], t["rep"], out, self.j), out)

    def stage_repeat(self, plan):
        for t in plan.get("repeat", []):              # a plan made before this stage existed has none
            out = os.path.join(self.run_dir, "repeat", t["config"], f"rep{t['rep']}")
            self.task(f"repeat/{t['config']}/rep{t['rep']}",
                      lambda t=t, out=out: self.run_repeat(t["config"], t["rep"], out, self.j), out)

    def stage_summaries(self):
        out = os.path.join(self.run_dir, "summaries")
        os.makedirs(out, exist_ok=True)
        n = resources.summarize_tree(self.run_dir)
        self.log(f"  resources.csv written for {n} runs")
        e1 = os.path.join(self.run_dir, "e1")
        if os.path.isdir(e1):
            r = subprocess.run([sys.executable, "-m", "bench.aggregate", e1], cwd=ROOT, capture_output=True, text=True)
            open(os.path.join(out, "aggregate_e1.log"), "w").write(r.stdout + r.stderr)
            for f in ("summary.csv", "table_x.tex", "numbers.tex"):
                if os.path.exists(os.path.join(e1, f)):
                    shutil.copy(os.path.join(e1, f), os.path.join(out, f"e1_{f}"))
        self._concat(os.path.join(self.run_dir, "e2"), "failure_summary.csv", os.path.join(out, "e2_failure_summary.csv"))
        self._concat(os.path.join(self.run_dir, "healing"), "healing.json", os.path.join(out, "healing_summary.csv"))
        self._concat(os.path.join(self.run_dir, "repeat"), "repeat.json", os.path.join(out, "repeat_summary.csv"))
        rows = []
        for dirpath, _d, files in os.walk(os.path.join(self.run_dir, "e4")):
            for fn in sorted(files):
                if fn.startswith("read_c") and fn.endswith(".csv"):
                    with open(os.path.join(dirpath, fn)) as f:
                        rr = list(csv.DictReader(f))
                    s = summarize([float(r["ms"]) for r in rr if r["ok"] == "True"])
                    rel = os.path.relpath(dirpath, self.run_dir).split(os.sep)
                    rows.append([rel[1], rel[2], rel[3], fn[6:-4], s["n"], sum(r["ok"] != "True" for r in rr),
                                 s["mean"], s["p50"], s["p95"], s["p99"]])
        write_csv(os.path.join(out, "e4_summary.csv"),
                  ["config", "size", "rep", "concurrency", "reads_ok", "failed", "mean_ms", "p50_ms", "p95_ms", "p99_ms"],
                  rows)

    def _concat(self, root, name, out_path):
        rows, header = [], None
        if not os.path.isdir(root):
            return
        for dirpath, _d, files in sorted(os.walk(root)):
            if name not in files or ".interrupted-" in dirpath or ".failed-" in dirpath:
                continue
            rel = os.path.relpath(dirpath, root).split(os.sep)
            p = os.path.join(dirpath, name)
            if name.endswith(".json"):
                with open(p) as f:
                    recs = [json.load(f)]
            else:
                with open(p) as f:
                    recs = list(csv.DictReader(f))
            for r in recs:
                r = {"config": rel[0], "rep": rel[-1], **r}
                header = header or list(r)
                rows.append(r)
        if rows:
            with open(out_path, "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=header, extrasaction="ignore")
                w.writeheader()
                w.writerows(rows)

    def stage_collect(self):
        info = {"run_id": self.run_id, "collected": datetime.datetime.now().isoformat(timespec="seconds")}
        for key, cmd in (("git_commit", ["git", "rev-parse", "HEAD"]), ("git_branch", ["git", "branch", "--show-current"]),
                         ("git_uncommitted", ["git", "status", "--porcelain"])):
            r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
            info[key] = r.stdout.strip()
        info["done"] = len(self.state["done"])
        info["failed"] = sorted(self.state["failed"])
        with open(os.path.join(self.run_dir, "collect.json"), "w") as f:
            json.dump(info, f, indent=1)
        for src in (self.hosts.path, os.path.join(ROOT, "journal.json"), os.path.join(ROOT, "configs.json")):
            shutil.copy(src, os.path.join(self.run_dir, "used_" + os.path.basename(src)))
        zpath = self.run_dir + ".zip"
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
            for dirpath, _d, files in os.walk(self.run_dir):
                for fn in files:
                    p = os.path.join(dirpath, fn)
                    z.write(p, os.path.relpath(p, os.path.dirname(self.run_dir)))
        with open(zpath, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()
        open(zpath + ".sha256", "w").write(f"{digest}  {os.path.basename(zpath)}\n")
        self.log(f"  results packed: {zpath} ({os.path.getsize(zpath) / 1e6:.1f} MB)")

    # -- main ----------------------------------------------------------------------------------------
    def run(self):
        stages = self.args.stages or STAGES
        self.log(f"run {self.run_id}  ({'quick' if self.args.quick else 'full'} campaign, results in {self.run_dir})")
        plan = self.make_plan()
        self.stage_preflight()                         # always: the machines may have changed since last time
        for st in stages:
            if st == "preflight":
                continue
            if st in ("smoke", "sampler_check"):
                getattr(self, f"stage_{st}")()
            elif st in ("e1", "e2", "e4", "healing", "repeat"):
                getattr(self, f"stage_{st}")(plan)
            elif st == "collect":
                self.stage_collect()                   # always: packs whatever exists, also after a resume
            else:
                self.task(st, getattr(self, f"stage_{st}"), fatal=st in ("install", "dataset"))
        failed = sorted(self.state["failed"])
        self.log(f"finished: {len(self.state['done'])} tasks done, {len(failed)} failed")
        for f in failed:
            self.log(f"  failed: {f}: {self.state['failed'][f]['error']}")
        return 1 if failed else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hosts", default=os.path.join(ROOT, "hosts.yaml"))
    ap.add_argument("--run-id", help="continue this run (default: start a new one)")
    ap.add_argument("--quick", action="store_true", help="short version of every experiment")
    ap.add_argument("--stages", nargs="+", choices=STAGES, help="run only these stages (preflight always runs)")
    ap.add_argument("--retry-failed", action="store_true", help="try failed tasks again (old files are kept)")
    ap.add_argument("--results-root", help="folder for the run folders (default: results/)")
    ap.add_argument("--no-sudo", action="store_true", help="servers have no passwordless sudo: skip the cold read "
                                                           "and the network failure method")
    args = ap.parse_args()
    camp = Campaign(args)
    try:
        sys.exit(camp.run())
    except AbortCampaign as e:
        camp.log(f"STOPPED: {e}")
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as e:                   # a bug or an unexpected situation: stop, keep everything
        camp.incident(f"unexpected error: {type(e).__name__}: {e}\n{traceback.format_exc()}")
        camp.log("STOPPED by an unexpected error (details in incidents.log). Send the console log and incidents.log.")
        sys.exit(3)


if __name__ == "__main__":
    main()
