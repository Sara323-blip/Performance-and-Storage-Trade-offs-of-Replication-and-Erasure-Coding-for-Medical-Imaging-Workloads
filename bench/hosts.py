"""Read and check hosts.yaml: which machines take part and where their data disks are.

The file is written by the person who runs the experiment (see hosts.example.yaml). Everything that
depends on the machines (addresses, disks, user) comes from here, nothing is hard-coded.
"""
import os
import re
from dataclasses import dataclass, field

DATA_SUBDIR = "minio-bench-data"          # the benchmark only ever writes and deletes inside <drive>/minio-bench-data


@dataclass
class Server:
    name: str
    address: str                           # used by MinIO peers and, by default, by the client
    drives: list
    client_url: str = ""                   # optional: URL the client uses (dry run: published Docker port)
    container: str = ""                    # dry run only: Docker container that plays this machine

    def data_dirs(self, n=None):
        ds = self.drives if n is None else self.drives[:n]
        return [f"{d.rstrip('/')}/{DATA_SUBDIR}" for d in ds]


@dataclass
class Hosts:
    transport: str                          # "ssh" (real machines), "docker" (dry run) or "k8s" (pods, see k8s/)
    user: str
    ssh_key: str
    ssh_port: int
    workdir: str                            # on every server
    minio_port: int
    console_port: int
    minio_bin: str
    servers: list = field(default_factory=list)
    client_name: str = "client"
    client_address: str = ""
    docker_network: str = ""
    path: str = ""
    runtime: str = "native"                 # "native": MinIO programs run directly on the servers; "docker": MinIO runs
                                            # in a Docker container on every server (real machines only)
    docker_image: str = ""                  # image for runtime "docker"; empty = the image pinned in configs.json
    container_name: str = "mb-minio"        # name of the MinIO container on every server (runtime "docker")
    namespace: str = ""                     # transport "k8s": namespace of the server pods
    k8s_container: str = "server"           # transport "k8s": container name in the server pods
    minio_release: str = ""                 # expected MinIO version if it differs from journal.json (k8s images)
    minio_source: str = ""                  # where that MinIO build comes from (recorded in preflight.json)

    def server_url(self, s):
        return s.client_url or f"http://{s.address}:{self.minio_port}"


_SAFE_PATH = re.compile(r"^/[A-Za-z0-9._/-]+$")
_SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")


def _check_drive(path, where):
    if not _SAFE_PATH.match(path or ""):
        raise ValueError(f"{where}: drive path {path!r} must be an absolute path with letters, digits, . _ - / only")
    if path.rstrip("/") in ("", "/home", "/root", "/etc", "/usr", "/var", "/tmp", "/boot"):
        raise ValueError(f"{where}: drive path {path!r} is a system directory; use the mount point of a data disk")


def load_hosts(path):
    import yaml
    with open(path) as f:
        raw = yaml.safe_load(f) or {}
    transport = raw.get("transport", "ssh")
    if transport not in ("ssh", "docker", "k8s"):
        raise ValueError(f"{path}: transport must be 'ssh', 'docker' or 'k8s', not {transport!r}")
    workdir = raw.get("workdir", "~/minio-bench")
    h = Hosts(
        transport=transport,
        user=str(raw.get("user", "")),
        ssh_key=os.path.expanduser(str(raw.get("ssh_key", ""))) if raw.get("ssh_key") else "",
        ssh_port=int(raw.get("ssh_port", 22)),
        workdir=workdir,
        minio_port=int(raw.get("minio_port", 9000)),
        console_port=int(raw.get("console_port", 9001)),
        minio_bin=raw.get("minio_bin", f"{workdir}/bin/minio"),
        client_name=str((raw.get("client") or {}).get("name", "client")),
        client_address=str((raw.get("client") or {}).get("address", "")),
        docker_network=str(raw.get("docker_network", "")),
        path=os.path.abspath(path),
        runtime=str(raw.get("minio_runtime", "native")),
        docker_image=str(raw.get("docker_image", "")),
        namespace=str(raw.get("namespace", "")),
        k8s_container=str(raw.get("k8s_container", "server")),
        minio_release=str(raw.get("minio_release", "")),
        minio_source=str(raw.get("minio_source", "")),
    )
    if transport == "k8s" and not _SAFE_NAME.match(h.namespace):
        raise ValueError(f"{path}: transport k8s needs 'namespace'")
    if h.runtime not in ("native", "docker"):
        raise ValueError(f"{path}: minio_runtime must be 'native' or 'docker', not {h.runtime!r}")
    if h.runtime == "docker" and transport != "ssh":
        raise ValueError(f"{path}: minio_runtime: docker is for real machines (transport: ssh); the dry run "
                         "(transport: docker) already uses containers")
    if transport == "ssh" and not h.user:
        raise ValueError(f"{path}: 'user' (the login name on the servers) is missing")
    names = set()
    for i, s in enumerate(raw.get("servers") or [], 1):
        where = f"{path}: server {i}"
        name = str(s.get("name", f"node{i}"))
        if not _SAFE_NAME.match(name) or name in names:
            raise ValueError(f"{where}: name {name!r} is missing, repeated or has unusual characters")
        names.add(name)
        if not s.get("address"):
            raise ValueError(f"{where}: 'address' is missing")
        drives = list(s.get("drives") or [])
        if not drives:
            raise ValueError(f"{where}: 'drives' is empty")
        for d in drives:
            _check_drive(d, where)
        h.servers.append(Server(name=name, address=str(s["address"]), drives=drives,
                                client_url=str(s.get("client_url", "")), container=str(s.get("container", ""))))
    if len(h.servers) < 3:
        raise ValueError(f"{path}: at least 3 servers are needed (7 to run every configuration)")
    addrs = [s.address for s in h.servers]
    if len(set(addrs)) != len(addrs):
        raise ValueError(f"{path}: two servers have the same address")
    if h.client_address and h.client_address in addrs:
        raise ValueError(f"{path}: the client machine must not be one of the servers")
    return h


def plan_nodes(cfg, hosts):
    """Servers and drives used by one configuration, or a reason why it cannot run on these machines."""
    n = cfg["nodes"]
    if n > len(hosts.servers):
        return None, f"needs {n} servers, hosts.yaml has {len(hosts.servers)}"
    per_node = cfg["drives"] // n if cfg["type"] == "ec" else 1
    nodes = hosts.servers[:n]
    short = [s.name for s in nodes if len(s.drives) < per_node]
    if short:
        return None, f"needs {per_node} drives per server; {', '.join(short)} have fewer"
    return (nodes, per_node), ""
