"""Run commands on the server machines.

SSHTransport    real machines: ssh/scp with a shared connection per server (fast repeated commands).
DockerTransport dry run on one computer: each "machine" is a Docker container; commands use docker exec.
K8sTransport    Kubernetes (k3s): each "machine" is a pod; commands use kubectl exec (see k8s/).

Both offer the same methods, so the rest of the code does not care which one is used. Things that need
root on a real machine (dropping the page cache, blocking the network with iptables) go through `sudo -n`,
so they fail at once with a clear message instead of waiting for a password. Only `iptables` and
`tee /proc/sys/vm/drop_caches` are run with sudo.
"""
import os
import shlex
import subprocess


class RemoteError(RuntimeError):
    pass


class NotSupported(RuntimeError):
    pass


def _run(cmd, timeout, check, what):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RemoteError(f"{what}: no answer after {timeout} s")
    if check and out.returncode != 0:
        raise RemoteError(f"{what}: exit {out.returncode}: {(out.stderr or out.stdout).strip()[-800:]}")
    return out


class SSHTransport:
    kind = "ssh"

    def __init__(self, hosts):
        self.hosts = hosts
        control = os.path.expanduser("~/.ssh/minio-bench-%r@%h:%p")
        self.opts = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new",
                     "-o", "ControlMaster=auto", "-o", f"ControlPath={control}", "-o", "ControlPersist=15m",
                     "-o", "ServerAliveInterval=15"]
        if hosts.ssh_key:
            self.opts += ["-i", hosts.ssh_key]

    def _target(self, server):
        return f"{self.hosts.user}@{server.address}"

    def run(self, server, cmd, timeout=120, check=True):
        return _run(["ssh", *self.opts, "-p", str(self.hosts.ssh_port), self._target(server), cmd],
                    timeout, check, f"{server.name}: {cmd[:120]}")

    def put(self, server, local, remote, timeout=600):
        return _run(["scp", "-q", *self.opts, "-P", str(self.hosts.ssh_port), "-r", local,
                     f"{self._target(server)}:{remote}"], timeout, True, f"copy {local} to {server.name}")

    def get(self, server, remote, local, timeout=600, check=True):
        return _run(["scp", "-q", *self.opts, "-P", str(self.hosts.ssh_port), "-r",
                     f"{self._target(server)}:{remote}", local], timeout, check, f"copy {remote} from {server.name}")

    # Root is needed for exactly two commands, so the sudo rule on the servers can be limited to them:
    #   <user> ALL=(root) NOPASSWD: /usr/sbin/iptables, /usr/bin/tee /proc/sys/vm/drop_caches
    def can_sudo(self, server):
        cmd = "sudo -n iptables -L INPUT -n > /dev/null && echo 1 | sudo -n tee /proc/sys/vm/drop_caches > /dev/null"
        return self.run(server, cmd, check=False, timeout=30).returncode == 0

    def drop_caches(self, server):
        self.run(server, "sync && echo 3 | sudo -n tee /proc/sys/vm/drop_caches > /dev/null", timeout=120)

    def netdrop(self, server, port, on):
        """Block (on=True) or unblock all incoming TCP traffic to the MinIO port, from clients and peers."""
        rule = f"INPUT -p tcp --dport {port} -j DROP"
        if on:
            self.run(server, f"sudo -n iptables -I {rule}")
        else:
            # remove every copy of the rule, in case a previous run was interrupted
            self.run(server, f"while sudo -n iptables -C {rule} 2>/dev/null; do sudo -n iptables -D {rule}; done")

    def kill_stray(self, server):
        port = self.hosts.minio_port
        self.run(server, stray_sweep_cmd(port), check=False, timeout=60)


def stray_sweep_cmd(port):
    """Kill any `minio server --address :PORT` left over (for example from an interrupted run).
    Pure sh over /proc, so it works without pkill. The pattern is built from variables, so the shell
    running this loop does not match itself."""
    return (f"b=minio; pat=\"$b server --address :{port}\"; for sig in TERM KILL; do "
            f"for d in /proc/[0-9]*; do p=${{d#/proc/}}; [ \"$p\" = \"$$\" ] && continue; "
            f"c=$(tr '\\000' ' ' < $d/cmdline 2>/dev/null) || continue; "
            f"case \"$c\" in *\"$pat\"*) kill -$sig $p 2>/dev/null ;; esac; done; sleep 1; done; true")


