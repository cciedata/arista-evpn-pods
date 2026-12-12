#!/usr/bin/env bash
# Stop and remove the containerlab cEOS lab that lab/up.sh built.
#
# Usage: lab/down.sh --lab-dir DIR [--dry-run]
#
# Destroys the lab from its own topology file with --cleanup, removes the lab management network if it is still
# there, and fails if a container of this lab is left. Containers of other labs on the host are not counted. Then the
# lab eAPI private keys (every file in <lab dir>/tls/<node>/keys, written by lab/up.sh) are removed. The rest of the lab
# directory is kept: cEOS leaves root-owned files in it, so remove it as root if you need the space.
# Environment: CLAB = containerlab command (default "containerlab"; for example "sudo containerlab");
#              DOCKER = docker command (default "docker"; for example "sudo docker").
HELP_LINES=11
set -euo pipefail

LAB_DIR=""
DRY=0
usage() { sed -n "2,${HELP_LINES}p" "$0"; }
while [ $# -gt 0 ]; do
  case "$1" in
    --lab-dir) [ $# -ge 2 ] && [ -n "$2" ] || { echo "--lab-dir needs a value" >&2; usage >&2; exit 2; }
               LAB_DIR=$2; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done
[ -n "$LAB_DIR" ] || { echo "--lab-dir is required" >&2; usage >&2; exit 2; }
CLAB=${CLAB:-containerlab}
DOCKER=${DOCKER:-docker}
T=$LAB_DIR/lab_topology_input.json

if [ $DRY -eq 1 ]; then
  echo "+ timeout 600 $CLAB destroy -t $LAB_DIR/<lab_name>.clab.yml --cleanup"
  echo "+ $DOCKER network rm <mgmt network of $T>   (when still present)"
  echo "+ $DOCKER ps -aq --filter label=containerlab=<lab_name>   (must be empty)"
  echo "+ rm -f $LAB_DIR/tls/*/keys/*   (lab eAPI private keys; only when tls is a real directory)"
  exit 0
fi

# Refuse the root directory in any spelling before anything else.
REAL=$(cd "$LAB_DIR" 2>/dev/null && pwd -P || true)
[ -n "$REAL" ] && [ "$REAL" != "/" ] || { echo "unsafe or missing lab directory: $LAB_DIR" >&2; exit 2; }
[ -f "$T" ] || { echo "no topology input $T: is $LAB_DIR a lab directory made by lab/up.sh?" >&2; exit 1; }
NAME=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('lab_name') or '')" "$T")
NET=$(python3 -c "import json,sys; print((json.load(open(sys.argv[1])).get('mgmt') or {}).get('network') or '')" "$T")
[ -n "$NAME" ] && [ -n "$NET" ] || { echo "no lab_name or mgmt network in $T" >&2; exit 1; }
timeout 600 $CLAB destroy -t "$LAB_DIR/$NAME.clab.yml" --cleanup
if $DOCKER network inspect "$NET" > /dev/null 2>&1; then $DOCKER network rm "$NET" > /dev/null; fi
left=$($DOCKER ps -aq --filter "label=containerlab=$NAME" | wc -l)
[ "$left" -eq 0 ] || { echo "RESULT down: FAIL ($left containers of lab $NAME left)"; exit 1; }
# Lab eAPI private keys: only regular files directly under <lab dir>/tls/<node>/keys, never through a symlink.
if [ -d "$REAL/tls" ] && [ ! -L "$REAL/tls" ]; then
  k=0; bad=0
  for f in "$REAL"/tls/*/keys/* "$REAL"/tls/*/keys/.[!.]* "$REAL"/tls/*/keys/..?*; do
    [ -f "$f" ] && [ ! -L "$f" ] && [ ! -L "$(dirname "$f")" ] && [ ! -L "$(dirname "$(dirname "$f")")" ] || continue
    if rm -f -- "$f"; then k=$((k + 1)); else bad=$((bad + 1)); fi
  done
  echo "lab private keys removed: $k"
  [ $bad -eq 0 ] || echo "WARNING: $bad lab private keys not removed (permissions); remove $REAL/tls as root"
elif [ -e "$REAL/tls" ]; then
  echo "WARNING: $REAL/tls is not a plain directory; lab private keys not removed"
fi
echo "RESULT down: PASS"
