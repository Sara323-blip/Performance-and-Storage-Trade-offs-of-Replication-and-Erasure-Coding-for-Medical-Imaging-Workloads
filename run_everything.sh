#!/usr/bin/env bash
# One command for the whole journal campaign on separate machines. See README_FOR_OPERATOR.md.
#
#   ./run_everything.sh                 run everything (or continue the unfinished run)
#   ./run_everything.sh --quick         short version of everything, to check the setup (about 30 min)
#   ./run_everything.sh --new           start a new run even if an unfinished one exists
#   ./run_everything.sh --retry-failed  continue and try failed tasks again (their old files are kept)
#   ./run_everything.sh --no-sudo       servers have no passwordless sudo (skips cold reads and network failures)
#   ./run_everything.sh --dry-run       test the whole package on this computer with Docker containers
#   ./run_everything.sh --hosts FILE    use another hosts file (default: hosts.yaml; k8s/hosts.k8s.yaml in the client pod)
#
# At the end it prints the path of one zip file. Send that zip back.
set -euo pipefail
cd "$(dirname "$0")"

HOSTS=hosts.yaml
ARGS=()
NEW=0
DRY=0
QUICK=0
while [ $# -gt 0 ]; do
  case $1 in
    --hosts) HOSTS=$2; shift ;;
    --quick) QUICK=1; ARGS+=(--quick) ;;
    --new) NEW=1 ;;
    --dry-run) DRY=1 ;;
    --retry-failed|--no-sudo) ARGS+=("$1") ;;
    --stages) shift; ARGS+=(--stages); while [ $# -gt 0 ] && [ "${1#--}" = "$1" ]; do ARGS+=("$1"); shift; done; continue ;;
    -h|--help) sed -n 2,13p "$0"; exit 0 ;;
    *) echo "unknown option: $1 (see --help)"; exit 2 ;;
  esac
  shift
done

# --- Python: use the system Python if it already has the packages, else a private virtual environment
PY=python3
if ! $PY -c 'import boto3, botocore, numpy, pydicom, yaml' 2>/dev/null; then
  if [ ! -d .venv ]; then
    echo "creating a Python environment in .venv"
    python3 -m venv .venv
  fi
  # shellcheck disable=SC1091
  . .venv/bin/activate
  pip install -q --upgrade pip
  pip install -q -r requirements.txt
  PY=python
fi

# --- dry run: seven Docker containers play the servers
if [ $DRY = 1 ]; then
  HOSTS=dryrun/hosts.dryrun.yaml
  [ $QUICK = 1 ] || ARGS+=(--quick)
  dryrun/fake_hosts.sh up
else
  if [ ! -f "$HOSTS" ]; then
    echo "missing $HOSTS: copy hosts.example.yaml to $HOSTS and fill in your machines"; exit 2
  fi
  RUNTIME=$($PY -c "import sys,yaml;print((yaml.safe_load(open(sys.argv[1])) or {}).get('minio_runtime','native'))" "$HOSTS")
  TRANSPORT=$($PY -c "import sys,yaml;print((yaml.safe_load(open(sys.argv[1])) or {}).get('transport','ssh'))" "$HOSTS")
  if [ "$TRANSPORT" = k8s ]; then
    # Kubernetes: MinIO and mc are in the images (k8s/); the client pod has mc on its PATH
    command -v mc >/dev/null || { echo "k8s: mc is not on the PATH of the client"; exit 2; }
  elif [ "$RUNTIME" = docker ]; then
    # MinIO runs in Docker on the servers (pulled from the image pinned in configs.json); the client only needs mc
    if [ ! -x tools/bin/mc ]; then
      tools/get_binaries.sh --mc-only
    fi
  elif ! ls tools/bin/linux-*/minio >/dev/null 2>&1; then
    tools/get_binaries.sh
  fi
fi
export PATH="$PWD/tools/bin:$PATH"

# --- run id: continue the unfinished run unless --new
# MB_RESULTS: folder for the runs (default results/; the k3s client pod uses a hostPath folder)
R=${MB_RESULTS:-results}
mkdir -p "$R"
MARK=$R/CURRENT_RUN$([ $DRY = 1 ] && echo _DRY || true)
if [ $NEW = 1 ] || [ ! -f "$MARK" ]; then
  RUN_ID=$(date +%Y%m%d-%H%M%S)$([ $DRY = 1 ] && echo -dryrun || true)$([ $QUICK = 1 ] && [ $DRY = 0 ] && echo -quick || true)
  echo "$RUN_ID" > "$MARK"
  echo "starting run $RUN_ID"
else
  RUN_ID=$(cat "$MARK")
  echo "continuing run $RUN_ID (use --new to start another)"
fi

set +e
$PY -m bench.journal --hosts "$HOSTS" --run-id "$RUN_ID" --results-root "$R" ${ARGS[@]+"${ARGS[@]}"} 2>&1 | tee -a "$R/$RUN_ID.console.log"
STATUS=${PIPESTATUS[0]}
set -e

if [ $DRY = 1 ]; then
  dryrun/fake_hosts.sh down
fi

case $STATUS in
  0) mv "$MARK" "$R/LAST_RUN$([ $DRY = 1 ] && echo _DRY || true)"
     echo; echo "ALL DONE. Send this file back: $R/$RUN_ID.zip" ;;
  1) echo; echo "Finished, but some tasks failed (see $R/$RUN_ID/incidents.log)."
     echo "Send $R/$RUN_ID.zip anyway. To try the failed tasks again: ./run_everything.sh --retry-failed" ;;
  2) echo; echo "STOPPED before the end (see the message above). Fix the problem and run the same command again." ;;
  3) echo; echo "STOPPED by an unexpected error. Send $R/$RUN_ID.console.log and $R/$RUN_ID/incidents.log." ;;
  *) echo; echo "Interrupted. Run the same command again to continue where it stopped." ;;
esac
exit "$STATUS"
