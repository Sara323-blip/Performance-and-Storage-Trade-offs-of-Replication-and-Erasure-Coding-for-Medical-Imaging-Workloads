#!/usr/bin/env bash
# Build the server and client images with podman, copy them to the k3s nodes, and write the manifests.
#
#   k8s/build_and_import.sh               tag = git short SHA of HEAD (commit first, so the run records the commit)
#   k8s/build_and_import.sh --privileged  privileged server pods, for the cold reads (drops the node page cache)
#
# Then run, on every node (needs root):  sudo k3s ctr images import ~/minio-bench-images-<tag>.tar
# Result: k8s/out/manifests.yaml for `kubectl apply -f`.
set -euo pipefail
cd "$(dirname "$0")/.."
NODES=(192.168.1.42 192.168.1.142)        # t495, beelink
TAG=$(git rev-parse --short HEAD)
[ -z "$(git status --porcelain -- bench k8s run_everything.sh configs.json journal.json)" ] \
  || echo "warning: uncommitted changes in the code; the image records them as uncommitted"
mkdir -p k8s/out
podman build -f k8s/Containerfile.server -t "localhost/minio-bench-server:$TAG" .
podman build -f k8s/Containerfile.client -t "localhost/minio-bench-client:$TAG" .
TAR=k8s/out/minio-bench-images-$TAG.tar
rm -f "$TAR"
podman save --format docker-archive -m -o "$TAR" "localhost/minio-bench-server:$TAG" "localhost/minio-bench-client:$TAG"
for n in "${NODES[@]}"; do
  scp -q "$TAR" "$n:minio-bench-images-$TAG.tar"
done
python3 k8s/make_manifests.py --tag "$TAG" "$@" > k8s/out/manifests.yaml
echo "images copied. Run on each node (t495 and beelink):"
echo "  sudo k3s ctr images import ~/minio-bench-images-$TAG.tar"
echo "then: kubectl apply -f k8s/out/manifests.yaml"
