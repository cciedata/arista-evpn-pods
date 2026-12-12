#!/bin/bash
# lab bring-up on the lab host (re-runnable: destroys the previous lab first). Usage: lab-up.sh <commit>
set -euo pipefail
C=$1; W=$HOME/fullab; S=$W/src-$C; O=$W/out-$C; L=$W/lab-$C; E=$W/eos.env; B=$L/bringup
mkdir -p "$S" "$O"; [ -f "$S/lab/fullab/bringup.py" ] || tar -xzf "$W/src-$C.tgz" -C "$S"; [ -d "$O/renders" ] || tar -xzf "$W/out-$C.tgz" -C "$O"
if [ ! -f "$E" ]; then umask 077; p=$(openssl rand -hex 16)   # lab credentials: generated here, never copied off the VM
  printf "EOS_USERNAME=labprobe\nEOS_PASSWORD=%s\nEOS_PASSWORD_HASH='%s'\n" "$p" "$(openssl passwd -6 "$p")" > "$E"; umask 022; fi
set -a; . "$E"; set +a
cd "$S"   # python -m resolves the cwd first: the archived commit
T=$L/lab_topology_input.json; R=$O/renders
MS=$W/mon-stack; MP=$(python3 -c "import yaml; print(yaml.safe_load(open('lab/fullab/bringup_lab.yml'))['monitoring']['project'])")
[ -f "$MS/compose.yml" ] && docker compose --project-name "$MP" --project-directory "$MS" -f "$MS/compose.yml" down -v --remove-orphans > "$W/mon-down.log" 2>&1 || true
timeout 600 containerlab destroy -t "$L/fullab.clab.yml" --cleanup > "$W/destroy.log" 2>&1 || true
rm -rf "$L"; mkdir -p "$L" "$B"; cp "$O/lab/lab_topology_input.json" "$T"
python3 -m lab.fullab.bringup prep --topology "$T" --configs-dir "$R" --out "$L/configs" | sed 's/^/STAGE prep /'
python3 -m lab.fullab.isp_edge plan --configs-dir "$R" --topology "$T" --out "$L/isp" | sed 's/^/STAGE isp-plan /'
python3 lab/clab_topology.py "$T" "$L" > "$B/clab_topology.txt"
NC=$(python3 -c "import json,sys; d=json.load(open(sys.argv[1])); print(sum(n['kind']=='arista_ceos' for n in d['nodes']), len(d['nodes']))" "$T")
echo "STAGE nodes cEOS/all $NC"
# Fail-fast staged deploy. Wave 1 = both border pods + pod A + their super-spines (containerlab deploy
# --node-filter, flag present in 0.68.0 deploy --help). Wave 2 = the full topology with --reconfigure: containerlab
# documents --node-filter only for one deploy (links to filtered-out nodes are ignored; adding nodes to a running lab is
# not documented), so wave 2 re-deploys every node and the result is identical to one full deploy. destroy and the traffic
# re-deploy keep working on the one full topology file. Cost: wave 1 boots twice (its boot time is recorded).
python3 -m lab.fullab.bringup waves --topology "$T" | sed 's/^/STAGE /'
W1=$(python3 -c "import json,sys; print(','.join(json.load(open(sys.argv[1]))['1']))" "$L/waves.json")
diag(){ # $1 = ready.json or fabric_wait.json of the failed gate: dump up to 5 failing nodes (no vrf keyword on interface brief)
  for n in $(python3 -c "
import json,sys; d=json.load(open(sys.argv[1]))
bad=[k for k,v in d.items() if not v['ready']] if 'bad' not in d else sorted({b.split(':')[0] for b in d['bad']})
print('\n'.join(bad[:5]))" "$1" 2>/dev/null || true); do
    { for c in "show version" "show ip interface brief" "show vrf" "show bgp evpn summary" "show ip bgp summary"; do
        echo "## $c"; timeout 30 docker exec clab-fullab-$n Cli -p 15 -c "$c" 2>&1 || true; done
      echo "## logs"; docker logs clab-fullab-$n 2>&1 | tail -30; } > "$B/diag-$2-$n.txt" 2>&1 || true; done; }
gate(){ # $1 = wave tag (1 or all), $2... = --wave 1 or nothing; t0 = deploy start of this wave
  local w=$1; shift; local o=$B/wave-$w; mkdir -p "$o"
  python3 -m lab.fullab.bringup ready --topology "$T" "$@" --out "$o" | sed "s/^/STAGE wave $w /" || { diag "$o/ready.json" "w$w"; echo "STAGE wave $w FAIL: docker exec Cli not ready (diag-w$w-*.txt)"; return 1; }
  echo "STAGE wave $w boot to all Cli-ready $(( $(date +%s) - t0 )) s"
  python3 -m lab.fullab.bringup flags --topology "$T" "$@" --configs-dir "$R" --out "$o" | sed "s/^/STAGE wave $w /"
  python3 -m lab.fullab.bringup version --topology "$T" "$@" --out "$o" | sed "s/^/STAGE wave $w /" || { echo "STAGE wave $w FAIL: Cli show version"; return 1; }
  python3 -m lab.fullab.bringup eapi --topology "$T" "$@" --out "$o" | sed "s/^/STAGE wave $w /" || true   # information only (HTTP 000 in the lab)
  python3 -m lab.fullab.bringup fabric-wait --topology "$T" "$@" --configs-dir "$R" --out "$o" | sed "s/^/STAGE wave $w /" || { diag "$o/fabric_wait.json" "w$w"; echo "STAGE wave $w FAIL: fabric sessions not Established (diag-w$w-*.txt)"; return 1; }
  echo "STAGE wave $w fabric Established $(( $(date +%s) - t0 )) s"
  free -m | awk -v w=$w '/Mem/{print "STAGE wave "w" mem used "$3" MB of "$2", available "$7}'
  docker ps -q --filter "name=clab-fullab-" | wc -l | awk -v w=$w '{print "STAGE wave "w" containers running "$1}'; }
t0=$(date +%s); free -m | awk '/Mem/{print "STAGE mem before used "$3" MB of "$2}'
rc=0; timeout 2400 containerlab deploy -t "$L/fullab.clab.yml" --reconfigure --node-filter "$W1" > "$B/deploy-w1.log" 2>&1 || rc=$?
echo "STAGE wave 1 deploy rc=$rc $(( $(date +%s) - t0 )) s"; [ $rc -eq 0 ] || { tail -15 "$B/deploy-w1.log"; echo "RESULT wave-1: FAIL"; exit 1; }
gate 1 --wave 1 || { echo "RESULT wave-1: FAIL"; exit 1; }
t0=$(date +%s)
rc=0; timeout 2400 containerlab deploy -t "$L/fullab.clab.yml" --reconfigure > "$B/deploy-all.log" 2>&1 || rc=$?
echo "STAGE wave 2 (full topology) deploy rc=$rc $(( $(date +%s) - t0 )) s"; [ $rc -eq 0 ] || { tail -15 "$B/deploy-all.log"; echo "RESULT wave-2: FAIL"; exit 1; }
gate all || { echo "RESULT wave-2: FAIL"; exit 1; }
echo "STAGE lab up to fabric Established $(( $(date +%s) - t0 )) s"
# Monitoring stack (role monitoring_stack, live targets) on the lab management bridge: gNMIc / Prometheus / blackbox /
# Grafana at their rendered addresses of the monitoring subnet, targets = the lab cEOS at their lab addresses. A deploy
# failure is recorded (STAGE monitoring) and fails the MON rows, not the lab bring-up.
( set -euo pipefail; . "$O/mon.env"; SEC=$W/sec; mkdir -p "$SEC"; chmod 700 "$SEC"
  NET=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['mgmt']['network'])" "$T")
  python3 -c "import os,sys; from pathlib import Path; from monitoring import env; env.write_env(Path(sys.argv[1]), os.environ['EOS_USERNAME'], os.environ['EOS_PASSWORD'])" "$SEC" > /dev/null
  [ -f "$W/grafana.pw" ] || { umask 077; openssl rand -hex 16 > "$W/grafana.pw"; }; export GRAFANA_ADMIN_PASSWORD=$(cat "$W/grafana.pw")
  cat > "$W/mon-inv.yml" <<INV
all:
  children:
    monitoring:
      hosts:
        fullablab:
          ansible_connection: local
          ansible_python_interpreter: "{{ ansible_playbook_python }}"
          monitoring_stack_rendered_dir: "$O/mon"
          monitoring_stack_targets_file: "$O/mon/targets.yaml"
          monitoring_stack_probe_targets_file: "$O/mon/probe-targets.yml"
          monitoring_stack_env_file: "$SEC/gnmic.env"
          monitoring_stack_dir: "$MS"
          monitoring_stack_network: "$NET"
          monitoring_stack_project: "$MP"
          monitoring_stack_gnmic_image: "$GNMIC_IMAGE"
          monitoring_stack_prometheus_image: "$PROM_IMAGE"
          monitoring_stack_blackbox_image: "$BB_IMAGE"
          monitoring_stack_grafana_image: "$GRAFANA_IMAGE"
          monitoring_stack_grafana_admin_password: "{{ lookup('ansible.builtin.env', 'GRAFANA_ADMIN_PASSWORD') }}"
          monitoring_stack_live_targets: true
INV
  export ANSIBLE_NOCOLOR=1 ANSIBLE_HOST_KEY_CHECKING=False PATH="$HOME/.local/bin:/usr/local/bin:$PATH"
  timeout 2400 uv run -q --no-project --with ansible-core ansible-playbook -i "$W/mon-inv.yml" ansible/monitoring.yml > "$B/monitoring-deploy.txt" 2>&1
) && echo "STAGE monitoring deployed (role run rc 0, live targets) $(( $(date +%s) - t0 )) s" || echo "STAGE monitoring FAIL (bringup/monitoring-deploy.txt: $(grep -m1 -E 'fatal|FAILED' "$B/monitoring-deploy.txt" 2>/dev/null | cut -c1-160 || true))"
free -m | awk '/Mem/{print "STAGE mem after used "$3" MB of "$2", available "$7}'
docker stats --no-stream --format '{{.Name}} {{.MemUsage}}' > "$B/docker-stats.txt" 2>&1 || true
python3 -c "
import re,sys
t=0
for l in open(sys.argv[1]):
    m=re.search(r'clab-fullab-\S+ ([0-9.]+)(MiB|GiB)',l)
    if m: t+=float(m.group(1))*(1024 if m.group(2)=='GiB' else 1)
print(f'STAGE container memory total {t/1024:.1f} GiB')" "$B/docker-stats.txt" || true
docker system df > "$B/docker-df.txt" 2>&1 || true; df -BG --output=used,size / | tail -1 | awk '{print "STAGE disk used "$1" of "$2}'
printf '{"commit": "%s", "topology": "%s", "renders": "%s", "up_utc": "%s"}\n' "$C" "$T" "$R" "$(date -u +%FT%TZ)" > "$W/lab-up.json"
echo "LABUP PASS"
