"""Start, stop, break and wipe a MinIO cluster on separate machines, and collect what happened.

One RemoteCluster object handles one configuration (for example EC 4+2 on 3 servers x 2 drives).

Two runtimes, chosen by `minio_runtime` in hosts.yaml:
  native  MinIO runs directly on each server, started with nohup; its process id is kept in <workdir>/minio.pid.
  docker  MinIO runs in a container named hosts.container_name on each server: host networking (no Docker network
          layer in the measurements), the data directories mounted at the same paths, the container running as the
          login user (so files can be wiped without root). minio.pid holds the host process id of MinIO, so the
          resource sampler follows the same process in both runtimes.
The benchmark only ever deletes <drive>/minio-bench-data on each drive.
"""
import json
import os
import shlex
import subprocess
import time

from . import layout
from .common import make_client
from .hosts import plan_nodes
from .remote import NotSupported

q = shlex.quote


class RemoteCluster:
    def __init__(self, name, cfg, settings, hosts, transport, log=print):
        self.name, self.cfg, self.settings = name, cfg, settings
        self.hosts, self.t, self.log = hosts, transport, log
        planned, why = plan_nodes(cfg, hosts)
        if planned is None:
            raise ValueError(f"{name}: {why}")
        self.nodes, self.per_node = planned
        self.wd = hosts.workdir
        self.dropped = set()                     # servers whose network is currently blocked
        self.docker = hosts.runtime == "docker"
        self.cname = hosts.container_name
        self.net_args = "--network host"         # test hook: Docker Desktop (macOS) has no real host networking

    # -- addresses ----------------------------------------------------------------
    def urls(self, nodes=None):
        return [self.hosts.server_url(s) for s in (nodes or self.nodes)]

    def _server_args(self):
        if self.cfg["type"] == "ec":
            port = self.hosts.minio_port
            return " ".join(f"http://{s.address}:{port}{d}" for s in self.nodes for d in s.data_dirs(self.per_node))
        return None                              # replication: every server is a standalone single-drive server

    # -- life cycle ---------------------------------------------------------------
    def docker_run_cmd(self, s):
        """Shell command that starts MinIO in a container on server s and writes its host process id."""
        env = [f"-e MINIO_ROOT_USER={q(self.settings['user'])}", f"-e MINIO_ROOT_PASSWORD={q(self.settings['password'])}",
               "-e HOME=/tmp"]
        if self.cfg["type"] == "ec":
            env.append(f"-e MINIO_STORAGE_CLASS_STANDARD=EC:{self.cfg['m']}")
            args = self._server_args()
        else:
            args = s.data_dirs(1)[0]
        dirs = s.data_dirs(self.per_node)
        vols = " ".join(f"-v {q(d)}:{q(d)}" for d in dirs)
        c = q(self.cname)
        return (f"mkdir -p {' '.join(dirs)} {self.wd}/logs && cd {self.wd} || exit 1; "
                f"docker rm -f {c} > /dev/null 2>&1; "
                f"docker run -d --name {c} {self.net_args} --restart no --user \"$(id -u):$(id -g)\" "
                f"--entrypoint minio {' '.join(env)} {vols} {q(self.hosts.docker_image)} server "
                f"--address :{self.hosts.minio_port} --console-address :{self.hosts.console_port} {args} > /dev/null "
                f"&& docker inspect -f '{{{{.State.Pid}}}}' {c} > {self.wd}/minio.pid")

    def start_node(self, s):
        if self.docker:
            self.t.run(s, self.docker_run_cmd(s), timeout=300)
            return
        env = [f"MINIO_ROOT_USER={q(self.settings['user'])}", f"MINIO_ROOT_PASSWORD={q(self.settings['password'])}"]
        if self.cfg["type"] == "ec":
            env.append(f"MINIO_STORAGE_CLASS_STANDARD=EC:{self.cfg['m']}")
            args = self._server_args()
        else:
            args = s.data_dirs(1)[0]
        dirs = " ".join(s.data_dirs(self.per_node))
        # `&` must apply to MinIO alone, so that $! is MinIO's process id and not that of a wrapper shell
        cmd = (f"mkdir -p {dirs} {self.wd}/logs && cd {self.wd} || exit 1; "
               f"{' '.join(env)} nohup {self.hosts.minio_bin} server --address :{self.hosts.minio_port} "
               f"--console-address :{self.hosts.console_port} {args} >> {self.wd}/logs/minio.log 2>&1 < /dev/null & "
               f"echo $! > {self.wd}/minio.pid")
        self.t.run(s, cmd)

    def start(self):
        for s in self.nodes:
            self.start_node(s)

    def docker_stop_cmd(self, sig, wait_sec):
        c = q(self.cname)
        stop = f"docker kill {c}" if sig == "KILL" else f"docker stop -t {int(wait_sec)} {c}"
        # keep the container's log before removing it, so a restart does not lose it
        return (f"if docker inspect {c} > /dev/null 2>&1; then {stop} > /dev/null 2>&1; "
                f"docker logs {c} >> {self.wd}/logs/minio.log 2>&1; docker rm -f {c} > /dev/null 2>&1; fi; "
                f"rm -f {self.wd}/minio.pid; true")

    def stop_node(self, s, sig="TERM", wait_sec=30):
        if self.docker:
            self.t.run(s, self.docker_stop_cmd(sig, wait_sec), timeout=wait_sec + 90)
            return
        cmd = (f"p=$(cat {self.wd}/minio.pid 2>/dev/null); if [ -n \"$p\" ]; then kill -{sig} $p 2>/dev/null; i=0; "
               f"while kill -0 $p 2>/dev/null && [ $i -lt {int(wait_sec * 2)} ]; do sleep 0.5; i=$((i+1)); done; "
               f"kill -0 $p 2>/dev/null && kill -9 $p 2>/dev/null; fi; rm -f {self.wd}/minio.pid; true")
        self.t.run(s, cmd, timeout=wait_sec + 60)

    def teardown(self, wipe=True):
        """Stop MinIO on every server (not only the ones this configuration uses), unblock the network, wipe."""
        for s in self.hosts.servers:
            if s.name in self.dropped:
                self.t.netdrop(s, self.hosts.minio_port, on=False)
                self.dropped.discard(s.name)
            self.stop_node(s, wait_sec=20)
            if not self.docker:                  # (host processes of a container must not be swept by pattern)
                self.t.kill_stray(s)
            if wipe:
                dirs = " ".join(s.data_dirs())
                self.t.run(s, f"rm -rf {dirs}; mkdir -p {dirs} {self.wd}/logs; : > {self.wd}/logs/minio.log",
                           timeout=600)

    # -- the MinIO client (mc) ------------------------------------------------------------
    def mc_command(self, args, node=None):
        """Command and environment to run `mc <args>` against this cluster through `node` (default: the first).

        Real machines: the mc on the client (tools/bin/mc). Dry run: the mc inside the node's container, which
        reaches the cluster on the Docker network."""
        return mc_command(self.hosts, node or self.nodes[0], self.settings, args)

    def mc_info(self, node=None):
        cmd, env = self.mc_command(["admin", "info", "--json", "bench"], node)
        out = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=60)
        if out.returncode != 0:
            raise RuntimeError(f"mc admin info failed: {(out.stderr or out.stdout).strip()[-300:]}")
        return layout._parse_json_output(out.stdout)

    # -- readiness and layout ---------------------------------------------------------
    def wait_ready(self, timeout=300):
        """Seconds until every drive is online (EC) or every server answers (replication)."""
        t0, last = time.time(), None
        while time.time() - t0 < timeout:
            try:
                if self.cfg["type"] == "ec":
                    info = layout.read_layout(self.mc_info())
                    if info["online_drives"] == self.cfg["drives"] and info["drives_per_set"]:
                        return time.time() - t0
                    last = info
                else:
                    for u in self.urls():
                        make_client(u, self.settings["user"], self.settings["password"]).list_buckets()
                    return time.time() - t0
            except Exception as e:                    # not up yet
                last = str(e)[:300]
            time.sleep(2)
        raise TimeoutError(f"{self.name}: cluster not ready after {timeout} s: {last}")

    def check_layout(self, out_dir):
        if self.cfg["type"] != "ec":
            return {}
        raw = self.mc_info()
        info = layout.read_layout(raw)
        with open(os.path.join(out_dir, "layout.json"), "w") as f:
            json.dump({"layout": info, "raw": raw, "servers": [s.name for s in self.nodes],
                       "drives_per_server": self.per_node}, f, indent=1)
        problems = layout.check_layout(self.cfg, info)
        if problems:
            raise RuntimeError(f"{self.name}: layout does not match the configuration: {'; '.join(problems)}")
        return info

    # -- measurements on the servers ----------------------------------------------------
    def file_sizes(self, s, paths):
        """(bytes, path) of every regular file under `paths` on server s.

        Folder entries are not counted (ext4 reports 4096 bytes for each), so the overhead is measured as in the
        conference runs (bench/layout.py dir_bytes). Needs only sh and du, which the dry run containers have.
        """
        cmd = (f"out=$(du -ab {paths}) || exit 1; printf '%s\\n' \"$out\" | "
               "while read -r size file; do if [ -f \"$file\" ]; then echo \"$size $file\"; fi; done")
        out = self.t.run(s, cmd, timeout=300)
        pairs = (line.split(None, 1) for line in out.stdout.splitlines() if line.strip())
        return [(int(size), path) for size, path in pairs]

    def data_bytes(self):
        """Bytes of all files under the data directories this configuration uses, summed over the servers."""
        return sum(size for s in self.nodes
                   for size, _ in self.file_sizes(s, " ".join(s.data_dirs(self.per_node))))

    def count_objects(self, s, drive_index, prefix):
        """Objects that have their metadata (xl.meta) on one drive, counted with a shell glob (no find needed)."""
        d = s.data_dirs()[drive_index]
        pattern = f"{d}/{self.settings['bucket']}/{prefix.rstrip('/')}/*/xl.meta"
        out = self.t.run(s, f"set -- {pattern}; if [ -e \"$1\" ]; then echo $#; else echo 0; fi", timeout=120)
        return int(out.stdout.strip() or 0)

    def object_bytes(self, prefix):
        """(server, drive index, object, bytes of its files) on the drives this configuration uses."""
        rows = []
        for s in self.nodes:
            for i, d in enumerate(s.data_dirs(self.per_node)):
                base = f"{d}/{self.settings['bucket']}/{prefix.rstrip('/')}"
                totals = {}
                for size, path in self.file_sizes(s, base):
                    name = path[len(base) + 1:].split("/")[0]
                    totals[name] = totals.get(name, 0) + size
                rows.extend((s.name, i, name, totals[name]) for name in sorted(totals))
        return rows

    def drop_caches(self):
        """Drop the page cache on every server of this configuration. Returns False if not possible."""
        try:
            for s in self.nodes:
                self.t.drop_caches(s)
            return True
        except NotSupported as e:
            self.log(f"  note: {e}")
            return False

    # -- failures -----------------------------------------------------------------------
    def fail(self, s, method):
        if method == "stop":
            self.stop_node(s, sig="TERM", wait_sec=30)
        elif method == "kill":
            self.stop_node(s, sig="KILL", wait_sec=5)
        elif method == "netdrop":
            self.t.netdrop(s, self.hosts.minio_port, on=True)
            self.dropped.add(s.name)
        else:
            raise ValueError(f"unknown failure method {method!r}")

    def restore(self, s, method):
        if method in ("stop", "kill"):
            self.start_node(s)
        else:
            self.t.netdrop(s, self.hosts.minio_port, on=False)
            self.dropped.discard(s.name)

    # -- resource sampling and logs --------------------------------------------------------
    def start_samplers(self, tag, interval):
        for s in self.hosts.servers:
            self.t.run(s, f"mkdir -p {self.wd}/samples || exit 1; nohup sh {self.wd}/sampler.sh {interval} "
                          f"{self.wd}/samples/{tag}.csv {self.wd}/minio.pid > /dev/null 2>&1 < /dev/null & "
                          f"echo $! > {self.wd}/sampler.pid")

    def stop_samplers(self, tag, dest):
        for s in self.hosts.servers:
            self.t.run(s, f"p=$(cat {self.wd}/sampler.pid 2>/dev/null); [ -n \"$p\" ] && kill $p 2>/dev/null; "
                          f"rm -f {self.wd}/sampler.pid; true", check=False)
            os.makedirs(os.path.join(dest, s.name), exist_ok=True)
            self.t.get(s, f"{self.wd}/samples/{tag}.csv", os.path.join(dest, s.name, "resources.csv"), check=False)
            self.t.run(s, f"rm -f {self.wd}/samples/{tag}.csv", check=False)

    def fetch_logs(self, dest):
        for s in self.nodes:
            os.makedirs(os.path.join(dest, s.name), exist_ok=True)
            remote = f"{self.wd}/logs/minio.log"
            if self.docker:                      # earlier containers' logs are in minio.log; add the running one
                c = q(self.cname)
                self.t.run(s, f"{{ cat {self.wd}/logs/minio.log 2>/dev/null; docker logs {c} 2>&1; }} "
                              f"> {self.wd}/logs/all.log; true", check=False, timeout=120)
                remote = f"{self.wd}/logs/all.log"
            self.t.get(s, remote, os.path.join(dest, s.name, "minio.log"), check=False)


