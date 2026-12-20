"""Real-container check of the Docker runtime on ONE computer (not part of the unit tests; needs Docker).

Starts one MinIO container with exactly the command that RemoteCluster builds for the servers, then tests:
start, readiness, write and read an object, the pid file, stop (TERM) and restart with the data kept, kill and
restore, log keeping, and wipe without root. Host networking does not exist on Docker Desktop (macOS/Windows), so
here the port is published instead (a test hook); on the Linux servers the real command uses `--network host`.

Run: python tests/docker_runtime_smoke.py
"""
import getpass
import os
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from bench import hosts as hostsmod  # noqa: E402
from bench.cluster import RemoteCluster  # noqa: E402
from bench.common import load_settings, make_client  # noqa: E402

PORT = 19000
NAME = "mb-minio-smoke"


class LocalTransport:
    """Runs the server commands on this computer instead of over SSH."""
    kind = "ssh"

    def run(self, server, cmd, timeout=120, check=True):
        out = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        if check and out.returncode != 0:
            raise RuntimeError(f"command failed ({out.returncode}): {cmd[:200]}\n{out.stderr}{out.stdout}")
        return out

    def get(self, server, remote, local, timeout=600, check=True):
        shutil.copy(remote, local)

    def netdrop(self, *a, **k):
        raise NotImplementedError

    def kill_stray(self, server):
        pass


def container_exists():
    return subprocess.run(["docker", "inspect", NAME], capture_output=True).returncode == 0


def check(cond, what):
    print(("  ok    " if cond else "  FAIL  ") + what, flush=True)
    if not cond:
        raise SystemExit(f"FAILED: {what}")


def main():
    settings = load_settings()
    base = tempfile.mkdtemp(prefix="mbsmoke-", dir="/tmp")
    drive = os.path.join(base, "disk1")
    wd = os.path.join(base, "wd")
    os.makedirs(drive)
    os.makedirs(wd)
    hosts = hostsmod.Hosts(
        transport="ssh", user=getpass.getuser(), ssh_key="", ssh_port=22, workdir=wd, minio_port=9000,
        console_port=9001, minio_bin=f"{wd}/bin/minio", runtime="docker", docker_image=settings["image"],
        container_name=NAME,
        servers=[hostsmod.Server(name="node1", address="127.0.0.1", drives=[drive],
                                 client_url=f"http://localhost:{PORT}")])
    cfg = {"type": "replication", "nodes": 1, "drives": 1}
    c = RemoteCluster("smoke", cfg, settings, hosts, LocalTransport(), log=print)
    c.net_args = f"-p {PORT}:9000"                       # test hook (no host networking on Docker Desktop)
    s = c.nodes[0]
    data = s.data_dirs(1)[0]
    try:
        print("1. start and wait for readiness")
        c.teardown()
        c.start()
        print(f"   ready after {c.wait_ready(timeout=120):.1f} s")
        check(container_exists(), "container exists")
        pid = open(os.path.join(wd, "minio.pid")).read().strip()
        check(pid.isdigit() and int(pid) > 0, f"minio.pid holds a process id ({pid})")

        print("2. write and read an object")
        cli = make_client(hosts.server_url(s), settings["user"], settings["password"])
        cli.create_bucket(Bucket=settings["bucket"])
        cli.put_object(Bucket=settings["bucket"], Key="a/obj1", Body=b"hello" * 1000)
        body = cli.get_object(Bucket=settings["bucket"], Key="a/obj1")["Body"].read()
        check(body == b"hello" * 1000, "object read back")
        check(os.path.isdir(data) and os.listdir(data), "files appear on the host data directory")
        owner = os.stat(os.path.join(data, settings["bucket"])).st_uid
        check(owner == os.getuid(), f"data files are owned by the login user (uid {owner})")

        print("3. stop (TERM), restart: the data stays")
        c.stop_node(s, sig="TERM", wait_sec=30)
        check(not container_exists(), "container gone after stop")
        check(not os.path.exists(os.path.join(wd, "minio.pid")), "pid file removed")
        log = open(os.path.join(wd, "logs", "minio.log")).read()
        check(len(log.strip()) > 0, "log of the stopped container was kept")
        c.start_node(s)
        c.wait_ready(timeout=120)
        cli = make_client(hosts.server_url(s), settings["user"], settings["password"])
        body = cli.get_object(Bucket=settings["bucket"], Key="a/obj1")["Body"].read()
        check(body == b"hello" * 1000, "object still there after restart")

        print("4. kill, restore")
        t0 = time.time()
        c.fail(s, "kill")
        check(not container_exists(), f"container gone after kill ({time.time() - t0:.1f} s)")
        c.restore(s, "kill")
        c.wait_ready(timeout=120)
        check(container_exists(), "container back after restore")

        print("5. logs")
        dest = os.path.join(base, "logs_out")
        c.fetch_logs(dest)
        got = open(os.path.join(dest, "node1", "minio.log")).read()
        check(len(got.strip()) > 0, "log fetched (old and running containers)")

        print("6. teardown wipes without root")
        c.teardown()
        check(not container_exists(), "container removed")
        check(os.path.isdir(data) and os.listdir(data) == [], "data directory is empty again")
    finally:
        subprocess.run(["docker", "rm", "-f", NAME], capture_output=True)
        shutil.rmtree(base, ignore_errors=True)
    print("ALL CHECKS PASSED")


if __name__ == "__main__":
    main()
