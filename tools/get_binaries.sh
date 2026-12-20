#!/usr/bin/env bash
# Get the exact MinIO server and mc versions used in the paper, for Linux x86_64 and ARM64.
#
#   tools/get_binaries.sh
#
# With --mc-only (MinIO runs in Docker on the servers, so only the client needs `mc`): get only tools/bin/mc.
#
# Result: tools/bin/linux-amd64/{minio,mc}, tools/bin/linux-arm64/{minio,mc} (where available),
#         tools/bin/mc for the client if the client is Linux, and tools/bin/SHA256SUMS.
# Source 1: the MinIO release archive (dl.min.io). Source 2 (fallback): the Docker image pinned in
# configs.json, which contains both programs. The versions are checked against journal.json.
set -euo pipefail
cd "$(dirname "$0")/.."

MINIO_REL=$(python3 -c 'import json;print(json.load(open("journal.json"))["minio_release"])')
MC_REL=$(python3 -c 'import json;print(json.load(open("journal.json"))["mc_release"])')
IMAGE=$(python3 -c 'import json;print(json.load(open("configs.json"))["image"])')
mkdir -p tools/bin

fetch() {   # fetch URL OUT
  curl -fsSL --retry 3 -o "$2.part" "$1" && mv "$2.part" "$2" && chmod +x "$2"
}

if [ "${1:-}" = "--mc-only" ]; then
  case $(uname -m) in x86_64) a=amd64 ;; aarch64|arm64) a=arm64 ;; *) echo "unsupported client architecture $(uname -m)"; exit 1 ;; esac
  [ "$(uname -s)" = Linux ] || { echo "the client must be Linux"; exit 1; }
  fetch "https://dl.min.io/client/mc/release/linux-$a/archive/mc.$MC_REL" tools/bin/mc || rm -f tools/bin/mc.part
  if [ ! -s tools/bin/mc ] && command -v docker >/dev/null; then
    echo "mc: not in the release archive; taking it from the pinned image"
    docker pull -q --platform "linux/$a" "$IMAGE" >/dev/null && cid=$(docker create --platform "linux/$a" "$IMAGE") \
      && docker cp "$cid:/usr/bin/mc" tools/bin/mc && docker rm "$cid" >/dev/null && chmod +x tools/bin/mc || true
  fi
  [ -s tools/bin/mc ] || { echo "could not get mc"; exit 1; }
  echo "mc: $(tools/bin/mc --version | head -n 1)"
  exit 0
fi

for arch in amd64 arm64; do
  dir=tools/bin/linux-$arch
  mkdir -p "$dir"
  if [ ! -s "$dir/minio" ]; then
    fetch "https://dl.min.io/server/minio/release/linux-$arch/archive/minio.$MINIO_REL" "$dir/minio" \
      || rm -f "$dir/minio.part"
  fi
  if [ ! -s "$dir/mc" ]; then
    fetch "https://dl.min.io/client/mc/release/linux-$arch/archive/mc.$MC_REL" "$dir/mc" || rm -f "$dir/mc.part"
  fi
  if { [ ! -s "$dir/minio" ] || [ ! -s "$dir/mc" ]; } && command -v docker >/dev/null; then
    echo "linux-$arch: not in the release archive; taking both programs from the pinned image"
    if docker pull -q --platform "linux/$arch" "$IMAGE" >/dev/null 2>&1; then
      cid=$(docker create --platform "linux/$arch" "$IMAGE")
      docker cp "$cid:/usr/bin/minio" "$dir/minio" && docker cp "$cid:/usr/bin/mc" "$dir/mc" || true
      docker rm "$cid" >/dev/null
      chmod +x "$dir/minio" "$dir/mc" 2>/dev/null || true
    else
      echo "linux-$arch: the pinned image has no $arch version"
    fi
  fi
  [ -s "$dir/minio" ] || { echo "linux-$arch: no MinIO binary (fine if no server uses $arch)"; rmdir "$dir" 2>/dev/null || true; }
done

# check versions where this machine can run the binary
host_arch=$(uname -m)
case $host_arch in x86_64) host_dir=tools/bin/linux-amd64 ;; aarch64|arm64) host_dir=tools/bin/linux-arm64 ;; esac
if [ "$(uname -s)" = Linux ] && [ -x "${host_dir:-none}/minio" ]; then
  v=$("$host_dir/minio" --version | head -n 1)
  case $v in *"$MINIO_REL"*) echo "minio: $v" ;; *) echo "WRONG MinIO version: $v (expected $MINIO_REL)"; exit 1 ;; esac
  cp "$host_dir/mc" tools/bin/mc
  echo "mc:    $(tools/bin/mc --version | head -n 1)"
fi

( cd tools/bin && find . -type f -name 'minio' -o -type f -name 'mc' | sort | xargs shasum -a 256 > SHA256SUMS )
echo "binaries ready in tools/bin (checksums in tools/bin/SHA256SUMS)"
