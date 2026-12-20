"""Run commands on the server machines.

SSHTransport    real machines: ssh/scp with a shared connection per server (fast repeated commands).
DockerTransport dry run on one computer: each "machine" is a Docker container; commands use docker exec.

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


def make_transport(hosts):
    return SSHTransport(hosts) if hosts.transport == "ssh" else DockerTransport(hosts)
