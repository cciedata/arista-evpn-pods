#!/usr/bin/env bash
# Build and start the containerlab cEOS lab from Infrahub, in a new lab directory.
#
# Usage: lab/up.sh [--option NAME] [--lab-dir DIR] [--branch B] [--mgmt-network FILE] [--topology-input FILE] [--require-eapi]
#                  [--dry-run]
#
# Steps: fetch the lab devices from Infrahub, render each lab switch with infrahubctl, build the topology input,
# write the FRR ISP files, the lab startup-configs and the lab eAPI certificates, write the containerlab topology,
# deploy in two waves (the border pods, the first pod with a test host and their super-spines first; then the full
# topology), and wait after each wave until every switch answers and every fabric BGP session with a lab peer is
# Established. Then eAPI is checked on every switch against the lab CA (a report; a gate with --require-eapi), and
# last the FRR ISP containers bring up their BGP sessions to the edge switches.
#
# Environment:
#   INFRAHUB_ADDRESS     Infrahub URL (default http://localhost:8000)
#   INFRAHUB_API_TOKEN   API token, read by the tools from the environment only (required)
#   EOS_USERNAME, EOS_PASSWORD, EOS_PASSWORD_HASH
#                        lab switch user, all three or none; with none, a user "lab" with a random password is
#                        generated and kept in <lab dir>/eos.env (mode 600)
#   CLAB                 containerlab command (default "containerlab"; for example "sudo containerlab")
#   DEPLOY_TIMEOUT       seconds per containerlab deploy (default 2400)
#   RETRY_WORKERS        --max-workers of the deploy retry (default 8)
#   INFRAHUB_STOP        a command run after the renders and before the deploy, for a host that cannot hold
#                        Infrahub and the lab at once (for example "docker compose -p infrahub stop"); unset: none
# --option NAME: which lab: full (default, every switch of the lab and border pods), one-switch, dc1-path or
#   dc1-dc2-path (lab/options/NAME.yml: the switches of the lab are chosen by rule from Infrahub).
# --lab-dir DIR: a directory that does not exist yet (default $HOME/labs/lab-<date>-<time>).
# --mgmt-network FILE: JSON {subnet, reserved} for the lab management network; without it the subnet of
# lab/fullab/bringup_lab.yml is used.
# --topology-input FILE: deploy this topology input instead of building one (for example the traffic test's
# lab_topology_traffic.json, which adds the traffic hosts).
# --require-eapi: fail when a switch's eAPI does not verify against the lab CA (default: report only; eAPI from
# the lab host to the switches has not been shown to answer in the lab).
# --dry-run prints the commands and runs nothing.
HELP_LINES=34
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
LAB_DIR="$HOME/labs/lab-$(date +%Y%m%d-%H%M%S)"
BRANCH=main
OPTION=full
MGMT_NET=""
TOPO_IN=""
DRY=0
REQ_EAPI=""
usage() { sed -n "2,${HELP_LINES}p" "$0"; }
need() { [ $# -ge 2 ] && [ -n "$2" ] || { echo "$1 needs a value" >&2; usage >&2; exit 2; }; }
while [ $# -gt 0 ]; do
  case "$1" in
    --option) need "$@"; OPTION=$2; shift 2 ;;
    --lab-dir) need "$@"; LAB_DIR=$2; shift 2 ;;
    --branch) need "$@"; BRANCH=$2; shift 2 ;;
    --mgmt-network) need "$@"; MGMT_NET=$2; shift 2 ;;
    --topology-input) need "$@"; TOPO_IN=$2; shift 2 ;;
    --require-eapi) REQ_EAPI=--require; shift ;;
    --dry-run) DRY=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done
