"""Border post-checks in the real topology, peers present.

A thin wrapper over the fabric post-check (lab/checks: intent.expected_checks, eos_checks.check_device, the lab-only /
single-box split): it runs the lab-only checks (BGP underlay / overlay / numbered peers Established, BFD, VTEPs learned
per `domain remote`, ethernet segments, VRF routes learned over BGP) against every border device of the lab, and only
those whose peer is in the lab. The intent is built from the rendered configs of the lab cEOS nodes alone, so VTEP,
ES-member and remote-route expectations name lab devices only. A numbered peer is present when its address is on a
lab cEOS interface (rendered config) or is the rendered ISP neighbor of an FRR ISP node linked to the device
(isp_edge.isp_sessions); an unnumbered underlay session when its interface links to a lab cEOS. A check without its
peer in the lab is listed as absent (count + ids), never run and never a PASS.

  python3 -m lab.fullab.border_checks plan --configs-dir DIR --topology lab_topology_input.json --out OUT [--only D ...]
  python3 -m lab.fullab.border_checks run --out OUT [--insecure]
  python3 -m lab.fullab.border_checks verdict --out OUT

plan writes OUT/border_plan.json. run applies the lab flags to every lab cEOS, then reads the border devices over eAPI
until every present check passes or checks.settle_s runs out (sessions come up after config: re-read, never relax),
and writes OUT/border_checks.json (every attempt's summary, the last results) and OUT/raw/. Output: SUMMARY: PASS|FAIL
rows per device and check type, RESULT BORDER:, RESULT: PASS|FAIL. Exit 0 only on PASS. Credentials: EOS_USERNAME /
EOS_PASSWORD.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import re
import subprocess
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from lab.checks.eos_checks import check_device  # noqa: E402
from lab.checks.intent import build_intent, expected_checks, norm_iface, on_single_box, pod_of  # noqa: E402
from lab.checks.run import summary  # noqa: E402
from lab.fullab import failure_domain as F  # noqa: E402
from lab.fullab.isp_edge import iface_addrs, isp_sessions  # noqa: E402

LAB = ROOT / "lab/fullab/border_lab.yml"


# ---------------------------------------------------------------- plan (pure)

def lab_addresses(configs: dict[str, str]) -> dict[str, str]:
    """{address: device} of every rendered interface address of the lab cEOS nodes."""
    out = {}
    for d, text in configs.items():
        for a in iface_addrs(text).values():
            for cidr in a.values():
                out[str(ipaddress.ip_interface(cidr).ip)] = d
    return out


def ceos_links(topo: dict) -> set[tuple[str, str]]:
    """{(device, EOS interface)} of every link end whose other end is a lab cEOS node."""
    kind = {n["name"]: n["kind"] for n in topo["nodes"]}
    out = set()
    for ln in topo["links"]:
        a, b = ln["a"], ln["b"]
        if kind.get(a["node"]) == "arista_ceos" and kind.get(b["node"]) == "arista_ceos":
            out |= {(a["node"], norm_iface(a["interface"])), (b["node"], norm_iface(b["interface"]))}
    return out


def lab_links(topo: dict) -> set[tuple[str, str]]:
    """{(device, EOS interface)} of every link end of the lab topology (the other end any lab node)."""
    return {(e["node"], norm_iface(e["interface"])) for ln in topo["links"] for e in (ln["a"], ln["b"])}


def _norm(ip: str) -> str:
    return str(ipaddress.ip_address(ip))


def peer_present(c: dict, addrs: dict[str, str], links: set, isp_ips: dict[str, set],
                 any_links: set = frozenset()) -> tuple[bool, str]:
    """(present, why) for one lab-only check. A connected SVI route needs a live member port in its VLAN: a standalone
    switchport or a port-channel member carrying the VLAN with a link to a lab node (any kind)."""
    t = c["type"]
    if t == "vrf-route":
        ports = list(c.get("vlan_ports") or []) + list(c.get("lag_ports") or [])
        ok = any((c["node"], p) in any_links for p in ports)
        return ok, "" if ok else f"no port of VLAN {c.get('vlan')} ({', '.join(ports) or 'none'}) has a link in the lab"
    if t == "bgp-underlay" or (t == "bfd" and c["scope"] == "underlay"):
        ok = (c["node"], c["iface"]) in links
        return ok, "" if ok else f"{c['iface']} has no link to a lab cEOS"
    if t in ("bgp-overlay", "bgp-peer", "bfd"):
        ip = _norm(c["peer"])
        if ip in addrs and addrs[ip] != c["node"]:
            return True, ""
        if ip in isp_ips.get(c["node"], set()):
            return True, ""
        return False, f"peer {c['peer']} is on no lab node"
    if t == "esi":
        if not c["members"]:
            return False, "no other member of the ethernet segment in the lab"
        ports = list(c.get("member_ports") or [])
        if not any((c["node"], p) in any_links for p in ports):   # the ES needs its attached device (lab: FW1A/B absent)
            return False, f"no member port of {c['intf']} ({', '.join(ports) or 'none'}) has a link in the lab"
    return True, ""


EVPN_LEARNED = frozenset({"vtep", "vtep-l3", "esi", "vrf-route-remote"})  # learned over the EVPN overlay


def build_plan(configs: dict[str, str], topo: dict, lab: dict, only: list[str] | None = None) -> dict:
    ceos = {n["name"]: n for n in topo["nodes"] if n["kind"] == "arista_ceos"}
    missing = sorted(set(ceos) - set(configs))
    if missing:
        raise ValueError(f"lab cEOS nodes without a rendered config: {missing}")
    lab_cfg = {d: configs[d] for d in ceos}
    intent = build_intent(lab_cfg)
    rx = re.compile(lab["border_pod_regex"])
    border = sorted(d for d in ceos if rx.search(pod_of(d)))
    if not border:
        raise ValueError(f"no lab cEOS in a pod matching {lab['border_pod_regex']}")
    if only:
        if set(only) - set(border):
            raise ValueError(f"--only {sorted(set(only) - set(border))}: not border devices of the lab {border}")
        border = sorted(only)
    nomgmt = [d for d in border if "mgmt_ipv4" not in ceos[d]]
    if nomgmt:
        raise ValueError(f"border devices without a management address in the topology input: {nomgmt}")
    addrs, links, any_links = lab_addresses(lab_cfg), ceos_links(topo), lab_links(topo)
    isp_ips: dict[str, set] = defaultdict(set)
    for s in isp_sessions(lab_cfg, topo, lab):
        isp_ips[s["edge"]].add(s["isp_ip"])
    checks, absent = [], []
    exp = expected_checks(intent)
    no_lab = sorted(d for d in border if not any(c["node"] == d and not on_single_box(c) for c in exp))
    for c in exp:
        if c["node"] not in border or on_single_box(c):
            continue        # the same per-check split as the single-box recording verdict
        ok, why = peer_present(c, addrs, links, isp_ips, any_links)
        (checks if ok else absent).append(c if ok else {"id": c["id"], "why": why})
    overlay = {c["node"] for c in checks if c["type"] == "bgp-overlay"}
    for c in [c for c in checks if c["type"] in EVPN_LEARNED and c["node"] not in overlay]:
        checks.remove(c)    # nothing is learned over EVPN without an overlay session to a lab node
        absent.append({"id": c["id"], "why": "no EVPN overlay session of the device has its peer in the lab"})
    return {"border": border, "checks": checks, "absent": absent, "no_lab_intent": no_lab,
            "intent": {d: {"problems": intent[d]["problems"]} for d in border},
            "targets": {d: ceos[d]["mgmt_ipv4"] for d in border},
            "container_prefix": lab["container_prefix"].format(lab_name=topo["lab_name"]), "ceos": sorted(ceos)}


# ---------------------------------------------------------------- verdict (pure)

def rows(plan: dict, results: list[dict]) -> list:
    """One row per border device and check type (PASS when every check of the group passes), plus one per device
    that has no present check (nothing proven there = FAIL), except a device with no lab-only check in its intent,
    which is a RECORD row (not a PASS: a set of such devices alone has zero checks and F.verdict needs one PASS)."""
    by: dict = defaultdict(list)
    for r in results:
        by[(r["node"], r["type"])].append(r)
    out = []
    for d in plan["border"]:
        groups = sorted(t for (n, t) in by if n == d)
        n_abs = sum(1 for a in plan["absent"] if a["id"].startswith(d + ":"))
        if not groups and not n_abs and d in plan.get("no_lab_intent", []):
            out.append(F.row(f"BORDER {d}: no lab-only check in its intent (no BGP, VXLAN or ES rendered)", None,
                             "0 expected, 0 present, 0 absent"))
        elif not groups:
            out.append(F.row(f"BORDER {d}: at least one lab-only check with its peer in the lab", False,
                             f"0 present, {n_abs} absent"))
        for t in groups:
            rs = by[(d, t)]
            bad = [r for r in rs if r["result"] != "PASS"]
            out.append(F.row(f"BORDER {d} {t}", not bad,
                             f"{len(rs) - len(bad)}/{len(rs)} PASS" + (f"; {bad[0]['result']} {bad[0]['check']} -> "
                                                                     f"{bad[0]['seen']}" if bad else "")))
    want = {c["id"] for c in plan["checks"]}
    got = {r["id"] for r in results}
    if want - got:
        out.append(F.row("BORDER every planned check has a result", False, f"missing {sorted(want - got)[:5]}"))
    return out


def judge(out: Path) -> tuple[list[str], bool]:
    plan = json.loads((out / "border_plan.json").read_text())
    rec = json.loads((out / "border_checks.json").read_text())
    if rec.get("error"):
        return F.verdict({"BORDER": [F.row("BORDER run completed", False, rec["error"][:300])]})
    lines, ok = F.verdict({"BORDER": rows(plan, rec["results"])})
    return [f"SUMMARY: RECORD BORDER absent peers (not run): {len(plan['absent'])}"] + lines, ok


# ---------------------------------------------------------------- live run

def read_all(t, plan: dict, workers: int) -> list[dict]:
    by = defaultdict(list)
    for c in plan["checks"]:
        by[c["node"]].append(c)
    devs = sorted(by)
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(devs) or 1))) as ex:
        parts = list(ex.map(lambda d: check_device(t, d, by[d], {"problems": plan["intent"][d]["problems"]}), devs))
    return [r for p in parts for r in p]


def poll(t, plan: dict, C: dict, now=time.monotonic, sleep=time.sleep) -> dict:
    """Re-read until every present check passes or settle_s runs out; every attempt's counts are kept."""
    t0, attempts = now(), []
    while True:
        res = read_all(t, plan, C["max_workers"])
        attempts.append({"s": round(now() - t0, 1), **summary(res)})
        if all(r["result"] == "PASS" for r in res) or now() - t0 > C["settle_s"]:
            return {"attempts": attempts, "results": res}
        sleep(C["poll_s"])


