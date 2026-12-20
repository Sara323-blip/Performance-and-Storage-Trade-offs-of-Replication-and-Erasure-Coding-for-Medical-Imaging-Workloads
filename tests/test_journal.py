"""Unit tests for the journal campaign parts that need no machines: hosts file, plan, resume rules,
resource summaries, detailed reads.

Run: python -m unittest discover -s tests -v
"""
import csv
import json
import os
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from bench import hosts as hostsmod, resources  # noqa: E402
from bench.common import Store, load_settings  # noqa: E402
from bench.journal import Campaign, merge  # noqa: E402

SETTINGS = {"bucket": "b", "user": "u", "password": "p"}


def write_hosts(tmp, n=7, drives=2, extra=""):
    lines = ["transport: ssh", "user: bench", "client: {address: 10.0.0.100}", "servers:"]
    for i in range(1, n + 1):
        ds = ", ".join(f"/mnt/disk{k}" for k in range(1, drives + 1))
        lines.append(f"  - {{name: node{i}, address: 10.0.0.{i}, drives: [{ds}]}}")
    p = os.path.join(tmp, "hosts.yaml")
    with open(p, "w") as f:
        f.write("\n".join(lines) + "\n" + extra)
    return p


class HostsFile(unittest.TestCase):
    def test_load_and_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            h = hostsmod.load_hosts(write_hosts(tmp))
            settings = load_settings()
            (nodes, per), _ = hostsmod.plan_nodes(settings["configs"]["ec10-6+4"], h)
            self.assertEqual((len(nodes), per), (5, 2))
            (nodes, per), _ = hostsmod.plan_nodes(settings["configs"]["ec-5+2"], h)
            self.assertEqual((len(nodes), per), (7, 1))
            self.assertEqual(h.servers[0].data_dirs(), ["/mnt/disk1/minio-bench-data", "/mnt/disk2/minio-bench-data"])

    def test_too_few_servers_skips_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            h = hostsmod.load_hosts(write_hosts(tmp, n=5))
            planned, why = hostsmod.plan_nodes(load_settings()["configs"]["ec-5+2"], h)
            self.assertIsNone(planned)
            self.assertIn("7 servers", why)

    def test_one_drive_servers_cannot_run_two_drive_layouts(self):
        with tempfile.TemporaryDirectory() as tmp:
            h = hostsmod.load_hosts(write_hosts(tmp, drives=1))
            planned, why = hostsmod.plan_nodes(load_settings()["configs"]["ec-4+2"], h)
            self.assertIsNone(planned)

    def test_dangerous_drive_paths_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad in ("/", "/home", "relative/path", "/mnt/disk 1", "/mnt/$(rm)"):
                p = os.path.join(tmp, "h.yaml")
                with open(p, "w") as f:
                    f.write("user: b\nservers:\n" + "".join(
                        f"  - {{name: n{i}, address: 10.0.0.{i}, drives: ['{bad}']}}\n" for i in range(1, 4)))
                with self.assertRaises(ValueError, msg=bad):
                    hostsmod.load_hosts(p)

    def test_client_must_not_be_a_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = write_hosts(tmp).replace("hosts.yaml", "hosts.yaml")
            with open(p) as f:
                s = f.read().replace("10.0.0.100", "10.0.0.3")
            with open(p, "w") as f:
                f.write(s)
            with self.assertRaises(ValueError):
                hostsmod.load_hosts(p)


