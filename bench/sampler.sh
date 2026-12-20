#!/bin/sh
# Resource sampler: one CSV row per interval with raw counters from /proc.
# Pure POSIX sh (no awk, sed, grep, python), so it runs on any Linux, including minimal containers.
#
#   sh sampler.sh INTERVAL_SEC OUTFILE [MINIO_PIDFILE]
#
# Columns are cumulative counters; rates (CPU %, MB/s) are computed afterwards by bench/resources.py.
#   ts                      Unix time with nanoseconds
#   cpu_*                   jiffies from the first line of /proc/stat (whole machine)
#   mem_total_kb, mem_available_kb
#   net_rx_bytes, net_tx_bytes   summed over all interfaces except lo
#   disk_read_sectors, disk_write_sectors   summed over whole disks (sdX, vdX, xvdX, nvmeXnY), 512 B each
#   minio_utime, minio_stime     jiffies used by the MinIO process (empty when it is not running)
#   minio_rss_pages
interval=${1:-1}
out=${2:?usage: sampler.sh INTERVAL OUTFILE [PIDFILE]}
pidfile=${3:-}

echo "ts,cpu_user,cpu_nice,cpu_system,cpu_idle,cpu_iowait,cpu_irq,cpu_softirq,cpu_steal,mem_total_kb,mem_available_kb,net_rx_bytes,net_tx_bytes,disk_read_sectors,disk_write_sectors,minio_utime,minio_stime,minio_rss_pages" > "$out"

while :; do
  ts=$(date +%s.%N)

  read -r _ cu cn cs ci cw cq csq cst _rest < /proc/stat

  mt=""; ma=""
  while read -r k v _u; do
    case $k in
      MemTotal:) mt=$v ;;
      MemAvailable:) ma=$v ;;
    esac
  done < /proc/meminfo

  rx=0; tx=0
  while IFS=' :' read -r ifc rb _p _e _d _f _fr _c _m tb _rest; do
    case $ifc in
      Inter-*|face*|lo|"") ;;
      *) case $rb in ''|*[!0-9]*) ;; *) rx=$((rx + rb)); tx=$((tx + tb)) ;; esac ;;
    esac
  done < /proc/net/dev

  dr=0; dw=0
  while read -r _ma _mi name _rc _rm rs _rt _wc _wm ws _rest; do
    case $name in
      sd[a-z]|sd[a-z][a-z]|vd[a-z]|xvd[a-z]|nvme[0-9]n[0-9]|nvme[0-9][0-9]n[0-9]|nvme[0-9]n[0-9][0-9])
        dr=$((dr + rs)); dw=$((dw + ws)) ;;
    esac
  done < /proc/diskstats

  ut=""; st=""; rss=""
  if [ -n "$pidfile" ] && [ -f "$pidfile" ]; then
    p=$(cat "$pidfile" 2>/dev/null)
    if [ -n "$p" ] && [ -r "/proc/$p/stat" ]; then
      read -r _1 _2 _3 _4 _5 _6 _7 _8 _9 _10 _11 _12 _13 ut st _16 _17 _18 _19 _20 _21 _22 _23 rss _rest < "/proc/$p/stat"
    fi
  fi

  echo "$ts,$cu,$cn,$cs,$ci,$cw,$cq,$csq,$cst,$mt,$ma,$rx,$tx,$dr,$dw,$ut,$st,$rss" >> "$out"
  sleep "$interval"
done
