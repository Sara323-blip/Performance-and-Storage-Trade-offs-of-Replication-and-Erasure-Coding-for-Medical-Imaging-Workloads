"""Write the Kubernetes manifests of the k3s run to stdout.

  python3 k8s/make_manifests.py --tag TAG [--privileged] > k8s/out/manifests.yaml

Objects (namespace minio-bench):
  - mb-node1..7    one Deployment per server (replicas 1, Recreate), pinned to a node; the pod runs `sleep infinity`
                   and gets NET_ADMIN, so iptables works in its own network namespace. Two hostPath drives.
  - mb-node1..7    one headless Service per server (publishNotReadyAddresses), the address MinIO peers use.
  - mb-client      the client pod (benchmark code, kubectl), with a ServiceAccount that may exec into pods.
Servers alternate between the nodes (odd: t495, even: beelink); the client runs on beelink.
With --privileged the server pods run privileged, so the benchmark can drop the page cache of the node
(cold reads). The drop clears the page cache of the whole node, for all its pods.
Only requests are set, no limits: CPU limits cause CFS throttling, which changes the latencies.
"""
import argparse
import json

NS = "minio-bench"
SERVERS = 7
NODES = {  # node name -> base folder for the hostPath drives (NVMe on both nodes)
    "t495": "/var/lib/minio-bench",
    "beelink": "/home/minio-bench",
}
CLIENT_NODE = "beelink"


def server_node(i):
    return "t495" if i % 2 == 1 else "beelink"


def doc(obj):
    # JSON is valid YAML; one document per object keeps the output exact and easy to check
    return json.dumps(obj, indent=1)


def objects(tag, privileged=False):
    out = [{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NS}}]
    for i in range(1, SERVERS + 1):
        name, node = f"mb-node{i}", server_node(i)
        base = f"{NODES[node]}/node{i}"
        labels = {"app": "minio-bench", "mb-role": "server", "mb-server": f"node{i}"}
        out.append({
            "apiVersion": "v1", "kind": "Service", "metadata": {"name": name, "namespace": NS, "labels": labels},
            "spec": {"clusterIP": "None", "publishNotReadyAddresses": True, "selector": {"mb-server": f"node{i}"},
                     "ports": [{"name": "s3", "port": 9000}, {"name": "console", "port": 9001}]}})
        out.append({
            "apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name, "namespace": NS, "labels": labels},
            "spec": {
                "replicas": 1, "strategy": {"type": "Recreate"}, "selector": {"matchLabels": {"mb-server": f"node{i}"}},
                "template": {
                    "metadata": {"labels": labels},
                    "spec": {
                        "nodeSelector": {"kubernetes.io/hostname": node},
                        "terminationGracePeriodSeconds": 5,
                        "enableServiceLinks": False,
                        "containers": [{
                            "name": "server", "image": f"localhost/minio-bench-server:{tag}",
                            "imagePullPolicy": "Never", "command": ["sleep", "infinity"],
                            "securityContext": ({"privileged": True} if privileged
                                                else {"capabilities": {"add": ["NET_ADMIN"]}}),
                            "resources": {"requests": {"cpu": "500m", "memory": "1Gi"}},
                            "volumeMounts": [{"name": "disk1", "mountPath": "/data1"},
                                             {"name": "disk2", "mountPath": "/data2"},
                                             {"name": "work", "mountPath": "/var/minio-bench"}]}],
                        "volumes": [
                            {"name": "disk1", "hostPath": {"path": f"{base}/disk1", "type": "DirectoryOrCreate"}},
                            {"name": "disk2", "hostPath": {"path": f"{base}/disk2", "type": "DirectoryOrCreate"}},
                            {"name": "work", "emptyDir": {}}]}}}})
    out += [
        {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"name": "mb-client", "namespace": NS}},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role", "metadata": {"name": "mb-client", "namespace": NS},
         "rules": [{"apiGroups": [""], "resources": ["pods", "pods/log"], "verbs": ["get", "list"]},
                   {"apiGroups": [""], "resources": ["pods/exec"], "verbs": ["get", "create"]}]},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding",
         "metadata": {"name": "mb-client", "namespace": NS},
         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "mb-client"},
         "subjects": [{"kind": "ServiceAccount", "name": "mb-client", "namespace": NS}]},
        # read-only access to the nodes, for the hardware record (kubectl get/describe nodes)
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRole", "metadata": {"name": "mb-client-nodes"},
         "rules": [{"apiGroups": [""], "resources": ["nodes"], "verbs": ["get", "list"]}]},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRoleBinding",
         "metadata": {"name": "mb-client-nodes"},
         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "mb-client-nodes"},
         "subjects": [{"kind": "ServiceAccount", "name": "mb-client", "namespace": NS}]},
    ]
    cbase = f"{NODES[CLIENT_NODE]}/client"
    labels = {"app": "minio-bench", "mb-role": "client"}
    out.append({
        "apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "mb-client", "namespace": NS, "labels": labels},
        "spec": {
            "replicas": 1, "strategy": {"type": "Recreate"}, "selector": {"matchLabels": {"mb-role": "client"}},
            "template": {
                "metadata": {"labels": labels},
                "spec": {
                    "serviceAccountName": "mb-client",
                    "nodeSelector": {"kubernetes.io/hostname": CLIENT_NODE},
                    "terminationGracePeriodSeconds": 5,
                    "enableServiceLinks": False,
                    "containers": [{
                        "name": "client", "image": f"localhost/minio-bench-client:{tag}",
                        "imagePullPolicy": "Never", "command": ["sleep", "infinity"],
                        "resources": {"requests": {"cpu": "1", "memory": "2Gi"}},
                        "volumeMounts": [{"name": "results", "mountPath": "/results"},
                                         {"name": "datasets", "mountPath": "/app/datasets"}]}],
                    "volumes": [
                        {"name": "results", "hostPath": {"path": f"{cbase}/results", "type": "DirectoryOrCreate"}},
                        {"name": "datasets", "hostPath": {"path": f"{cbase}/datasets", "type": "DirectoryOrCreate"}}]}}}})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True, help="image tag (git short SHA of the build)")
    ap.add_argument("--privileged", action="store_true",
                    help="privileged server pods: needed to drop the page cache for the cold reads")
    a = ap.parse_args()
    print("\n---\n".join(doc(o) for o in objects(a.tag, a.privileged)))


if __name__ == "__main__":
    main()