export INFRAHUB_ADDRESS=${INFRAHUB_ADDRESS:-http://localhost:8000}
CLAB=${CLAB:-containerlab}
DEPLOY_TIMEOUT=${DEPLOY_TIMEOUT:-2400}
RETRY_WORKERS=${RETRY_WORKERS:-8}
abspath() { case "$1" in /*) echo "$1" ;; *) echo "$PWD/$1" ;; esac; }

# A lab directory is never reused: cEOS leaves root-owned flash files in it.
[ ! -e "$LAB_DIR" ] || { echo "lab directory $LAB_DIR exists; pass a new one with --lab-dir" >&2; exit 1; }
LAB_DIR=$(abspath "$LAB_DIR")
case $OPTION in
  full) LAB_FILE=$ROOT/lab/fullab/bringup_lab.yml ;;
  *) LAB_FILE=$ROOT/lab/options/$OPTION.yml
     [ -f "$LAB_FILE" ] || { echo "unknown lab option $OPTION (full, $(cd "$ROOT/lab/options" && ls *.yml | sed 's/\.yml$//' | paste -sd, -))" >&2; exit 2; } ;;
esac
[ -z "$MGMT_NET" ] || MGMT_NET=$(abspath "$MGMT_NET")
[ -z "$TOPO_IN" ] || TOPO_IN=$(abspath "$TOPO_IN")
L=$LAB_DIR; R=$L/rendered; T=$L/lab_topology_input.json; B=$L/bringup

run() {  # print, then run unless this is a dry run
  echo "+ $*"
  [ $DRY -eq 1 ] || "$@"
}

n=0; for v in EOS_USERNAME EOS_PASSWORD EOS_PASSWORD_HASH; do [ -z "${!v:-}" ] || n=$((n + 1)); done
[ $n -eq 0 ] || [ $n -eq 3 ] || { echo "set EOS_USERNAME, EOS_PASSWORD and EOS_PASSWORD_HASH together, or none" >&2; exit 2; }
if [ $DRY -eq 1 ]; then
  echo "+ check INFRAHUB_API_TOKEN is set"
  echo "+ mkdir -p $R $B"
  [ $n -eq 3 ] || echo "+ write lab user 'lab' with a random password to $L/eos.env (mode 600)"
  [ -z "$TOPO_IN" ] || [ -f "$TOPO_IN" ] || echo "+ (topology input $TOPO_IN does not exist yet)"
else
  [ -n "${INFRAHUB_API_TOKEN:-}" ] || { echo "INFRAHUB_API_TOKEN is not set" >&2; exit 1; }
  [ -z "$TOPO_IN" ] || [ -f "$TOPO_IN" ] || { echo "topology input $TOPO_IN not found" >&2; exit 1; }
  mkdir -p "$R" "$B"
  if [ $n -eq 0 ]; then
    p=$(openssl rand -hex 16)
    ( umask 077
      printf "EOS_USERNAME=lab\nEOS_PASSWORD=%s\nEOS_PASSWORD_HASH='%s'\n" "$p" "$(openssl passwd -6 "$p")" > "$L/eos.env" )
    set -a; . "$L/eos.env"; set +a
    echo "lab switch user written to $L/eos.env"
  fi
fi
cd "$ROOT"   # python -m runs the tools of this checkout

# 1. Devices, models, cables and access ports from Infrahub; the lab switches and their transforms.
run python3 -m lab.fullab.bringup fetch --lab "$LAB_FILE" --address "$INFRAHUB_ADDRESS" --token-env INFRAHUB_API_TOKEN --branch "$BRANCH" \
  --out "$L/inv.json"
run python3 -m lab.fullab.bringup targets --lab "$LAB_FILE" --inventory "$L/inv.json" --infrahub-yml .infrahub.yml --out "$L/targets.tsv"

# 2. One Infrahub render per lab switch (targets.tsv: device <tab> transform).
if [ $DRY -eq 1 ]; then
  echo "+ for each line of $L/targets.tsv: infrahubctl render <transform> device=<device> --branch $BRANCH --out $R/<device>.cfg"
else
  while IFS=$'\t' read -r dev tr; do
    infrahubctl render "$tr" "device=$dev" --branch "$BRANCH" --out "$R/$dev.cfg" > /dev/null
  done < "$L/targets.tsv"
  echo "rendered $(ls "$R" | wc -l) configs"
fi

# Infrahub is not needed past the renders; a small host may stop it here to make room for the lab.
if [ -n "${INFRAHUB_STOP:-}" ]; then run bash -c "$INFRAHUB_STOP"; fi

# 3. Topology input, FRR ISP files, lab startup-configs, containerlab topology.
if [ -n "$TOPO_IN" ]; then
  run cp "$TOPO_IN" "$T"
else
  run python3 -m lab.fullab.bringup build --lab "$LAB_FILE" --inventory "$L/inv.json" --configs-dir "$R" --out "$L" \
    ${MGMT_NET:+--mgmt-network "$MGMT_NET"}
fi
run python3 -m lab.fullab.isp_edge plan --configs-dir "$R" --topology "$T" --out "$L/isp"
run python3 -m lab.fullab.bringup prep --lab "$LAB_FILE" --topology "$T" --configs-dir "$R" --out "$L/configs"
# Lab eAPI certificates: a lab CA and a pair per cEOS under the names its render gives, bound into each node before
# its first boot (a profile that names missing files stops eAPI).
run python3 -m lab.fullab.bringup tls --lab "$LAB_FILE" --topology "$T" --configs-dir "$R" --out "$L/tls"
run python3 lab/clab_topology.py "$T" "$L"
if [ $DRY -eq 1 ]; then NAME="<lab_name>"; else NAME=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['lab_name'])" "$T"); fi
TOPO=$L/$NAME.clab.yml

# 4. Two deploy waves. A deploy that fails with containerlab's "send on closed channel" panic is retried once,
#    the retry with fewer parallel workers.
run python3 -m lab.fullab.bringup waves --lab "$LAB_FILE" --topology "$T"
deploy() {  # $1 = log name, then the extra deploy arguments
  local log=$B/$1.log; shift
  if [ $DRY -eq 1 ]; then
    echo "+ timeout $DEPLOY_TIMEOUT $CLAB deploy -t $TOPO --reconfigure${*:+ $*}"
    echo "+   on 'send on closed channel': timeout $DEPLOY_TIMEOUT $CLAB deploy -t $TOPO --reconfigure${*:+ $*} --max-workers $RETRY_WORKERS"
    return 0
  fi
  local rc=0
  timeout "$DEPLOY_TIMEOUT" $CLAB deploy -t "$TOPO" --reconfigure "$@" > "$log" 2>&1 || rc=$?
  if [ $rc -ne 0 ] && grep -q 'send on closed channel' "$log"; then
    echo "containerlab panic 'send on closed channel': one retry with --max-workers $RETRY_WORKERS"
    mv "$log" "$log.try1"; rc=0
    timeout "$DEPLOY_TIMEOUT" $CLAB deploy -t "$TOPO" --reconfigure "$@" --max-workers "$RETRY_WORKERS" > "$log" 2>&1 || rc=$?
  fi
  [ $rc -eq 0 ] || { tail -15 "$log"; echo "RESULT deploy: FAIL ($log)"; exit 1; }
}
gate() {  # wait for the nodes: Cli ready, lab flags, show version, eAPI SSL profile valid, fabric BGP Established
  local o=$B/$1; shift
  run python3 -m lab.fullab.bringup ready --lab "$LAB_FILE" --topology "$T" "$@" --out "$o"
  run python3 -m lab.fullab.bringup flags --lab "$LAB_FILE" --topology "$T" "$@" --configs-dir "$R" --out "$o"
  run python3 -m lab.fullab.bringup version --lab "$LAB_FILE" --topology "$T" "$@" --out "$o"
  run python3 -m lab.fullab.bringup tls-state --lab "$LAB_FILE" --topology "$T" "$@" --configs-dir "$R" --out "$o"
  run python3 -m lab.fullab.bringup fabric-wait --lab "$LAB_FILE" --topology "$T" "$@" --configs-dir "$R" --out "$o"
}
if [ $DRY -eq 1 ]; then W1="<wave 1 nodes of waves.json>"; else
  W1=$(python3 -c "import json,sys; print(','.join(json.load(open(sys.argv[1]))['1']))" "$L/waves.json"); fi
deploy deploy-wave1 --node-filter "$W1"
gate wave1 --wave 1
deploy deploy-all
gate all
# eAPI on every switch, verified against the lab CA (certificate and address). A report unless --require-eapi.
run python3 -m lab.fullab.bringup eapi-tls --lab "$LAB_FILE" --topology "$T" --ca "$L/tls/ca.pem" --out "$B/eapi-tls" ${REQ_EAPI:+"$REQ_EAPI"}

# 5. FRR ISP BGP sessions to the edge switches.
run python3 -m lab.fullab.isp_edge setup --out "$L/isp"

echo "lab up: topology $TOPO, renders $R, topology input $T"