class LocalSampler:
    """Resource sampler on the client machine itself (Linux only; skipped elsewhere, for example in a dry run
    on macOS)."""

    def __init__(self, script, interval, out_csv, log=print):
        self.proc = None
        if not os.path.exists("/proc/stat"):
            log("  note: client resources not sampled (no /proc on this machine)")
            return
        os.makedirs(os.path.dirname(out_csv), exist_ok=True)
        self.proc = subprocess.Popen(["sh", script, str(interval), out_csv, ""], stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)

    def stop(self):
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


class Tracer:
    """`mc admin trace` of an EC cluster into a file while a failure test runs (best effort: a missing or
    older mc only loses the trace, not the test)."""

    def __init__(self, cluster, out_path, log=print):
        self.proc, self.f = None, open(out_path, "w")
        for extra in (["--all"], []):
            cmd, env = cluster.mc_command(["admin", "trace", "--json", *extra, "bench"])
            p = subprocess.Popen(cmd, stdout=self.f, stderr=subprocess.STDOUT, env=env)
            time.sleep(1.5)
            if p.poll() is None:
                self.proc = p
                return
        log("  note: mc admin trace did not start; continuing without a trace")

    def stop(self):
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.f:
            self.f.close()


def mc_command(hosts, node, settings, args):
    cred = f"{settings['user']}:{settings['password']}"
    if hosts.transport == "docker":
        alias = f"MC_HOST_bench=http://{cred}@{node.address}:{hosts.minio_port}"
        return ["docker", "exec", "-e", alias, node.container or node.name, "mc", *args], dict(os.environ)
    host = hosts.server_url(node).replace("http://", "")
    return ["mc", *args], dict(os.environ, MC_HOST_bench=f"http://{cred}@{host}")


def mc_version(hosts, transport):
    """Version line of the mc that the campaign will use, or None if it does not run."""
    cmd, env = mc_command(hosts, hosts.servers[0], {"user": "x", "password": "x"}, ["--version"])
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip().splitlines()[0] if out.returncode == 0 and out.stdout.strip() else None