class Plan(unittest.TestCase):
    def make(self, tmp, n=7, quick=False):
        args = types.SimpleNamespace(hosts=write_hosts(tmp, n=n), run_id="t", quick=quick, retry_failed=False,
                                     no_sudo=False, stages=None, results_root=tmp)
        c = Campaign(args)
        c.run_dir = tmp
        c.state_path = os.path.join(tmp, "state.json")
        c.state = {"done": {}, "failed": {}, "started": {}}
        return c

    def test_rounds_contain_every_config_once_and_order_is_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            c = self.make(tmp)
            plan = c.make_plan()
            rounds = {}
            for t in plan["e1"]:
                rounds.setdefault(t["rep"], []).append(t["config"])
            self.assertEqual(len(rounds), 5)
            for order in rounds.values():
                self.assertEqual(sorted(order), sorted(c.j["configs"]))
            self.assertGreater(len({tuple(o) for o in rounds.values()}), 1)     # orders differ between rounds
            again = c.make_plan()                                                # read back, not redrawn
            self.assertEqual(plan, again)

    def test_skipped_configs_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = self.make(tmp, n=5).make_plan()
            self.assertIn("ec-5+2", plan["skipped_configs"])
            self.assertNotIn("ec-5+2", plan["configs"])

    def test_failed_task_not_retried_and_interrupted_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            c = self.make(tmp)
            calls = []

            def boom():
                calls.append(1)
                raise RuntimeError("x")
            out = os.path.join(tmp, "e1", "a")
            os.makedirs(out)
            self.assertFalse(c.task("t1", boom, out))
            self.assertFalse(c.task("t1", boom, out))
            self.assertEqual(len(calls), 1)                   # not repeated
            c.state["started"]["t2"] = "earlier"              # simulate an interrupted task
            out2 = os.path.join(tmp, "e1", "b")
            os.makedirs(out2)
            self.assertTrue(c.task("t2", lambda: None, out2))
            self.assertTrue(os.path.isdir(out2 + ".interrupted-1"))
            self.assertTrue(c.task("t2", lambda: calls.append(2), out2))
            self.assertNotIn(2, calls)                         # done tasks are skipped

    def test_quick_merge_replaces_lists_and_datasets(self):
        base = {"datasets": {"a": 1, "b": 2}, "e2": {"reads": 30, "methods": ["x", "y"]}}
        out = merge(base, {"datasets": {"a": 9}, "e2": {"methods": ["z"]}})
        self.assertEqual(out["datasets"], {"a": 9})
        self.assertEqual(out["e2"], {"reads": 30, "methods": ["z"]})


class Resources(unittest.TestCase):
    def test_phase_usage(self):
        cols = ["ts", "cpu_user", "cpu_nice", "cpu_system", "cpu_idle", "cpu_iowait", "cpu_irq", "cpu_softirq",
                "cpu_steal", "mem_total_kb", "mem_available_kb", "net_rx_bytes", "net_tx_bytes", "disk_read_sectors",
                "disk_write_sectors", "minio_utime", "minio_stime", "minio_rss_pages"]
        with tempfile.TemporaryDirectory() as tmp:
            d = os.path.join(tmp, "hosts", "node1")
            os.makedirs(d)
            with open(os.path.join(d, "resources.csv"), "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(cols)
                for k in range(11):          # 10 s; each second: 50 busy jiffies of 100, 1 MB in, 2048 sectors read
                    w.writerow([1000 + k, 50 * k, 0, 0, 50 * k, 0, 0, 0, 0, 1000000, 600000, 1_000_000 * k, 0,
                                2048 * k, 0, 100 * k, 0, 10])
            with open(os.path.join(tmp, "phases.csv"), "w") as f:
                f.write("phase,start_unix,end_unix\nread,1002,1008\n")
            self.assertEqual(resources.summarize_run(tmp), 1)
            with open(os.path.join(tmp, "resources.csv")) as f:
                r = list(csv.DictReader(f))[0]
            self.assertAlmostEqual(float(r["cpu_pct"]), 50.0)
            self.assertAlmostEqual(float(r["net_rx_mbs"]), 1.0)
            self.assertAlmostEqual(float(r["disk_read_mbs"]), 2048 * 512 / 1e6, places=3)
            self.assertAlmostEqual(float(r["minio_cpu_pct"]), 100.0)
            self.assertAlmostEqual(float(r["mem_used_mb"]), 400000 / 1024, places=2)


class DetailedReads(unittest.TestCase):
    class Client:
        def __init__(self, fail):
            self.fail = fail

        def get_object(self, Bucket, Key):
            if self.fail:
                raise ConnectionError("refused")

            class B:
                def read(self):
                    return b"x"
            return {"Body": B()}

    def test_ec_fallback_records_attempts(self):
        cfg = {"type": "ec", "nodes": 2}
        clients = {"http://a": self.Client(True), "http://b": self.Client(False)}
        st = Store(cfg, SETTINGS, client_factory=lambda ep: clients[ep], eps=list(clients))
        r = st.get_detailed("k", fallback=False)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "ConnectionError")
        st._rr = 0
        r = st.get_detailed("k", fallback=True)
        self.assertTrue(r["ok"])
        self.assertEqual(r["endpoint"], "http://b")
        self.assertEqual(len(r["attempts"].split(";")), 2)


if __name__ == "__main__":
    unittest.main()
