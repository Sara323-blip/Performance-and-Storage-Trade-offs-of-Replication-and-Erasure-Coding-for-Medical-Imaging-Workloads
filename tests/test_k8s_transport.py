"""Unit tests for the Kubernetes transport (transport: k8s): the kubectl command lines and the checks of the
hosts file. No cluster needed.

Run: python -m unittest discover -s tests -v
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from bench import hosts as hostsmod  # noqa: E402
from bench import remote  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")


def write(tmp, text):
    p = os.path.join(tmp, "hosts.yaml")
    with open(p, "w") as f:
        f.write(text)
    return p


BASE = """transport: k8s
namespace: minio-bench
workdir: /var/minio-bench
minio_bin: /usr/local/bin/minio
servers:
  - {name: node1, address: mb-node1, drives: [/data1, /data2]}
  - {name: node2, address: mb-node2, drives: [/data1, /data2]}
  - {name: node3, address: mb-node3, drives: [/data1, /data2]}
"""


class Done:
    def __init__(self, stdout="", returncode=0, stderr=""):
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr


class K8sHostsTest(unittest.TestCase):
    def test_loads_without_user(self):
        with tempfile.TemporaryDirectory() as tmp:
            h = hostsmod.load_hosts(write(tmp, BASE))
        self.assertEqual(h.transport, "k8s")
        self.assertEqual(h.namespace, "minio-bench")
        self.assertEqual(h.server_url(h.servers[0]), "http://mb-node1:9000")

    def test_namespace_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                hostsmod.load_hosts(write(tmp, BASE.replace("namespace: minio-bench\n", "")))

    def test_docker_runtime_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                hostsmod.load_hosts(write(tmp, BASE + "minio_runtime: docker\n"))

    def test_shipped_hosts_file_loads(self):
        h = hostsmod.load_hosts(os.path.join(ROOT, "k8s", "hosts.k8s.yaml"))
        self.assertEqual(len(h.servers), 7)
        self.assertEqual(h.transport, "k8s")


class K8sTransportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.h = hostsmod.load_hosts(write(self.tmp.name, BASE))
        self.t = remote.make_transport(self.h)
        self.s = self.h.servers[0]
        self.calls = []
        self.rc = 0

        def fake(cmd, timeout, check, what):
            self.calls.append(cmd)
            if cmd[3:5] == ["get", "pods"]:
                return Done("mb-node1-abc\n")
            return Done("ok", self.rc)
        p = mock.patch.object(remote, "_run", side_effect=fake)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_kind(self):
        self.assertIsInstance(self.t, remote.K8sTransport)
        self.assertEqual(self.t.kind, "k8s")

    def test_run_uses_kubectl_exec(self):
        self.t.run(self.s, "echo hi")
        self.assertEqual(self.calls[0][:5], ["kubectl", "-n", "minio-bench", "get", "pods"])
        self.assertIn("mb-server=node1", self.calls[0])
        self.assertEqual(self.calls[1], ["kubectl", "-n", "minio-bench", "exec", "mb-node1-abc", "-c", "server",
                                         "--", "sh", "-c", "echo hi"])

    def test_pod_name_cached(self):
        self.t.run(self.s, "a")
        self.t.run(self.s, "b")
        self.assertEqual(sum(1 for c in self.calls if c[3:5] == ["get", "pods"]), 1)

    def test_put_and_get_use_kubectl_cp(self):
        self.t.put(self.s, "/tmp/x.sh", "/var/minio-bench/x.sh")
        self.t.get(self.s, "/var/minio-bench/a.csv", "/tmp/a.csv")
        cps = [c for c in self.calls if c[3] == "cp"]
        self.assertEqual(cps[0][-2:], ["/tmp/x.sh", "mb-node1-abc:/var/minio-bench/x.sh"])
        self.assertEqual(cps[1][-2:], ["mb-node1-abc:/var/minio-bench/a.csv", "/tmp/a.csv"])

    def test_netdrop_without_sudo(self):
        self.t.netdrop(self.s, 9000, on=True)
        self.t.netdrop(self.s, 9000, on=False)
        cmds = [c[-1] for c in self.calls if c[3] == "exec"]
        self.assertEqual(cmds[0], "iptables -I INPUT -p tcp --dport 9000 -j DROP")
        self.assertIn("iptables -D INPUT -p tcp --dport 9000 -j DROP", cmds[1])
        self.assertNotIn("sudo", " ".join(cmds))

    def test_drop_caches_not_supported(self):
        self.rc = 1
        with self.assertRaises(remote.NotSupported):
            self.t.drop_caches(self.s)
        self.assertFalse(self.t.can_sudo(self.s))

    def test_drop_caches_privileged(self):
        self.t.drop_caches(self.s)
        cmds = [c[-1] for c in self.calls if c[3] == "exec"]
        self.assertEqual(cmds[0], "sync && echo 3 > /proc/sys/vm/drop_caches")
        self.assertNotIn("sudo", cmds[0])


if __name__ == "__main__":
    unittest.main()
