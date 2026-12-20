#!/bin/sh
# Hardware and software record of one machine, as "key: value" lines, for the Testbed section of the paper.
# Tolerant: a missing tool just leaves its line empty.
#
#   sh hwinfo.sh [MINIO_BIN] [DRIVE ...]

minio_bin=${1:-minio}
[ $# -gt 0 ] && shift

echo "hostname: $(cat /proc/sys/kernel/hostname 2>/dev/null || uname -n)"
echo "kernel: $(uname -sr)"
echo "arch: $(uname -m)"
if [ -r /etc/os-release ]; then
  while IFS='=' read -r k v; do [ "$k" = PRETTY_NAME ] && echo "os: $v"; done < /etc/os-release
fi
if [ -r /proc/cpuinfo ]; then
  while IFS=':' read -r k v; do
    case $k in "model name"*) echo "cpu_model:$v"; break ;; esac
  done < /proc/cpuinfo
fi
echo "cpu_cores: $(nproc 2>/dev/null)"
if [ -r /proc/meminfo ]; then
  while read -r k v u; do [ "$k" = "MemTotal:" ] && echo "mem_total: $v $u"; done < /proc/meminfo
fi
echo "minio_version: $("$minio_bin" --version 2>/dev/null | head -n 1)"
echo "mc_version: $(mc --version 2>/dev/null | head -n 1)"
echo "python: $(python3 --version 2>/dev/null)"
echo "docker: $(docker --version 2>/dev/null)"
echo "docker_server: $(docker version --format '{{.Server.Version}} os={{.Server.Os}}' 2>/dev/null)"
echo "docker_storage_driver: $(docker info --format '{{.Driver}} cgroup={{.CgroupDriver}}' 2>/dev/null)"
echo "clock_sync: $(timedatectl show -p NTPSynchronized --value 2>/dev/null)"

echo "--- disks (lsblk) ---"
lsblk -d -o NAME,MODEL,SIZE,ROTA,TYPE,TRAN 2>/dev/null
for d in "$@"; do
  echo "--- data drive $d ---"
  df -hT "$d" 2>/dev/null
  findmnt -no SOURCE,FSTYPE,OPTIONS --target "$d" 2>/dev/null
done

echo "--- network ---"
for n in /sys/class/net/*; do
  name=${n##*/}
  [ "$name" = lo ] && continue
  echo "nic $name speed_mbps=$(cat "$n/speed" 2>/dev/null) mtu=$(cat "$n/mtu" 2>/dev/null) state=$(cat "$n/operstate" 2>/dev/null)"
done
ip -br addr 2>/dev/null