def run(out: Path, lab: dict, insecure: bool, transport: str = "docker") -> int:
    from lab.eos_transport import lab_transport
    C = lab["checks"]
    plan = json.loads((out / "border_plan.json").read_text())
    rec: dict = {"time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        rec["lab_flags"] = F.lab_flags(F.Docker(plan["container_prefix"], out / "raw" / "docker.jsonl"), plan, lab)
        t = lab_transport(transport, plan["targets"], plan["container_prefix"], C["timeout_s"], out / "raw", insecure)
        rec.update(poll(t, plan, C))
        print(f"SUMMARY: BORDER {len(rec['attempts'])} read(s), last after {rec['attempts'][-1]['s']} s: {rec['attempts'][-1]}")
    except (RuntimeError, subprocess.SubprocessError) as e:
        rec["error"] = f"{type(e).__name__}: {e}"[:400]
    (out / "border_checks.json").write_text(json.dumps(rec, indent=1))
    lines, ok = judge(out)
    print("\n".join(lines))
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=["plan", "run", "verdict"])
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--lab", type=Path, default=LAB)
    ap.add_argument("--configs-dir", type=Path)
    ap.add_argument("--topology", type=Path, help="lab topology input JSON (lab/contracts/lab_topology_input.md)")
    ap.add_argument("--only", nargs="+", help="plan: read only these border devices (the others stay lab peers)")
    ap.add_argument("--insecure", action="store_true")
    ap.add_argument("--transport", choices=["docker", "eapi"], default="docker", help="docker exec Cli (default: eAPI on Management1 never answered on cEOS) or eAPI")
    a = ap.parse_args(argv)
    lab = F.load_lab(a.lab)
    if a.action == "plan":
        if not (a.configs_dir and a.topology):
            ap.error("plan needs --configs-dir and --topology")
        try:
            plan = build_plan(F.load_configs(a.configs_dir), json.loads(a.topology.read_text()), lab, a.only)
        except (ValueError, KeyError) as e:
            print(f"ERROR {type(e).__name__}: {e}", file=sys.stderr)
            return 2
        a.out.mkdir(parents=True, exist_ok=True)
        (a.out / "border_plan.json").write_text(json.dumps(plan, indent=1))
        n = defaultdict(int)
        for c in plan["checks"]:
            n[c["type"]] += 1
        print(f"SUMMARY: plan {len(plan['border'])} border devices, {len(plan['checks'])} present checks {dict(n)}, "
              f"{len(plan['absent'])} absent")
        return 0
    if a.action == "run":
        return run(a.out, lab, a.insecure, a.transport)
    lines, ok = judge(a.out)
    print("\n".join(lines))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