class DockerTransport:
    """Dry run: the servers are containers on one computer. Cache dropping is not possible inside a
    container; a network failure is simulated by disconnecting the container from its Docker network."""
    kind = "docker"

    def __init__(self, hosts):
        self.hosts = hosts

    def _c(self, server):
        return server.container or server.name

    def run(self, server, cmd, timeout=120, check=True):
        return _run(["docker", "exec", self._c(server), "sh", "-c", cmd], timeout, check,
                    f"{server.name}: {cmd[:120]}")

    def put(self, server, local, remote, timeout=600):
        self.run(server, f"mkdir -p {shlex.quote(os.path.dirname(remote.rstrip('/')) or '/')}")
        return _run(["docker", "cp", local, f"{self._c(server)}:{remote}"], timeout, True,
                    f"copy {local} to {server.name}")

    def get(self, server, remote, local, timeout=600, check=True):
        return _run(["docker", "cp", f"{self._c(server)}:{remote}", local], timeout, check,
                    f"copy {remote} from {server.name}")

    def can_sudo(self, server):
        return False

    def drop_caches(self, server):
        raise NotSupported("the page cache cannot be dropped from inside a container (dry run)")

    def netdrop(self, server, port, on):
        net = self.hosts.docker_network
        if on:
            _run(["docker", "network", "disconnect", net, self._c(server)], 60, True, f"disconnect {server.name}")
        else:
            out = _run(["docker", "network", "connect", "--alias", server.address, net, self._c(server)], 60,
                       False, f"connect {server.name}")
            if out.returncode != 0 and "already exists" not in (out.stderr or ""):
                raise RemoteError(f"reconnect {server.name}: {out.stderr.strip()}")

    def kill_stray(self, server):
        self.run(server, stray_sweep_cmd(self.hosts.minio_port), check=False, timeout=60)


class K8sTransport:
    """Each server is a pod with label mb-server=<name> in hosts.namespace (see k8s/manifests.yaml).

    The pod runs `sleep infinity`; MinIO is started and stopped inside it, as on a real machine. The pods have
    the NET_ADMIN capability, so iptables works in the pod's own network namespace without sudo. The page
    cache belongs to the node and cannot be dropped from an unprivileged pod."""
    kind = "k8s"

    def __init__(self, hosts):
        self.hosts = hosts
        self.ns = hosts.namespace
        self.container = hosts.k8s_container
        self._pods = {}

    def _kubectl(self, *args):
        return ["kubectl", "-n", self.ns, *args]

    def pod(self, server, refresh=False):
        if refresh or server.name not in self._pods:
            out = _run(self._kubectl("get", "pods", "-l", f"mb-server={server.name}",
                                     "--field-selector=status.phase=Running",
                                     "-o", "jsonpath={.items[*].metadata.name}"), 60, True,
                       f"find the pod of {server.name}")
            names = out.stdout.split()
            if len(names) != 1:
                raise RemoteError(f"{server.name}: expected 1 running pod with label mb-server={server.name}, "
                                  f"found {len(names)}")
            self._pods[server.name] = names[0]
        return self._pods[server.name]

    def exec_cmd(self, server, cmd, refresh=False):
        return self._kubectl("exec", self.pod(server, refresh), "-c", self.container, "--", "sh", "-c", cmd)

    def run(self, server, cmd, timeout=120, check=True):
        what = f"{server.name}: {cmd[:120]}"
        try:
            return _run(self.exec_cmd(server, cmd), timeout, check, what)
        except RemoteError as e:
            if "NotFound" not in str(e) and "not found" not in str(e):
                raise
            # the pod was replaced (for example rescheduled): find it again once
            return _run(self.exec_cmd(server, cmd, refresh=True), timeout, check, what)

    def put(self, server, local, remote, timeout=600):
        self.run(server, f"mkdir -p {shlex.quote(os.path.dirname(remote.rstrip('/')) or '/')}")
        return _run(self._kubectl("cp", "-c", self.container, local, f"{self.pod(server)}:{remote}"), timeout, True,
                    f"copy {local} to {server.name}")

    def get(self, server, remote, local, timeout=600, check=True):
        return _run(self._kubectl("cp", "-c", self.container, f"{self.pod(server)}:{remote}", local), timeout, check,
                    f"copy {remote} from {server.name}")

    def can_sudo(self, server):
        return False

    def can_netdrop(self, server):
        return self.run(server, "iptables -L INPUT -n > /dev/null", check=False, timeout=30).returncode == 0

    def can_drop_caches(self, server):
        """True in a privileged pod: there /proc/sys is writable."""
        return self.run(server, "test -w /proc/sys/vm/drop_caches", check=False, timeout=30).returncode == 0

    def drop_caches(self, server):
        # drop_caches is not namespaced: it drops the page cache of the whole node.
        r = self.run(server, "sync && echo 3 > /proc/sys/vm/drop_caches", check=False, timeout=120)
        if r.returncode != 0:
            raise NotSupported("the page cache of the node cannot be dropped from an unprivileged pod (k8s)")

    def netdrop(self, server, port, on):
        """Block (on=True) or unblock all incoming TCP traffic to the MinIO port of the pod."""
        rule = f"INPUT -p tcp --dport {port} -j DROP"
        if on:
            self.run(server, f"iptables -I {rule}")
        else:
            self.run(server, f"while iptables -C {rule} 2>/dev/null; do iptables -D {rule}; done")

    def kill_stray(self, server):
        self.run(server, stray_sweep_cmd(self.hosts.minio_port), check=False, timeout=60)


def make_transport(hosts):
    return {"ssh": SSHTransport, "docker": DockerTransport, "k8s": K8sTransport}[hosts.transport](hosts)
