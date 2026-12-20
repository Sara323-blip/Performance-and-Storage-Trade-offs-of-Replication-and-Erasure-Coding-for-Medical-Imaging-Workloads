#!/usr/bin/env bash
# Dry run: seven Docker containers play the seven server machines, so the whole package can be tested on
# one computer before it goes to the real machines.
#
#   dryrun/fake_hosts.sh up      create network mbj-net and containers mbj-node1..7 (ports 9201..9207)
#   dryrun/fake_hosts.sh down    remove them and their volumes
#
# Each container has two volumes (/data1, /data2) as its data drives and runs the MinIO binary of the image
# pinned in configs.json. Limits of the dry run: no real network, no page-cache control, shared CPU.
set -euo pipefail
cd "$(dirname "$0")/.."
IMAGE=$(python3 -c 'import json;print(json.load(open("configs.json"))["image"])')
NET=mbj-net
N=7

down() {
  for i in $(seq 1 $N); do
    docker rm -f "mbj-node$i" >/dev/null 2>&1 || true
    docker volume rm "mbj-node$i-d1" "mbj-node$i-d2" >/dev/null 2>&1 || true
  done
  docker network rm "$NET" >/dev/null 2>&1 || true
}

case ${1:-} in
  up)
    down
    docker network create "$NET" >/dev/null
    for i in $(seq 1 $N); do
      docker run -d --init --name "mbj-node$i" --hostname "mbj-node$i" --network "$NET" --network-alias "mbj-node$i" \
        -p "920$i:9000" -v "mbj-node$i-d1:/data1" -v "mbj-node$i-d2:/data2" \
        --entrypoint sleep "$IMAGE" infinity >/dev/null
    done
    echo "dry run: $N containers up (mbj-node1..$N)" ;;
  down)
    down
    echo "dry run: containers removed" ;;
  *) echo "usage: $0 up|down"; exit 2 ;;
esac
