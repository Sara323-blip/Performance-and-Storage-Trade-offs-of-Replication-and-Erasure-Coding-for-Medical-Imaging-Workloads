#!/usr/bin/env bash
# Remove the k3s run: the namespace, the cluster-wide RBAC, and the hostPath folders on both nodes.
# The folders belong to root (kubelet created them), so a one-time pod per node deletes them.
#
#   k8s/cleanup.sh
set -euo pipefail
cd "$(dirname "$0")/.."
TAG=$(python3 -c "import json,sys;print(json.load(sys.stdin)['spec']['template']['spec']['containers'][0]['image'].split(':')[1])" \
  < <(kubectl -n minio-bench get deploy mb-node1 -o json))
kubectl delete namespace minio-bench --wait=true
kubectl delete clusterrolebinding mb-client-nodes --ignore-not-found
kubectl delete clusterrole mb-client-nodes --ignore-not-found
kubectl create namespace mb-cleanup
for spec in t495:/var/lib/minio-bench beelink:/home/minio-bench; do
  node=${spec%%:*}; dir=${spec#*:}
  kubectl -n mb-cleanup run "wipe-$node" --restart=Never --image="localhost/minio-bench-server:$TAG" \
    --image-pull-policy=Never --overrides="{\"spec\":{\"nodeSelector\":{\"kubernetes.io/hostname\":\"$node\"},
      \"volumes\":[{\"name\":\"d\",\"hostPath\":{\"path\":\"$dir\"}}],
      \"containers\":[{\"name\":\"w\",\"image\":\"localhost/minio-bench-server:$TAG\",\"imagePullPolicy\":\"Never\",
      \"command\":[\"sh\",\"-c\",\"rm -rf /d/node1 /d/node2 /d/node3 /d/node4 /d/node5 /d/node6 /d/node7 /d/client && ls -la /d\"],
      \"volumeMounts\":[{\"name\":\"d\",\"mountPath\":\"/d\"}]}]}}"
done
kubectl -n mb-cleanup wait --for=jsonpath='{.status.phase}'=Succeeded pod --all --timeout=300s
kubectl -n mb-cleanup logs --all-containers --prefix -l run 2>/dev/null || true
kubectl delete namespace mb-cleanup
echo "done. To remove the images, run on each node:"
echo "  sudo k3s ctr images rm localhost/minio-bench-server:$TAG localhost/minio-bench-client:$TAG"
echo "  rm ~/minio-bench-images-$TAG.tar"
echo "The empty folders /var/lib/minio-bench (t495) and /home/minio-bench (beelink) stay; remove them with sudo rmdir."
