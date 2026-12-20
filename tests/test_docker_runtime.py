"""Unit tests for the Docker runtime (minio_runtime: docker): the commands that would run on the servers,
and the checks of hosts.yaml. No machines or Docker needed.

Run: python -m unittest discover -s tests -v
(A real container is tested separately by tests/docker_runtime_smoke.py.)
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from bench import hosts as hostsmod  # noqa: E402
from bench.cluster import RemoteCluster  # noqa: E402
from bench.common import load_settings  # noqa: E402

IMAGE = "minio/minio@sha256:abc"


class FakeTransport:
    kind = "ssh"

    def __init__(self):
        self.calls = []

    def run(self, server, cmd, timeout=120, check=True):
        self.calls.append((server.name, cmd))

        class R:
            stdout, stderr, returncode = "", "", 0
        return R()

    def get(self, server, remote, local, timeout=600, check=True):
        self.calls.append((server.name, f"GET {remote}"))


def hosts_file(tmp, runtime="docker", transport="ssh"):
    lines = [f"transport: {transport}", "user: bench", f"minio_runtime: {runtime}", "workdir: /home/bench/mb",
             "client: {address: 10.0.0.100}", "servers:"]
    for i in range(1, 8):
        lines.append(f"  - {{name: node{i}, address: 10.0.0.{i}, drives: [/mnt/disk1, /mnt/disk2]}}")
    p = os.path.join(tmp, "hosts.yaml")
    with open(p, "w") as f:
        f.write("\n".join(lines) + "\n")
    return p


class DockerRuntime(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.settings = load_settings()
        self.hosts = hostsmod.load_hosts(hosts_file(self.tmp))
        self.hosts.docker_image = IMAGE
        self.t = FakeTransport()

    def cluster(self, name):
        return RemoteCluster(name, self.settings["configs"][name], self.settings, self.hosts, self.t)

    def test_runtime_is_read_and_checked(self):
        self.assertEqual(self.hosts.runtime, "docker")
        self.assertEqual(hostsmod.load_hosts(hosts_file(self.tmp, runtime="native")).runtime, "native")
        with self.assertRaises(ValueError):
            hostsmod.load_hosts(hosts_file(self.tmp, runtime="podman"))
        with self.assertRaises(ValueError):                      # the dry run already uses containers as servers
            hostsmod.load_hosts(hosts_file(self.tmp, runtime="docker", transport="docker"))

    def test_start_ec_command(self):
        c = self.cluster("ec-4+2")
        c.start_node(c.nodes[0])
        cmd = self.t.calls[-1][1]
        self.assertIn("docker rm -f mb-minio", cmd)               # no old container left over
        self.assertIn("docker run -d --name mb-minio --network host", cmd)
        self.assertIn('--user "$(id -u):$(id -g)"', cmd)          # files owned by the login user, wipeable without root
        self.assertIn("--entrypoint minio", cmd)
        self.assertIn(IMAGE, cmd)
        self.assertIn("-e MINIO_STORAGE_CLASS_STANDARD=EC:2", cmd)
        self.assertIn("-v /mnt/disk1/minio-bench-data:/mnt/disk1/minio-bench-data", cmd)
        self.assertIn("-v /mnt/disk2/minio-bench-data:/mnt/disk2/minio-bench-data", cmd)
        # every drive of every server, in the order of the layout
        for n in (1, 2, 3):
            for d in (1, 2):
                self.assertIn(f"http://10.0.0.{n}:9000/mnt/disk{d}/minio-bench-data", cmd)
        self.assertIn("docker inspect -f '{{.State.Pid}}' mb-minio > /home/bench/mb/minio.pid", cmd)
        self.assertNotIn("nohup", cmd)

    def test_start_replication_uses_one_drive(self):
        c = self.cluster("repl-3")
        c.start_node(c.nodes[1])
        cmd = self.t.calls[-1][1]
        self.assertIn("-v /mnt/disk1/minio-bench-data:/mnt/disk1/minio-bench-data", cmd)
        self.assertNotIn("/mnt/disk2", cmd)
        self.assertNotIn("MINIO_STORAGE_CLASS_STANDARD", cmd)
        self.assertIn("server --address :9000 --console-address :9001 /mnt/disk1/minio-bench-data", cmd)

    def test_stop_and_kill(self):
        c = self.cluster("ec-4+2")
        c.stop_node(c.nodes[0], sig="TERM", wait_sec=30)
        term = self.t.calls[-1][1]
        self.assertIn("docker stop -t 30 mb-minio", term)
        self.assertIn("docker logs mb-minio >> /home/bench/mb/logs/minio.log", term)   # log kept for the restart
        self.assertIn("docker rm -f mb-minio", term)
        c.stop_node(c.nodes[0], sig="KILL", wait_sec=5)
        self.assertIn("docker kill mb-minio", self.t.calls[-1][1])

    def test_teardown_wipes_every_server_without_sweeping_processes(self):
        c = self.cluster("ec-4+2")
        c.teardown()
        cmds = [cmd for _, cmd in self.t.calls]
        self.assertEqual(sum("docker rm -f mb-minio" in x for x in cmds), 7)           # all 7 servers
        self.assertEqual(sum("rm -rf /mnt/disk1/minio-bench-data /mnt/disk2/minio-bench-data" in x for x in cmds), 7)
        self.assertFalse(any("/proc/[0-9]*" in x for x in cmds))                       # no pattern sweep

    def test_fetch_logs_joins_old_and_running_container(self):
        c = self.cluster("ec-4+2")
        tmp = tempfile.mkdtemp()
        c.fetch_logs(tmp)
        joined = [cmd for _, cmd in self.t.calls if "all.log" in cmd and "docker logs mb-minio" in cmd]
        self.assertEqual(len(joined), 3)                                               # the 3 servers of 4+2
        self.assertTrue(any(cmd.startswith("GET /home/bench/mb/logs/all.log") for _, cmd in self.t.calls))

    def test_native_runtime_is_unchanged(self):
        h = hostsmod.load_hosts(hosts_file(self.tmp, runtime="native"))
        c = RemoteCluster("ec-4+2", self.settings["configs"]["ec-4+2"], self.settings, h, self.t)
        c.start_node(c.nodes[0])
        cmd = self.t.calls[-1][1]
        self.assertIn("nohup", cmd)
        self.assertNotIn("docker", cmd)


if __name__ == "__main__":
    unittest.main()
