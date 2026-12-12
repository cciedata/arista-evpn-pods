"""lab traffic rows on the cEOS lab: POD-1..3, XDC-1/2, TEN-1, NS-1, MTU-1 with Linux test hosts.

  POD-1  H1<->H2, same VLAN, other leaves of pod A (EVPN L2): ping; VXLAN VNI on H1's leaf uplinks = the VLAN's L2 VNI;
         each host's MAC as a type-2 route (VLAN route-target) on the other host's leaves.
  POD-2  H1<->H3, other VLAN, same VRF (symmetric IRB): ping; VNI = the VRF's L3 VNI; H1's gateway neighbor MAC = the
         rendered virtual-router MAC; reply TTL at H1 = H3's default TTL - 2 (one routed hop per leaf).
  POD-3  H2 dual-homed (LACP bond, two members) to its ESI leaf pair: Port-Channel up on both leaves, both bond members in
         one aggregator; every H2 member renders `lacp timer` = access_lacp_rate (design JSON); the host bond runs the
         matching lacp_rate (set at bond creation / while down, read back from sysfs; not so = FAIL, no loss
         measured); the busiest member
         failed under the timed-ping meter, twice: (1) cable cut (host end of the member veth down: host slave down, leaf
         port carrier 0): loss <= failover_max_loss_ms; (2) carrier kept (EOS `shutdown`, the cEOS veth
         keeps carrier): only LACP detects
         it, loss <= 3 x the LACP interval of the rendered rate (measured loss recorded). Each time traffic moves
         to the other member (other leaf); restore: both members active again.
  XDC-1  H1 (DC1) <-> DC2 host, same VRF, routed via the DCI EVPN gateway (`domain remote`): ping; VNI = L3 VNI; outer
         destination = a DC1 DCI VTEP; the type-5 route of the DC2 subnet on H1's leaf is re-originated by a DC1 DCI (RD
         router-id and next hop of a DC1 DCI); every DCI renders the VRF with the same L3 VNI and `domain remote`.
  XDC-2  L2 only where the design stretches: stretched VLANs = the route-targets of the pod spines' extcommunity-lists
         (pod boundary RCF); none rendered = positive half RECORD. Positive: one host
         on the stretched VLAN in pod A (HS) and one in another pod of the DC carrying it (HS of that pod), same subnet:
         HS(A) pings HS(B); bridged, not routed: reply TTL = HS(B)'s default TTL, HS(A)'s ARP entry for HS(B) = HS(B)'s
         own MAC (not the anycast gateway MAC), VXLAN VNI on HS(A)'s leaf uplinks = the stretched L2 VNI; and HS(A)'s
         leaf holds a type-2 route with the stretched route-target from a pod B leaf. Each is its own line.
         Negative: no DC2 type-2 route on H1's leaf, and
         an ARP from a DC2 address on H1's VLAN id gets no reply (control: H2 -> H1 ARP answered).
  TEN-1  H1 (VRF A) and H4 (VRF B): no ping either way, H4's subnet absent from VRF A on H1's leaf, H4 reaches its own
         gateway; the designed inter-VRF path (firewall clusters) is ABSENT when no firewall is a lab node.
  NS-1   host -> border leaf -> edge -> FRR ISP: pod VRFs reach TRANSIT only through the firewall clusters (service leaf
         VRF neighbors); no firewall in the lab = ABSENT. failover_max_loss_ms missing = FAIL.
  MTU-1  H1 -> H3 across VXLAN with DF: payload for IP size = H1 leaf fabric MTU - vxlan_encap_overhead passes, one byte more
         fails (host devices set to that size + 1 so the network, not the host, refuses it).

Hosts: H1 = lab.fullab.failure_domain host A (test-host, already in the lab). H2, H3, H4 (pod A) and the DC2 host are planned
here from the renders, the deployed lab topology input and the Infrahub inventory (first free access port in the model's
port order, as lab.fullab.bringup.test_hosts). plan writes OUT/lab_topology_traffic.json (the deployed topology input plus
the hosts, groups.role traffic-host); the lab is re-deployed with it: cEOS maps only the ethN present at boot, so
a veth added to a running cEOS never becomes an EOS interface. attach then only verifies.

  python3 -m lab.fullab.traffic plan --configs-dir R --topology T --inventory INV --out OUT [--mgmt-network mon-net.json]
  python3 -m lab.fullab.traffic attach --out OUT          (verify only: hosts deployed, containers up, EOS leaf ports up)
  python3 -m lab.fullab.traffic run --out OUT --rows POD-1,POD-2 --design design.json
  python3 -m lab.fullab.traffic verdict --out OUT [--rows ...] --design design.json
  python3 -m lab.fullab.traffic xdc2-preproof --container C --out OUT   (one FRR container, privileged)
  python3 -m lab.fullab.traffic meter --host NODE --dst IP --interval-ms 10 --seconds 30 [--prefix clab-fullab-]

Output: SUMMARY: <status> <row> <check>: detail, RESULT <row>: PASS|FAIL|ABSENT, RESULT: PASS|FAIL. Exit 0 only when every
requested row is PASS. Row = FAIL if a check FAILs, else ABSENT if a check is ABSENT, else PASS (at least one PASS).
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lab.checks.intent import _blocks, norm_iface, parse_config, pod_of  # noqa: E402
from lab.clab_topology import clab_interface, validate  # noqa: E402
from lab.fullab import failure_domain as F  # noqa: E402

LAB = Path(__file__).with_name("traffic_lab.yml")
ROWS = ("POD-1", "POD-2", "POD-3", "XDC-1", "XDC-2", "TEN-1", "NS-1", "MTU-1")
OVERHEAD_KEY = "vxlan_encap_overhead"   # FabricDesign attribute: fabric MTU - this = largest inner IP packet
LOSS_KEY = "failover_max_loss_ms"   # FabricDesign attribute
# Route-targets are only in routeDetail.extCommunities, which 4.36.2F sends only in the `detail` reply (seen in the
# intra-pod and failure-domain lab tests): every EVPN read that needs RTs uses the detail form.
T2_CMD = "show bgp evpn route-type mac-ip {mac} detail"
T2_ALL_CMD = "show bgp evpn route-type mac-ip detail"
T5_CMD = "show bgp evpn route-type ip-prefix {prefix} detail"
# POD-3 member failure = a cable cut: the HOST end of the member veth is set down, so the leaf end (the cEOS ethN behind
# the EOS port) loses carrier and EOS sees the port go not-connected, while the host bond loses that slave at once.
# Not the leaf end: EOS owns the admin state of its kernel ports and set eth1 back up within ~0.1 s in the lab (H2 eth2
# carrier 1 at +0.07 s, 22 echoes lost, EOS +2 link status changes). Not an EOS `shutdown`: the veth keeps
# carrier on cEOS, so the host only fails over on the LACP timeout.
# POD-3 carrier-keeping member failure: EOS `shutdown` of the member on cEOS keeps the veth carrier on
# the host, so only LACP detects it (a cable / patch-panel / transceiver fault that keeps link).
RATE_KEY = "access_lacp_rate"       # FabricDesign attribute
# IEEE 802.1AX: fast_periodic_time 1 s, slow_periodic_time 30 s; short/long timeout = 3 x the periodic time. EOS 4.36.2F
# `lacp timer fast|normal` (Port Channels and LACP: fast = received every second, normal = 30 s once synchronized,
# timeout = 3 x). Protocol constants, not design values: the rate itself comes from the render / design JSON.
LACP_INTERVAL_S = {"fast": 1, "normal": 30}
LACP_TIMEOUT_MULT = 3
HOST_LACP_RATE = {"fast": "fast", "normal": "slow"}   # EOS `lacp timer` keyword -> Linux bond lacp_rate
MEMBER_DOWN = "ip link set {iface} down"
MEMBER_UP = "ip link set {iface} up"
CEOS, LINUX = "arista_ceos", "linux"


def load_lab(path: Path = LAB) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


# ---------------------------------------------------------------- render facts (pure)

def facts_of(configs: dict[str, str]) -> dict[str, dict]:
    """failure_domain.leaf_facts plus esi_info (Port-Channel of each ESI), the fabric MTU (first routed uplink mtu),
    SVI MTUs and whether the config has an EVPN `domain remote` peer group (DCI gateway)."""
    out = {}
    for d, t in configs.items():
        f = F.leaf_facts(t)
        f["esi_info"] = parse_config(t)["esi_info"]
        f["mtu"], f["svi_mtu"], f["domain_remote"] = {}, {}, False
        for head, body in _blocks(t):
            if head.startswith("interface "):
                name = norm_iface(head.split()[1])
                m = next((int(b.split()[1]) for b in body if re.fullmatch(r"mtu \d+", b)), None)
                if m:
                    f["mtu"][name] = m
                    if name.startswith("Vlan"):
                        f["svi_mtu"][int(name[4:])] = m
            if head.startswith("interface "):
                lt = next((b.split()[2] for b in body if re.fullmatch(r"lacp timer \S+", b)), None)
                if lt:
                    f.setdefault("lacp_timer", {})[name] = lt          #
            if head.startswith("router bgp "):
                f["domain_remote"] = any(re.fullmatch(r"neighbor \S+ domain remote", b) for b in body)
        f.setdefault("lacp_timer", {})
        out[d] = f
    return out


def stretched_rts(facts: dict, spines: list[str]) -> list[str]:
    return sorted({rt for d in spines for lst in facts[d]["extcomm"].values() for rt in lst})


def fabric_mtu(f: dict) -> int | None:
    m = sorted({f["mtu"].get(i) for i in f["routed_ifaces"] if f["mtu"].get(i)})
    return m[0] if m else None


# ---------------------------------------------------------------- plan (pure)

def _role(topo_node: dict) -> str | None:
    return (topo_node.get("groups") or {}).get("role")


def free_ports(inv: dict, topo: dict, leaf: str, port_role: str) -> list[str]:
    """Access ports of `leaf` (Infrahub inventory) not cabled in Infrahub and not used by a lab link, in model order."""
    used = {(d, i) for pair in inv["cables"] for d, i in pair}
    used |= {(e["node"], norm_iface(e["interface"])) for ln in topo["links"] for e in (ln["a"], ln["b"])}
    nodes = {n["name"]: n for n in topo["nodes"]}
    order = topo["models"][nodes[leaf]["model"]]["interfaces"]
    ports = {i["name"] for i in inv["interfaces"] if i["device"] == leaf and i["role"] == port_role}
    return sorted((p for p in ports if (leaf, p) not in used and p in order), key=order.index)


def _port_vlans(f: dict, port: str) -> tuple[dict, dict | None]:
    member = f["members"].get(port)
    allowed = set(f["trunk"].get(member["pc"] if member else port, []))
    return {v: s for v, s in f["svi"].items() if v in allowed}, member


def _esi_of(f: dict, pc: str) -> str | None:
    return next((e for e, i in f["esi_info"].items() if i["intf"] == pc), None)


def _pc_of_esi(f: dict, esi: str) -> str | None:
    return (f["esi_info"].get(esi) or {}).get("intf")


def _addr(cidr_gw: str, prefixlen: int, off: int) -> str:
    return F._offset(f"{cidr_gw}/{prefixlen}", off)


def _host(name, pod, links, f, vlan, vrf, lab, off=None) -> dict:
    s = f["svi"][vlan]
    gw, plen = s["cidr"].split("/")[0], ipaddress.ip_interface(s["cidr"]).network.prefixlen
    bond = lab["host_bond"] if any(f_["lacp"] for f_ in links) else None
    dev = f"{bond or links[0]['iface']}.{vlan}"
    return {"name": name, "pod": pod, "links": links, "vlan": vlan, "vrf": vrf, "gw": gw, "prefixlen": plen,
            "subnet": str(ipaddress.ip_interface(s["cidr"]).network),
            "ip": _addr(gw, plen, lab["host_offset"] if off is None else off), "bond": bond, "dev": dev,
            "l2vni": f["l2_vnis"].get(vlan), "l3vni": f["vrf_vnis"].get(vrf), "lacp_rate": host_lacp_rate(links)}


def host_lacp_rate(links: list[dict]) -> str | None:
    """Linux bond lacp_rate matching the rendered `lacp timer` of the host's leaf members: the host
    asks its partner (the leaf) for the same PDU rate, so a carrier-keeping failure is detected on the host side too.
    None when no member renders a timer (bond keeps the kernel default); refuses members with different timers."""
    rates = {x.get("lacp_timer") for x in links if x.get("lacp")}
    if not rates or rates == {None}:
        return None
    if len(rates) != 1 or None in rates or next(iter(rates)) not in HOST_LACP_RATE:
        raise ValueError(f"host members render different or unknown lacp timers {sorted(map(str, rates))}")
    return HOST_LACP_RATE[next(iter(rates))]


def _link(f, leaf, port, iface) -> dict:
    return {"leaf": leaf, "leaf_iface": port, "eos_iface": port, "iface": iface, "lacp": port in f["members"],
            "pc": (f["members"].get(port) or {}).get("pc"), "lacp_timer": f["lacp_timer"].get(port)}


def link_problems(hosts: dict, configs: dict[str, str], topo: dict) -> list[str]:
    """Each host link: the leaf is a lab cEOS, eos_iface is an interface block of the leaf's render and an entry of its
    model's port list, and eth = the cEOS kernel name of eos_iface by the model mapping (EosIntfMapping.json: eth(N+1) =
    entry N, lab/clab_topology.py). Empty = consistent."""
    nodes = {n["name"]: n for n in topo["nodes"]}
    out = []
    for k, h in sorted(hosts.items()):
        for x in h["links"]:
            n = nodes.get(x["leaf"])
            if not n or n["kind"] != CEOS:
                out.append(f"{h['name']}: leaf {x['leaf']} is not a lab cEOS")
                continue
            ifs = topo["models"][n["model"]]["interfaces"]
            if x.get("eos_iface") not in ifs:
                out.append(f"{h['name']}: {x['leaf']} {x.get('eos_iface')} not in model {n['model']} ports")
                continue
            if not re.search(rf"(?m)^interface {re.escape(x['eos_iface'])}$", configs.get(x["leaf"], "")):
                out.append(f"{h['name']}: {x['leaf']} render has no interface {x['eos_iface']}")
            if x.get("eth") != clab_interface(topo, n, x["eos_iface"]):
                out.append(f"{h['name']}: {x['leaf']} {x['eos_iface']} eth {x.get('eth')} != mapping "
                           f"{clab_interface(topo, n, x['eos_iface'])}")
    return out


def deployed_links(topo: dict, role: str) -> dict[str, list[tuple[str, str, str]]]:
    """{host: sorted [(leaf, EOS interface, host interface)]} of the nodes with groups.role = role in the topology."""
    hs = {n["name"] for n in topo["nodes"] if _role(n) == role}
    out: dict = {}
    for ln in topo["links"]:
        for me, other in ((ln["a"], ln["b"]), (ln["b"], ln["a"])):
            if me["node"] in hs:
                out.setdefault(me["node"], []).append((other["node"], norm_iface(other["interface"]), me["interface"]))
    return {h: sorted(v) for h, v in out.items()}


def build_plan(configs: dict[str, str], topo: dict, inv: dict, lab: dict, mgmt_reserved=()) -> dict:
    """Hosts and per-row facts. A host that cannot be placed is recorded in absent{} (its rows report ABSENT).
    Placement runs on the topology without this script's hosts, so a lab re-deployed with them gives the same
    plan; the deployed links and addresses must then equal the planned ones (deployed=True), else ValueError."""
    full = topo
    mine = {n["name"] for n in topo["nodes"] if _role(n) == lab["host_role"]}
    topo = {**topo, "nodes": [n for n in topo["nodes"] if n["name"] not in mine],
            "links": [ln for ln in topo["links"] if ln["a"]["node"] not in mine and ln["b"]["node"] not in mine]}
    fl = F.load_lab()
    fd = F.build_plan(configs, topo, fl)
    h1 = fd["host_a"]
    facts = facts_of(configs)
    nodes = {n["name"]: n for n in topo["nodes"]}
    inv_dev = {d["name"]: d for d in inv["devices"]}
    leaf1, vlan1, vrf1 = h1["leaf"], h1["vlan"], fd["vrf"]
    f1 = facts[leaf1]
    pod_a = pod_of(leaf1)
    site_a = inv_dev[leaf1]["site"]
    lr, pr = lab["leaf_role"], lab["port_role"]
    leaves_a = sorted(n for n, x in nodes.items() if x["kind"] == CEOS and _role(x) == lr and pod_of(n) == pod_a
                      and n in facts)
    absent, hosts = {}, {}
    ifs = lab["host_ifaces"]

    def partner(leaf, esi):
        return sorted(d for d in leaves_a if d != leaf and esi in facts[d]["esis"])

    esi1 = _esi_of(f1, (f1["members"].get(h1["leaf_iface"]) or {}).get("pc") or "")
    pair1 = {leaf1, *(partner(leaf1, esi1) if esi1 else [])}
    # H2: a free port on a leaf outside H1's ESI pair whose Port-Channel ESI has a partner leaf with a free member
    for leaf in [d for d in leaves_a if d not in pair1]:
        found = None
        for p in free_ports(inv, topo, leaf, pr):
            va, mem = _port_vlans(facts[leaf], p)
            esi = _esi_of(facts[leaf], mem["pc"]) if mem else None
            if vlan1 not in va or not esi:
                continue
            for other in partner(leaf, esi):
                if other in pair1:
                    continue
                opc = _pc_of_esi(facts[other], esi)
                q = next((x for x in free_ports(inv, topo, other, pr) if (facts[other]["members"].get(x) or {}).get("pc") == opc), None)
                if q and vlan1 in _port_vlans(facts[other], q)[0]:
                    found = (leaf, p, other, q, esi)
                    break
            if found:
                break
        if found:
            leaf, p, other, q, esi = found
            links = [_link(facts[leaf], leaf, p, ifs[0]), _link(facts[other], other, q, ifs[1])]
            hosts["h2"] = {**_host(lab["names"]["h2"].format(pod=pod_a), pod_a, links, facts[leaf], vlan1, vrf1, lab),
                           "esi": esi}
            break
    if "h2" not in hosts:
        absent["h2"] = f"no ESI leaf pair outside {sorted(pair1)} in {pod_a} with free {pr} members carrying VLAN {vlan1}"
    used_leaves = pair1 | {x["leaf"] for x in hosts.get("h2", {}).get("links", [])}
    # H3 (other VLAN, H1's VRF) and H4 (other VRF) on one leaf outside the ESI pairs of H1 and H2
    for leaf in [d for d in leaves_a if d not in used_leaves]:
        ports = free_ports(inv, topo, leaf, pr)
        if len(ports) < 2:
            continue
        va, _ = _port_vlans(facts[leaf], ports[0])
        same = sorted(v for v, s in va.items() if s["vrf"] == vrf1 and v != vlan1
                      and str(ipaddress.ip_interface(s["cidr"]).network) != h1["subnet"])
        vb, _ = _port_vlans(facts[leaf], ports[1])
        other_vrfs = sorted({s["vrf"] for s in vb.values() if s["vrf"] != vrf1 and s["vrf"] in facts[leaf]["vrf_vnis"]})
        if not same or not other_vrfs:
            continue
        hosts["h3"] = _host(lab["names"]["h3"].format(pod=pod_a), pod_a, [_link(facts[leaf], leaf, ports[0], ifs[0])],
                            facts[leaf], same[0], vrf1, lab)
        v4 = min(v for v, s in vb.items() if s["vrf"] == other_vrfs[0])
        hosts["h4"] = _host(lab["names"]["h4"].format(pod=pod_a), pod_a, [_link(facts[leaf], leaf, ports[1], ifs[0])],
                            facts[leaf], v4, other_vrfs[0], lab)
        break
    for k in ("h3", "h4"):
        if k not in hosts:
            absent[k] = f"no leaf in {pod_a} outside {sorted(used_leaves)} with two free {pr} ports for H3/H4"
    # remote: the first lab-class pod of another site that is in the lab, H1's VRF
    pods = sorted({(d["site"], d["pod_index"] or 0, d["pod"]) for d in inv["devices"] if d["pod"]
                   and d["pod_class"] == lab["pod_class"] and d["site"] != site_a})
    for site, _, pod in pods:
        for leaf in sorted(n for n, x in nodes.items() if x["kind"] == CEOS and _role(x) == lr and pod_of(n) == pod
                           and n in facts):
            ports = free_ports(inv, topo, leaf, pr)
            if not ports:
                continue
            va, _ = _port_vlans(facts[leaf], ports[0])
            vs = sorted(v for v, s in va.items() if s["vrf"] == vrf1)
            if vs:
                hosts["remote"] = {**_host(lab["names"]["remote"].format(pod=pod), pod,
                                           [_link(facts[leaf], leaf, ports[0], ifs[0])], facts[leaf], vs[0], vrf1, lab),
                                   "site": site}
                break
        if "remote" in hosts:
            break
    if "remote" not in hosts:
        absent["remote"] = f"no lab-class pod of another site than {site_a} with a leaf in the lab and VRF {vrf1}"
    # XDC-2 positive: the stretched VLAN (route-target in the pod spines' extcommunity-lists) on a free port in pod A
    # and in another pod of the DC; only when the renders stretch a VLAN
    st = stretched_rts(facts, fd["spines_a"])
    if st:
        taken_ports = {(x["leaf"], x["leaf_iface"]) for h in hosts.values() for x in h["links"]}
        taken_ports.add((leaf1, h1["leaf_iface"]))

        def stretched_host(pod, off):
            for leaf in sorted(n for n, x in nodes.items() if x["kind"] == CEOS and _role(x) == lr and pod_of(n) == pod
                               and n in facts):
                vlans = sorted(int(v) for v, rts in facts[leaf]["rt_vlan"].items() if set(rts) & set(st))
                for p in free_ports(inv, topo, leaf, pr):
                    va, _ = _port_vlans(facts[leaf], p)
                    vs = [v for v in vlans if v in va]
                    if (leaf, p) in taken_ports or not vs:
                        continue
                    taken_ports.add((leaf, p))
                    return _host(lab["names"]["stretched"].format(pod=pod), pod, [_link(facts[leaf], leaf, p, ifs[0])],
                                 facts[leaf], vs[0], va[vs[0]]["vrf"], lab, off)
            return None

        sa = stretched_host(pod_a, lab["host_offset"])
        others = sorted({d["pod"] for d in inv["devices"] if d["pod"] and d["site"] == site_a and d["pod"] != pod_a
                         and d["pod_class"] != "border"})
        sb = None
        for pod in others if sa else []:
            sb = stretched_host(pod, lab["stretched_peer_offset"])
            if sb and sb["vlan"] == sa["vlan"]:
                break
            sb = None
        if sa and sb:
            hosts["s1"], hosts["s2"] = sa, sb
        else:
            absent["s1"] = absent["s2"] = (f"stretched RTs {st}: no free {pr} port carrying the stretched VLAN in {pod_a} "
                                           f"and in another pod of {site_a}")
    # management addresses: free hosts of the lab management subnet, from the top
    net = ipaddress.ip_network(topo["mgmt"]["ipv4_subnet"])
    taken = {n.get("mgmt_ipv4") for n in topo["nodes"]} | {topo["mgmt"]["ipv4_gateway"], *mgmt_reserved}
    pool = [str(ip) for ip in reversed(list(net.hosts())) if str(ip) not in taken]
    for i, k in enumerate(sorted(hosts)):
        hosts[k]["mgmt_ipv4"] = pool[i]
    for h in hosts.values():
        for x in h["links"]:
            x["eth"] = clab_interface(topo, nodes[x["leaf"]], x["eos_iface"])
    dep = deployed_links(full, lab["host_role"])
    fnodes = {n["name"]: n for n in full["nodes"]}
    for k, h in hosts.items():
        if h["name"] in dep:
            want = sorted((x["leaf"], x["eos_iface"], x["iface"]) for x in h["links"])
            if dep[h["name"]] != want or fnodes[h["name"]].get("mgmt_ipv4") != h["mgmt_ipv4"]:
                raise ValueError(f"{h['name']} deployed {dep[h['name']]} {fnodes[h['name']].get('mgmt_ipv4')} "
                                 f"differs from the plan {want} {h['mgmt_ipv4']}")
        h["deployed"] = h["name"] in dep
    extra = sorted(set(dep) - {h["name"] for h in hosts.values()})
    if extra:
        raise ValueError(f"deployed {lab['host_role']} nodes not in the plan: {extra}")
    # DCI gateways and pod facts
    dci = {d: f for d, f in facts.items() if f["domain_remote"]}
    site_of = {d: (inv_dev.get(d) or {}).get("site") for d in facts}
    dci_a = sorted(d for d in dci if site_of[d] == site_a)
    spines_a = fd["spines_a"]
    prefix = lab["container_prefix"].format(lab_name=topo["lab_name"])
    h1x = {"name": h1["name"], "pod": pod_a, "deployed": True,
           "links": [{"leaf": leaf1, "leaf_iface": h1["leaf_iface"], "eos_iface": h1["leaf_iface"], "iface": h1["iface"],
                      "eth": clab_interface(topo, nodes[leaf1], h1["leaf_iface"]),
                      "lacp": h1["lacp"], "pc": (f1["members"].get(h1["leaf_iface"]) or {}).get("pc")}],
           "vlan": vlan1, "vrf": vrf1, "gw": h1["gw"], "prefixlen": h1["prefixlen"], "subnet": h1["subnet"],
           "ip": h1["ip"], "bond": h1["bond"], "dev": h1["dev"], "l2vni": f1["l2_vnis"].get(vlan1),
           "l3vni": f1["vrf_vnis"].get(vrf1), "fd": h1}
    hosts["h1"] = h1x
    bad = link_problems(hosts, configs, topo)
    if bad:
        raise ValueError("host links disagree with the renders / model port mapping: " + "; ".join(bad[:5]))
    rid = {d: f["router_id"] for d, f in facts.items() if f["router_id"]}
    vtep = {d: f["loopbacks"].get(f["vxlan_source"] or "") for d, f in facts.items() if f["vxlan_source"]}
    fw = sorted(n for n, x in nodes.items() if _role(x) == "firewall")
    sl_fw = sorted({(d, v) for d, f in facts.items() for v, _ip, _asn in f["bgp_peers"] if v not in ("default",)
                    and pod_of(d).endswith("BORDER") and re.search(r"-SL\d+$", d)})
    return {
        "lab_name": topo["lab_name"], "container_prefix": prefix, "mgmt_network": topo["mgmt"]["network"],
        "image": topo["kinds"][LINUX]["image"], "pod_a": pod_a, "site_a": site_a, "hosts": hosts, "absent": absent,
        "udp_port": f1["udp_port"], "vrmac": {d: facts[d]["vrmac"] for d in facts if facts[d]["vrmac"]},
        "rt_vlan": {d: facts[d]["rt_vlan"] for d in facts if facts[d]["rt_vlan"]},
        "uplinks": {i: clab_interface(topo, nodes[leaf1], i) for i in f1["routed_ifaces"]},
        "fabric_mtu": fabric_mtu(f1), "svi_mtu": f1["svi_mtu"].get(vlan1),
        "dci": {d: {"site": site_of[d], "rid": rid.get(d), "vtep": vtep.get(d), "vrf_vni": facts[d]["vrf_vnis"].get(vrf1),
                    "asn": facts[d]["asn"]}
                for d in sorted(dci)},
        "dci_a": dci_a, "vrf_rts": f1["rt_vrf"].get(vrf1, []), "rid_site": {r: site_of[d] for d, r in rid.items()}, "rid_dev": {r: d for d, r in rid.items()},
        "stretched_rts": stretched_rts(facts, spines_a), "spines_a": spines_a, "firewalls": fw,
        "stretch_uplinks": ({i: clab_interface(topo, nodes[hosts["s1"]["links"][0]["leaf"]], i)
                             for i in facts[hosts["s1"]["links"][0]["leaf"]]["routed_ifaces"]} if "s1" in hosts else {}),
        "sl_vrf_peers": [list(x) for x in sl_fw],
        "ceos": sorted(n for n, x in nodes.items() if x["kind"] == CEOS),
        "deployed": all(h["deployed"] for h in hosts.values()),
    }


def extended_topology(topo: dict, plan: dict, lab: dict) -> dict:
    """The deployed topology input plus the planned hosts (for a re-deploy instead of the hot attach); validated."""
    doc = json.loads(json.dumps(topo))
    have = {n["name"] for n in doc["nodes"]}
    for k, h in sorted(plan["hosts"].items()):
        if k == "h1" or h["name"] in have:
            continue
        doc["nodes"].append({"name": h["name"], "kind": LINUX, "mgmt_ipv4": h["mgmt_ipv4"],
                             "groups": {"dc": h.get("site") or plan["site_a"], "pod": h["pod"], "role": lab["host_role"]}})
        doc["links"] += [{"a": {"node": x["leaf"], "interface": x["eos_iface"]}, "b": {"node": h["name"], "interface": x["iface"]}}
                         for x in h["links"]]
    p = validate(doc)
    if p:
        raise ValueError("extended topology breaks the contract: " + "; ".join(p[:5]))
    return doc


# ---------------------------------------------------------------- readers (pure)

def ping_stats(text: str) -> dict:
    m = re.search(r"(\d+) packets transmitted, (\d+) (?:packets )?received", text or "")
    ttl = sorted({int(x) for x in re.findall(r"ttl=(\d+)", text or "")})
    return {"sent": int(m.group(1)) if m else 0, "received": int(m.group(2)) if m else None, "ttls": ttl,
            "frag_needed": bool(re.search(r"(?i)frag needed|message too long|mtu", text or ""))}


def meter_cmd(dst: str, interval_ms: int, seconds: int, src_dev: str | None = None) -> str:
    """iputils ping: one echo every interval_ms for `seconds`, each reply with its receive timestamp (-D)."""
    dev = f" -I {src_dev}" if src_dev else ""
    return f"ping -D -n -i {interval_ms / 1000:.3f} -W 1 -w {int(seconds)}{dev} {dst}"


def parse_meter(text: str, interval_ms: int) -> dict:
    """{sent, received, missing, lost_ms, longest_gap_ms, first_ts, last_ts, rx_ts} of a meter_cmd run. lost_ms =
    missing echoes x interval; longest_gap_ms = longest run of consecutive missing icmp_seq x interval."""
    rx = [(float(t), int(s)) for t, s in re.findall(r"^\[(\d+\.\d+)\] \d+ bytes from \S+ icmp_seq=(\d+)", text or "", re.M)]
    st = ping_stats(text)
    sent = st["sent"]
    if not sent or st["received"] is None:
        raise ValueError(f"meter output has no ping statistics: {(text or '')[-200:]!r}")
    seqs = sorted({s for _, s in rx})
    gap, prev = 0, 0
    for s in seqs + [sent + 1]:
        gap, prev = max(gap, s - prev - 1), s
    missing = sent - st["received"]
    return {"sent": sent, "received": st["received"], "missing": missing, "lost_ms": missing * interval_ms,
            "longest_gap_ms": gap * interval_ms, "first_ts": rx[0][0] if rx else None, "last_ts": rx[-1][0] if rx else None,
            "rx_ts": [t for t, _ in rx]}


def received_between(m: dict, t0: float, t1: float) -> int:
    return sum(1 for t in m["rx_ts"] if t0 <= t <= t1)


def bonding(text: str) -> dict:
    """/proc/net/bonding/<bond> -> {mode, slaves: {iface: {mii, aggregator}}}."""
    out = {"mode": None, "slaves": {}}
    m = re.search(r"^Bonding Mode: (.+)$", text or "", re.M)
    out["mode"] = m.group(1).strip() if m else None
    m = re.search(r"^LACP rate: (\S+)", text or "", re.M)      # 802.3ad info block of /proc/net/bonding
    out["lacp_rate"] = m.group(1) if m else None
    for blk in re.split(r"^Slave Interface: ", text or "", flags=re.M)[1:]:
        name = blk.split("\n", 1)[0].strip()
        mii = re.search(r"^MII Status: (\S+)", blk, re.M)
        agg = re.search(r"^Aggregator ID: (\d+)", blk, re.M)
        out["slaves"][name] = {"mii": mii.group(1) if mii else None, "aggregator": int(agg.group(1)) if agg else None}
    return out


def bond_ok(b: dict, ifaces: list[str]) -> tuple[bool, str]:
    s = b["slaves"]
    ok = "802.3ad" in (b["mode"] or "") and all((s.get(i) or {}).get("mii") == "up" for i in ifaces) \
        and len({(s.get(i) or {}).get("aggregator") for i in ifaces}) == 1 and None not in {(s.get(i) or {}).get("aggregator") for i in ifaces}
    return ok, f"mode {b['mode']}; " + ", ".join(f"{i} mii {(s.get(i) or {}).get('mii')} agg {(s.get(i) or {}).get('aggregator')}" for i in ifaces)


def line_up(doc: dict, iface: str) -> bool:
    """`show interfaces <if>` JSON: interfaces.<if>.lineProtocolStatus == up (shape as lab.checks.record, ASSUMED)."""
    return ((doc or {}).get("interfaces") or {}).get(iface, {}).get("lineProtocolStatus") == "up"


def dotted(m: str) -> str:
    h = re.sub(r"[^0-9a-f]", "", (m or "").lower())
    return ".".join(h[i:i + 4] for i in (0, 4, 8)) if len(h) == 12 else ""


def mac_paths(doc: dict, mac: str) -> list[dict]:
    return [p for p in F.evpn_paths(doc) if p["type"] == "mac-ip" and dotted(mac) in p["key"].lower()]


def _as_paths(doc: dict) -> list[str]:
    return [((p.get("asPathEntry") or {}).get("asPath") or "") for r in (doc.get("evpnRoutes") or {}).values()
            for p in (r.get("evpnRoutePaths") or [])]


def detail_paths(doc: dict) -> list[dict]:
    """F.evpn_paths of a reply that must be the `detail` form: ValueError when no path carries routeDetail (route-targets
    unreadable; the plain reply of 4.36.2F)."""
    ps = F.evpn_paths(doc)
    for p, a in zip(ps, _as_paths(doc)):
        p["as_path"] = a
    if ps and not any(p.get("has_detail") for p in ps):
        raise ValueError("EVPN reply without routeDetail on every path (not the detail reply): route-targets unreadable")
    return ps


def route_to(doc: dict, vrf: str, ip: str) -> list[str]:
    """Prefixes (longer than /0) of `show ip route vrf <vrf> <ip>` that contain ip."""
    r = ((doc.get("vrfs") or {}).get(vrf) or {}).get("routes")
    if not isinstance(r, dict):
        raise ValueError(f"reply has no vrfs.{vrf}.routes mapping")
    a = ipaddress.ip_address(ip)
    return sorted(p for p in r if ipaddress.ip_network(p).prefixlen > 0 and a in ipaddress.ip_network(p))


def vx_requests(pcaps: dict[str, bytes], uplinks, port, src, dst) -> list[dict]:
    out = []
    for i in uplinks:
        if f"uplink {i}" not in pcaps:
            continue
        for lt, fr in F.read_pcap(pcaps[f"uplink {i}"]):
            p = F.decode(fr, lt, port)
            inner = (p or {}).get("vxlan", {}).get("inner")
            if inner and F.echo_requests([inner], src, dst):
                out.append(p)
    return out


# ---------------------------------------------------------------- verdicts (pure)

def chk(name: str, status, detail: str) -> tuple[str, str, str]:
    """status: True/False -> PASS/FAIL; 'ABSENT' / 'RECORD' as given."""
    s = status if isinstance(status, str) else ("PASS" if status else "FAIL")
    return (name, s, detail)


def row_status(checks: list) -> str:
    st = [s for _, s, _ in checks]
    if "FAIL" in st:
        return "FAIL"
    if "ABSENT" in st:
        return "ABSENT"
    return "PASS" if "PASS" in st else "FAIL"


def _need(plan, ph, keys):
    miss = [k for k in keys if k in plan["absent"]]
    if miss:
        return [chk("hosts in the lab", "ABSENT", "; ".join(f"{k}: {plan['absent'][k]}" for k in miss))]
    if ph is None:
        return [chk("row run", False, "no phase recorded (not run)")]
    if ph.get("error"):
        return [chk("row run completed", False, ph["error"][:300])]
    return None


def _ping_chk(name, p):
    p = p or {}
    return chk(name, bool(p.get("sent")) and p.get("received") == p.get("sent"), f"{p.get('received')}/{p.get('sent')}")


def pod1(plan, ph, pcaps):
    r = _need(plan, ph, ["h2"])
    if r:
        return r
    h1, h2 = plan["hosts"]["h1"], plan["hosts"]["h2"]
    out = [_ping_chk(f"ping {h1['name']} -> {h2['name']} ({h1['ip']} -> {h2['ip']}, VLAN {h1['vlan']})", ph.get("ping"))]
    vx = vx_requests(pcaps, plan["uplinks"], plan["udp_port"], h1["ip"], h2["ip"])
    vnis = sorted({p["vxlan"]["vni"] for p in vx})
    out.append(chk("VXLAN VNI on H1's leaf uplinks = the VLAN's L2 VNI", bool(vx) and vnis == [h1["l2vni"]] and h1["l2vni"] == h2["l2vni"],
                   f"{len(vx)} requests, vni {vnis} want {h1['l2vni']} (H2 leaf VNI {h2['l2vni']})"))
    for who, mac_key, leaves in (("H1", "h1_mac", [x["leaf"] for x in h2["links"]]), ("H2", "h2_mac", [h1["links"][0]["leaf"]])):
        for leaf in leaves:
            want = set((plan["rt_vlan"].get(leaf) or {}).get(str(h1["vlan"]), []))
            doc = (ph.get("type2") or {}).get(f"{who}@{leaf}") or {"evpnRoutes": {}}
            detail_paths(doc)
            ps = mac_paths(doc, ph.get(mac_key))
            ok = bool(ps) and any(set(p["rts"]) & want for p in ps)
            out.append(chk(f"{who} MAC {ph.get(mac_key)} type-2 on {leaf} with the VLAN RT", ok,
                           f"{len(ps)} paths, RTs {sorted({r for p in ps for r in p['rts']})} want one of {sorted(want)}"))
    return out


def pod2(plan, ph, pcaps):
    r = _need(plan, ph, ["h3"])
    if r:
        return r
    h1, h3 = plan["hosts"]["h1"], plan["hosts"]["h3"]
    out = [_ping_chk(f"ping {h1['name']} -> {h3['name']} ({h1['ip']} -> {h3['ip']}, VLAN {h1['vlan']} -> {h3['vlan']}, VRF {h1['vrf']})",
                     ph.get("ping"))]
    vx = vx_requests(pcaps, plan["uplinks"], plan["udp_port"], h1["ip"], h3["ip"])
    vnis = sorted({p["vxlan"]["vni"] for p in vx})
    out.append(chk("VXLAN VNI = the VRF's L3 VNI", bool(vx) and vnis == [h1["l3vni"]], f"{len(vx)} requests, vni {vnis} want {h1['l3vni']}"))
    want = plan["vrmac"].get(h1["links"][0]["leaf"])
    got = F.mac(ph.get("gw_mac"))
    out.append(chk("H1's gateway MAC = rendered virtual-router (anycast) MAC", want is not None and got == want, f"{got} want {want}"))
    ttl0 = ph.get("h3_default_ttl")
    ttls = (ph.get("ping") or {}).get("ttls") or []
    out.append(chk("reply TTL at H1 = H3 default TTL - 2 (one routed hop per leaf)", ttl0 is not None and ttls == [ttl0 - 2],
                   f"ttl {ttls} want {None if ttl0 is None else ttl0 - 2}"))
    return out


def _loss_limit(design: dict | None):
    if design is None or design.get(LOSS_KEY) is None:
        return None, chk(f"{LOSS_KEY} in the design JSON", False,
                         "missing (missing key = FAIL, no default)")
    return int(design[LOSS_KEY]), None


def lacp_limit_ms(rate: str | None) -> int | None:
    """3 x the LACP periodic time of an EOS `lacp timer` keyword, in ms (fast: 3000)."""
    return LACP_TIMEOUT_MULT * LACP_INTERVAL_S[rate] * 1000 if rate in LACP_INTERVAL_S else None


def pod3_rate(plan, design) -> tuple[list, str | None]:
    """Every H2 member renders `lacp timer` = access_lacp_rate of the design JSON; a missing key FAILs
    (no default). Returns the checks and the rendered rate when the members agree."""
    h2 = plan["hosts"]["h2"]
    want = None if design is None else design.get(RATE_KEY)
    out = [] if want is not None else [chk(f"{RATE_KEY} in the design JSON", False, "missing: no default")]
    for x in h2["links"]:
        got = x.get("lacp_timer")
        out.append(chk(f"{x['leaf']} {x['eos_iface']} ({x['pc']} member) renders lacp timer = {RATE_KEY}",
                       want is not None and got == want, f"rendered {got} want {want}"))
    rates = {x.get("lacp_timer") for x in h2["links"]}
    return out, (next(iter(rates)) if len(rates) == 1 else None)


def _member_fail(ph, ifs, h2, key, lim_name, lim, method, carrier):
    """One member failure under the meter: carrier after as expected for the case, loss <= lim, traffic on the other
    member, both Port-Channels up and the bond whole after restore."""
    out = []
    m = ph.get("meter")
    sh = ph.get("shut") or {}
    if not m:
        return [chk(f"{key}: loss meter ran", False, "no meter result")]
    if lim is not None:
        out.append(chk(f"{key}: loss <= {lim_name} ({lim} ms)", m["lost_ms"] <= lim,
                       f"lost {m['lost_ms']} ms ({m['missing']}/{m['sent']} echoes, longest gap {m['longest_gap_ms']} ms), shut {sh}"))
    out.append(chk(f"{key}: measured loss", "RECORD", f"{m['lost_ms']} ms, longest gap {m['longest_gap_ms']} ms"))
    want = "0" if carrier == "lost" else "1"
    out.append(chk(f"{key}: carrier {'lost' if want == '0' else 'kept'} on both member ends ({method})",
                   sh.get("method") == method and sh.get("host_carrier_after") == want and sh.get("leaf_carrier_after") == want,
                   f"method {sh.get('method')}, host {sh.get('iface')} carrier after {sh.get('host_carrier_after')}, "
                   f"{sh.get('leaf')} {sh.get('eth')} carrier after {sh.get('leaf_carrier_after')}"))
    tx = ph.get("tx_after_shut") or {}
    other = [i for i in ifs if i != sh.get("iface")]
    out.append(chk(f"{key}: traffic moved to the other member (other leaf)", bool(other) and all(tx.get(i, 0) > 0 for i in other),
                   f"tx packets after the shut {tx}"))
    for x in h2["links"]:
        k = f"{x['leaf']}|{x['pc']}"
        out.append(chk(f"{key}: {x['pc']} up on {x['leaf']} after restore", line_up((ph.get("pc_after") or {}).get(k), x["pc"]), k))
    ok, d = bond_ok(bonding(ph.get("bond_after", "")), ifs)
    out.append(chk(f"{key}: H2 bond both members active again after restore", ok, d))
    return out


def pod3(plan, ph, design):
    lim, bad = _loss_limit(design)
    r = _need(plan, ph, ["h2"])
    if r:
        return r + ([bad] if bad else [])
    h2 = plan["hosts"]["h2"]
    ifs = [x["iface"] for x in h2["links"]]
    out = [bad] if bad else []
    rate_chks, rate = pod3_rate(plan, design)
    out += rate_chks
    # the host bond must run the rendered rate before any loss is measured
    want = HOST_LACP_RATE.get(rate)
    br = ph.get("bond_rate") or {}
    got = br.get("sysfs")
    rate_ok = want is not None and br.get("want") == want and got == want
    out.append(chk(f"H2 bond lacp_rate = {want} set while the bond is down (sysfs bonding/lacp_rate)", rate_ok,
                   f"bond {br.get('bond')} reads {got}, set {br.get('want')}, want {want} (rendered lacp timer {rate})"
                   + ("" if rate_ok else "; loss not measured: the host bond does not run the rendered rate")))
    if not rate_ok:
        return out
    for x in h2["links"]:
        k = f"{x['leaf']}|{x['pc']}"
        out.append(chk(f"{x['pc']} up on {x['leaf']} before", line_up((ph.get("pc_before") or {}).get(k), x["pc"]), k))
    ok, d = bond_ok(bonding(ph.get("bond_before", "")), ifs)
    out.append(chk("H2 bond: both members up in one aggregator before", ok, d))
    m = ph.get("meter")
    if not m:
        out.append(chk("loss meter ran", False, "no meter result"))
        return out
    if lim is not None:
        out.append(chk(f"loss during the member shut <= {LOSS_KEY} ({lim} ms)", m["lost_ms"] <= lim,
                       f"lost {m['lost_ms']} ms ({m['missing']}/{m['sent']} echoes, longest gap {m['longest_gap_ms']} ms), shut {ph.get('shut')}"))
    sh = ph.get("shut") or {}
    out.append(chk("the member failure is a link loss on both ends (host slave down, leaf port lost carrier)",
                   sh.get("method") == "host-link-down" and sh.get("leaf_carrier_after") == "0"
                   and sh.get("host_slave_mii_after") == "down",
                   f"method {sh.get('method')}, {sh.get('leaf')} {sh.get('eth')} carrier after {sh.get('leaf_carrier_after')}, "
                   f"host {sh.get('iface')} bond mii after {sh.get('host_slave_mii_after')}"))
    tx = ph.get("tx_after_shut") or {}
    other = [i for i in ifs if i != (ph.get("shut") or {}).get("iface")]
    out.append(chk("traffic moved to the other member (other leaf)", bool(other) and all(tx.get(i, 0) > 0 for i in other),
                   f"tx packets after the shut {tx}"))
    for x in h2["links"]:
        k = f"{x['leaf']}|{x['pc']}"
        out.append(chk(f"{x['pc']} up on {x['leaf']} after restore", line_up((ph.get("pc_after") or {}).get(k), x["pc"]), k))
    ok, d = bond_ok(bonding(ph.get("bond_after", "")), ifs)
    out.append(chk("H2 bond: both members active again after restore", ok, d))
    # carrier-keeping member failure: detected by LACP only, limit 3 x the rendered LACP interval
    b = bonding(ph.get("bond_before", ""))
    out.append(chk(f"H2 bond LACP rate = {HOST_LACP_RATE.get(rate)} (host side of the rendered lacp timer {rate})",
                   rate in HOST_LACP_RATE and b.get("lacp_rate") == HOST_LACP_RATE[rate], f"bond LACP rate {b.get('lacp_rate')}"))
    kp = ph.get("keep")
    if not kp:
        out.append(chk("carrier kept: member failure run", False, "no carrier-keeping evidence"))
        return out
    lim2 = lacp_limit_ms(rate)
    if lim2 is None:
        out.append(chk("carrier kept: LACP limit", False, f"no single known rendered lacp timer on the H2 members ({rate})"))
    out += _member_fail(kp, ifs, h2, "carrier kept", f"{LACP_TIMEOUT_MULT} x LACP {rate} interval", lim2, "eos-shutdown", "kept")
    return out


def xdc1(plan, ph, pcaps):
    r = _need(plan, ph, ["remote"])
    if r:
        return r
    h1, rh = plan["hosts"]["h1"], plan["hosts"]["remote"]
    out = [_ping_chk(f"ping {h1['name']} -> {rh['name']} ({h1['ip']} -> {rh['ip']}, VRF {h1['vrf']})", ph.get("ping"))]
    dci_a = plan["dci_a"]
    if not dci_a:
        return out + [chk("DC1 DCI gateway (domain remote) in the lab", "ABSENT", f"no rendered `domain remote` device at {plan['site_a']}")]
    for d, x in plan["dci"].items():
        out.append(chk(f"{d} renders VRF {h1['vrf']} L3 VNI = the leaf L3 VNI and domain remote", x["vrf_vni"] == h1["l3vni"],
                       f"vni {x['vrf_vni']} want {h1['l3vni']}"))
    vx = vx_requests(pcaps, plan["uplinks"], plan["udp_port"], h1["ip"], rh["ip"])
    vnis = sorted({p["vxlan"]["vni"] for p in vx})
    dsts = sorted({p["ip"]["dst"] for p in vx})
    vt = {plan["dci"][d]["vtep"] for d in dci_a}
    out.append(chk("VXLAN VNI = L3 VNI on H1's leaf uplinks", bool(vx) and vnis == [h1["l3vni"]], f"vni {vnis} want {h1['l3vni']}"))
    out.append(chk("outer destination = a DC1 DCI VTEP", bool(vx) and set(dsts) <= vt, f"dst {dsts} want in {sorted(vt)}"))
    # An EOS EVPN gateway passes type-5 routes between domains with next-hop-self (`next-hop-self received-evpn-routes
    # route-type ip-prefix inter-domain`) and does NOT change their RD or route-targets (Arista Multi-Domain EVPN VXLAN
    # guide: "The GW will not change the route distinguishers or the route targets" for IP-PREFIX routes), so the DC2
    # RD is kept by design. The gateway is proven by the next hop (a DC1 DCI VTEP) and a DC1 DCI ASN in the AS path.
    t5 = detail_paths(ph.get("type5") or {"evpnRoutes": {}})
    asns = {str(plan["dci"][d]["asn"]) for d in dci_a}
    via = [p for p in t5 if asns & set((p.get("as_path") or "").split())]
    out.append(chk(f"type-5 {rh['subnet']} on H1's leaf passed through a DC1 DCI gateway (DCI ASN in the AS path)",
                   bool(t5) and len(via) == len(t5), f"{len(via)}/{len(t5)} paths with an AS of {sorted(asns)}"))
    rts = set(plan.get("vrf_rts") or [])
    out.append(chk(f"type-5 carries the VRF {h1['vrf']} route-target", bool(t5) and all(set(p["rts"]) & rts for p in t5),
                   f"RTs {sorted({r for p in t5 for r in p['rts']})} want one of {sorted(rts)}"))
    out.append(chk("type-5 RD = the originating DC2 device (EOS gateway keeps type-5 RDs)", "RECORD",
                   f"RD ips {sorted({p['rd_ip'] for p in t5})}"))
    nh = sorted({p["nexthop"] for p in t5})
    out.append(chk("type-5 next hop = a DC1 DCI VTEP", bool(t5) and set(nh) <= vt, f"next hops {nh}"))
    return out


def stretch_checks(s1: dict, s2: dict, ph: dict, pcaps: dict | None, uplinks, udp_port, gw_mac) -> list:
    """XDC-2 positive, bridged-path lines (also run by xdc2-preproof): ping S1 -> S2; bridged, not routed: no hop
    decrements the TTL (POD-2's routed check inverted), the ARP answer is S2 itself (not the anycast gateway MAC), and
    the frames cross S1's leaf uplinks in the VLAN's L2 VNI."""
    sp = ph.get("stretch_ping") or {}
    out = [_ping_chk(f"{s1['name']} -> {s2['name']} on stretched VLAN {s1['vlan']} ({s1['pod']} -> {s2['pod']})", sp)]
    ttl0, ttls = ph.get("s2_default_ttl"), sp.get("ttls") or []
    out.append(chk(f"reply TTL at {s1['name']} = {s2['name']} default TTL (bridged, no routed hop)",
                   ttl0 is not None and ttls == [ttl0], f"ttl {ttls} want {ttl0}"))
    got, own = F.mac(ph.get("s1_neigh_mac")), F.mac(ph.get("s2_mac"))
    out.append(chk(f"ARP entry for {s2['ip']} on {s1['name']} = {s2['name']}'s own MAC (not the gateway MAC)",
                   got is not None and own is not None and got == own and got != gw_mac,
                   f"{got} want {own} (gateway {gw_mac})"))
    vx = vx_requests(pcaps or {}, uplinks, udp_port, s1["ip"], s2["ip"])
    vnis = sorted({x["vxlan"]["vni"] for x in vx})
    out.append(chk(f"VXLAN VNI on {s1['links'][0]['leaf']} uplinks = the stretched L2 VNI",
                   bool(vx) and vnis == [s1["l2vni"]] and s1["l2vni"] == s2["l2vni"],
                   f"{len(vx)} requests, vni {vnis} want {s1['l2vni']}"))
    return out


def stretch_probe(dk, s1: dict, s2: dict, uplinks: dict, lab: dict, out: Path) -> dict:
    """XDC-2 positive evidence (the row and xdc2-preproof): S2 pings its gateway (MAC learned on its leaf), S1's ARP
    cache is flushed, S1's leaf uplinks are captured during S1 -> S2 ping, then S1's ARP entry for S2, S2's MAC and its
    default TTL are read."""
    sleaf = s1["links"][0]["leaf"]
    p = {}
    _ping(dk, s2, s2["gw"], lab)
    _sh(dk, s1["name"], f"ip neigh flush dev {s1['dev']}", check=False)
    cap = _captures(dk, {"uplinks": uplinks, "udp_port": lab.get("udp_port") or s1.get("udp_port")}, lab, sleaf, "xdc2")
    p["stretch_ping"] = _ping(dk, s1, s2["ip"], lab)
    p["pcaps"] = _collect(dk, sleaf, cap, out, "xdc2")
    n = _sh(dk, s1["name"], f"ip neigh show {s2['ip']} dev {s1['dev']}", check=False)
    m = re.search(r"lladdr (\S+)", n)
    p["s1_neigh_mac"], p["s2_mac"] = (m.group(1) if m else None), _mac(dk, s2)
    p["s2_default_ttl"] = int(_sh(dk, s2["name"], "cat /proc/sys/net/ipv4/ip_default_ttl").strip())
    return p


def xdc2(plan, ph, pcaps=None):
    r = _need(plan, ph, ["remote", "h2"])
    if r:
        return r
    h1, rh = plan["hosts"]["h1"], plan["hosts"]["remote"]
    st = plan["stretched_rts"]
    out = []
    if not st:
        out.append(chk("stretched VLANs work across pods", "RECORD", f"no stretched VLAN rendered (no extcommunity-list on {plan['spines_a']}); "
                       "design: stretch is intra-DC and the DCI EVPN RCF passes type-5 only"))
    elif "s1" not in plan["hosts"]:
        out.append(chk("stretched VLAN with a test host", "ABSENT",
                       plan["absent"].get("s1") or f"stretched RTs {st}, no planned host on a stretched VLAN"))
    else:                                       # positive half
        s1, s2 = plan["hosts"]["s1"], plan["hosts"]["s2"]
        out += stretch_checks(s1, s2, ph, pcaps, plan["stretch_uplinks"], plan["udp_port"],
                              plan["vrmac"].get(s1["links"][0]["leaf"]))
        try:
            t2 = F.evpn_paths(ph.get("stretch_t2") or {})
            hit = [p for p in t2 if p["type"] == "mac-ip" and set(p["rts"]) & set(st)
                   and pod_of(plan["rid_dev"].get(p["rd_ip"]) or "") == s2["pod"]]
            out.append(chk(f"type-2 with a stretched RT from {s2['pod']} on {s1['links'][0]['leaf']}", bool(hit),
                           f"{len(hit)} of {len(t2)} paths" + (f", first {hit[0]['key']}" if hit else "")))
        except ValueError as e:
            out.append(chk(f"type-2 with a stretched RT from {s2['pod']}", False, str(e)))
    t2 = F.evpn_paths(ph.get("type2_all") or {"evpnRoutes": {}})
    remote = [p for p in t2 if p["type"] == "mac-ip" and plan["rid_site"].get(p["rd_ip"]) not in (None, plan["site_a"])]
    out.append(chk(f"no {rh.get('site')} type-2 route on H1's leaf", bool(ph.get("type2_all")) and not remote,
                   f"{len(remote)} of {len(t2)} paths" + (f", first {remote[0]['key']}" if remote else "")))
    c = ph.get("arp_control") or {}
    out.append(chk("control: H2 -> H1 ARP on H1's VLAN answered", (c.get("received") or 0) > 0, f"{c}"))
    n = ph.get("arp_cross") or {}
    out.append(chk(f"{rh['name']} on VLAN id {h1['vlan']} (address in H1's subnet) gets no ARP reply from H1",
                   n.get("sent", 0) > 0 and n.get("received") == 0, f"{n}"))
    return out


def ten1(plan, ph):
    r = _need(plan, ph, ["h4"])
    if r:
        return r
    h1, h4 = plan["hosts"]["h1"], plan["hosts"]["h4"]
    out = []
    for k, a, b in (("ping_14", h1, h4), ("ping_41", h4, h1)):
        p = ph.get(k) or {}
        out.append(chk(f"{a['name']} ({a['vrf']}) cannot reach {b['name']} ({b['vrf']})", p.get("sent", 0) > 0 and p.get("received") == 0,
                       f"{p.get('received')}/{p.get('sent')}"))
    try:
        rt = route_to(ph.get("route") or {}, h1["vrf"], h4["ip"])
        out.append(chk(f"no route to {h4['ip']} in VRF {h1['vrf']} on H1's leaf", not rt, f"{rt}"))
    except ValueError as e:
        out.append(chk(f"no route to {h4['ip']} in VRF {h1['vrf']} on H1's leaf", False, str(e)))
    out.append(_ping_chk(f"{h4['name']} reaches its gateway {h4['gw']} (host alive)", ph.get("ping_gw")))
    if not plan["firewalls"]:
        out.append(chk("designed inter-VRF path (firewall clusters)", "ABSENT",
                       f"no firewall node in the lab; rendered service-leaf VRF peers {plan['sl_vrf_peers'][:6]}"))
    return out


def ns1(plan, ph, design):
    _, bad = _loss_limit(design)
    out = [bad] if bad else []
    if not plan["firewalls"]:
        out.append(chk("host -> border leaf -> edge -> ISP path", "ABSENT",
                       "pod VRFs reach TRANSIT (border/edge/ISP) only through the firewall clusters (service-leaf VRF "
                       f"neighbors {plan['sl_vrf_peers'][:6]}); no firewall node in the lab"))
        return out
    return out + [chk("NS-1 live path", False, "firewall nodes present but the NS-1 live run is not implemented")]


def vxlan_overhead(design: dict | None) -> int | None:
    """FabricDesign.vxlan_encap_overhead from the design JSON (Infrahub); None when missing (no default)."""
    v = None if design is None else design.get(OVERHEAD_KEY)
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


def mtu1(plan, ph, design):
    ov = vxlan_overhead(design)
    if ov is None:
        return [chk(f"{OVERHEAD_KEY} in the design JSON", False, "missing or not a positive integer: no default")]
    r = _need(plan, ph, ["h3"])
    if r:
        return r
    fm = plan["fabric_mtu"]
    if fm is None:
        return [chk("fabric MTU in the render of H1's leaf", False, "no mtu on the routed uplinks")]
    ipm = fm - ov
    out = [chk(f"fabric MTU - {OVERHEAD_KEY} = rendered SVI MTU", "RECORD", f"{fm} - {ov} = {ipm}; SVI {plan['svi_mtu']}")]
    a, b = ph.get("df_ok") or {}, ph.get("df_over") or {}
    out.append(chk(f"DF ping IP size {ipm} (payload {ipm - 28}) H1 -> H3 passes", bool(a.get("sent")) and a.get("received") == a.get("sent"),
                   f"{a.get('received')}/{a.get('sent')}"))
    out.append(chk(f"DF ping IP size {ipm + 1} fails", b.get("sent", 0) > 0 and b.get("received") == 0,
                   f"{b.get('received')}/{b.get('sent')}, frag-needed seen {b.get('frag_needed')}"))
    return out


def judge_rows(r: str, plan: dict, p, pcaps: dict, design: dict | None) -> list:
    try:
        return {"POD-1": lambda: pod1(plan, p, pcaps), "POD-2": lambda: pod2(plan, p, pcaps),
                "POD-3": lambda: pod3(plan, p, design), "XDC-1": lambda: xdc1(plan, p, pcaps),
                "XDC-2": lambda: xdc2(plan, p, pcaps), "TEN-1": lambda: ten1(plan, p), "NS-1": lambda: ns1(plan, p, design),
                "MTU-1": lambda: mtu1(plan, p, design)}[r]()
    except (KeyError, ValueError, TypeError) as e:
        return [chk("evidence readable", False, f"{type(e).__name__}: {e}"[:300])]


def judge(out: Path, rows: list[str], design: dict | None) -> tuple[list[str], dict]:
    plan = json.loads((out / "plan.json").read_text())
    ph = json.loads((out / "phases.json").read_text()) if (out / "phases.json").exists() else {}
    res = {}
    for r in rows:
        p = ph.get(r)
        pcaps = {k: (out / v).read_bytes() for k, v in ((p or {}).get("pcaps") or {}).items() if (out / v).exists()}
        res[r] = judge_rows(r, plan, p, pcaps, design)
    lines, st = [], {}
    for r, cs in res.items():
        lines += [f"SUMMARY: {s} {r} {n}: {d}"[:400] for n, s, d in cs]
        st[r] = row_status(cs)
        lines.append(f"RESULT {r}: {st[r]}")
    lines.append(f"RESULT: {'PASS' if st and all(v == 'PASS' for v in st.values()) else 'FAIL'}")
    return lines, st


# ---------------------------------------------------------------- live (on the lab host)

def _sh(dk, node, script, timeout=120, check=True):
    return dk.sh(node, script, timeout=timeout, check=check)


def _poll(fn, timeout, poll):
    end = time.monotonic() + timeout
    while True:
        v = fn()
        if v or time.monotonic() > end:
            return v
        time.sleep(poll)


def attach(plan: dict, lab: dict, out: Path, run=subprocess.run, transport=None) -> dict:
    """Verify only (no hot attach: cEOS 4.36.2F creates Ethernet interfaces only for the ethN present at boot).
    Per planned host: it is in the deployed topology (plan deployed), its container runs, and on the EOS side each leaf
    port (eos_iface) is line-protocol up. Any failure is recorded per host, never raised."""
    from lab.eos_transport import TransportError, lab_transport
    pre = plan["container_prefix"]
    t = transport or lab_transport("docker", {d: d for d in plan["ceos"]}, pre, 60, out / "raw")
    rec = {}
    for k, h in sorted(plan["hosts"].items()):
        if k == "h1":
            continue
        r = {"container": pre + h["name"], "links": {}}
        rec[k] = r
        if not h.get("deployed"):
            r["error"] = f"{h['name']} not in the deployed topology: re-deploy the lab with the traffic hosts"
            continue
        st = run(["docker", "inspect", "-f", "{{.State.Running}}", pre + h["name"]], capture_output=True, text=True)
        if st.stdout.strip() != "true":
            r["error"] = f"container {pre + h['name']} not running"
            continue
        for x in h["links"]:
            try:
                up = _poll(lambda: line_up(t.run(x["leaf"], [f"show interfaces {x['eos_iface']}"])[0], x["eos_iface"]),
                           lab["link_timeout_s"], lab["poll_s"])
            except TransportError as e:
                up, r["error"] = False, f"{x['leaf']} {x['eos_iface']} ({x['eth']}): {type(e).__name__}: {e}"[:300]
            r["links"][x["eos_iface"]] = {"leaf": x["leaf"], "eth": x["eth"], "eos_up": bool(up)}
            if not up:
                r.setdefault("error", f"{x['leaf']} {x['eos_iface']} ({x['eth']}) not line-protocol up after {lab['link_timeout_s']} s")
    (out / "attach.json").write_text(json.dumps(rec, indent=1))
    return rec


def bond_lines(b: str, ifs: list[str], r: str | None) -> list[str]:
    """Shell lines that build the 802.3ad bond `b` over `ifs` (idempotent). The rendered leaf member rate is given when the bond is created; a bond that exists with another rate is set down before the
    change (lab: the change on a live bond left it at slow). Every line is one { } group, so in the
    `&&` chain a failed line stops the chain and never reaches a member's `ip link set ethN down` (lab: `A || B && C`
    flapped bonds)."""
    lines = [f"{{ ip link show {b} >/dev/null 2>&1 || ip link add {b} type bond mode 802.3ad"
             + (f" lacp_rate {r}" if r else "") + "; }"]
    if r:
        lines.append(f"{{ [ \"$(cat /sys/class/net/{b}/bonding/lacp_rate 2>/dev/null | cut -d' ' -f1)\" = {r} ] || "
                     f"{{ ip link set {b} down; ip link set {b} type bond lacp_rate {r}; }}; }}")
    for i in ifs:
        lines += [f"{{ [ \"$(cat /sys/class/net/{i}/master/uevent 2>/dev/null | grep -c INTERFACE={b})\" = 1 ] || "
                  f"{{ ip link set {i} down; ip link set {i} master {b}; }}; }}"]
    return lines


def bond_preproof(dk, container: str, rate: str, lab: dict) -> list:
    """Single-container check of the POD-3 host bond: in one Linux container (iproute2, bonding), build the bond
    with the POD-3 lines (bond_lines) over host_ifaces at HOST_LACP_RATE[rate] (EOS `lacp timer` keyword), bring it up
    as host_setup does, read sysfs back. Missing host_ifaces are created as one veth pair (container needs NET_ADMIN).
    PASS only when the bond reads the wanted rate. A bond already there before the run FAILs and nothing is built
    (it would not prove the create-time path)."""
    want = HOST_LACP_RATE.get(rate)
    if want is None:
        return [chk(f"bond pre-proof rate {rate}", False, f"not an EOS lacp timer keyword {sorted(HOST_LACP_RATE)}")]
    b, ifs = lab["host_bond"], list(lab["host_ifaces"])
    pre = _sh(dk, container, f"cat /sys/class/net/{b}/bonding/lacp_rate 2>/dev/null; true", check=False).strip()
    if pre:
        return [chk(f"bond pre-proof: no bond before the run ({b} absent)", False,
                    f"{b} already exists (lacp_rate {pre}): delete it (ip link del {b}) or use a fresh container")]
    mk = ("[ " + " -a ".join(f"-e /sys/class/net/{i}" for i in ifs) + " ] || "
          f"ip link add {ifs[0]} type veth peer name {ifs[1]}")
    err = None
    try:
        _sh(dk, container, " && ".join([mk, *bond_lines(b, ifs, want), *[f"ip link set {i} up" for i in ifs],
                                        f"ip link set {b} up"]))
    except RuntimeError as e:
        err = str(e)[:300]
    got = bond_sysfs_rate(_sh(dk, container, f"cat /sys/class/net/{b}/bonding/lacp_rate", check=False))
    return [chk(f"bond pre-proof: {b} built with the POD-3 lines", err is None, err or f"over {ifs}"),
            chk(f"bond pre-proof: {b} lacp_rate = {want} (HOST_LACP_RATE[{rate}]) read back from sysfs", got == want,
                f"reads {got}; before the setup {pre or 'no bond'}"),
            chk("bond pre-proof: /proc/net/bonding", "RECORD",
                re.sub(r"\s+", " ", _sh(dk, container, f"cat /proc/net/bonding/{b}", check=False))[:400])]


class NsExec:
    """docker exec into network namespaces of one container: node -> netns (None = the container's own namespace).
    The row's helpers (host_setup, stretch_probe, _captures, _collect) run unchanged through it (xdc2-preproof)."""

    def __init__(self, dk, container: str, ns: dict):
        self.dk, self.container, self.ns = dk, container, ns

    def argv(self, node: str, cmd: list[str]) -> list[str]:
        n = self.ns.get(node)
        return self.dk.argv(self.container, ["ip", "netns", "exec", n, *cmd] if n else cmd)

    def sh(self, node: str, script: str, timeout: int = 120, check: bool = True) -> str:
        n = self.ns.get(node)
        return self.dk.sh(self.container, f"ip netns exec {n} sh -c {shlex.quote(script)}" if n else script,
                          timeout=timeout, check=check)


def xdc2_preproof(dk, container: str, lab: dict, out: Path) -> list:
    """Single-container check of the XDC-2 positive half: in one Linux container (FRR image,
    privileged) two stretched hosts S1 and S2 (netns) are built by host_setup exactly as the row builds them (bond over
    the host interface, VLAN subinterface, address), with a leaf stand-in between them: the container's own namespace
    (bridge + VXLAN, captured on its underlay) and a far namespace (bridge + VXLAN). stretch_probe then runs the row's
    evidence commands and stretch_checks the row's verdict lines on them. PASS only when the setup, the read-back of
    both host interfaces and every row line pass. Values: the lab knobs xdc2_preproof (never a switch value).
    Namespaces already there FAIL and nothing is built; everything built is deleted at the end."""
    k = lab["xdc2_preproof"]
    ns = {"s1": k["netns"][0], "s2": k["netns"][1], "far": k["netns"][2], "leaf": None}
    nx = NsExec(dk, container, ns)
    pre = _sh(dk, container, "ip netns list 2>/dev/null; true", check=False)
    there = sorted(n for n in k["netns"] if re.search(rf"^{re.escape(n)}\b", pre, re.M))
    if there:
        return [chk("xdc2 pre-proof: no namespaces before the run", False,
                    f"{there} exist: ip netns del {' '.join(there)} (or use a fresh container)")]
    net = ipaddress.ip_network(k["subnet"])
    b, ifs, (ua, ub) = lab["host_bond"], list(lab["host_ifaces"]), k["underlay"]
    hosts = {}
    for key, leaf, off in (("s1", "leaf", k["host_offsets"][0]), ("s2", "far", k["host_offsets"][1])):
        hosts[key] = {"name": key, "pod": f"pre-proof {key}", "vlan": k["vlan"], "vrf": "-", "prefixlen": net.prefixlen,
                      "gw": str(net.network_address + k["gateway_offset"]), "subnet": str(net),
                      "ip": str(net.network_address + off), "bond": b, "dev": f"{b}.{k['vlan']}", "l2vni": k["vni"],
                      "lacp_rate": None, "links": [{"leaf": leaf, "iface": ifs[0], "lacp": True}]}
    v, port, plen = k["vni"], k["udp_port"], ipaddress.ip_network(k["underlay_net"]).prefixlen
    far = ns["far"]
    build = [*(f"ip netns add {n}" for n in k["netns"]),
             f"ip link add xpl1 type veth peer name {ifs[0]} netns {ns['s1']}",
             f"ip link add xpua type veth peer name xpub netns {far}",
             f"ip netns exec {far} ip link add xpl2 type veth peer name {ifs[0]} netns {ns['s2']}",
             f"ip addr add {ua}/{plen} dev xpua", "ip link set xpua up",
             f"ip netns exec {far} ip addr add {ub}/{plen} dev xpub", f"ip netns exec {far} ip link set xpub up",
             f"ip netns exec {far} ip link set lo up", "ip link add xpbr type bridge",
             f"ip link add xpvx type vxlan id {v} dstport {port} local {ua} remote {ub} dev xpua",
             # the leaf end of each host link is an 802.3ad partner (the row's bond lines), so the host bond negotiates
             *bond_lines("xplb", ["xpl1"], None), "ip link set xpl1 up", "ip link set xplb up",
             "ip link set xplb master xpbr", "ip link set xpvx master xpbr", "ip link set xpvx up", "ip link set xpbr up",
             f"ip netns exec {far} sh -c {shlex.quote(' && '.join(bond_lines('xplb', ['xpl2'], None)))}",
             f"ip netns exec {far} ip link add xpbr type bridge",
             f"ip netns exec {far} ip link add xpvx type vxlan id {v} dstport {port} local {ub} remote {ua} dev xpub",
             *(f"ip netns exec {far} ip link set {x} master xpbr" for x in ("xplb", "xpvx")),
             *(f"ip netns exec {far} ip link set {x} up" for x in ("xpl2", "xplb", "xpvx", "xpbr"))]
    rows, err = [], None
    try:
        for c in lab.get("host_prep") or []:             # installs need the container's network: before the netns
            _sh(dk, container, c, timeout=300)
        _sh(dk, container, " && ".join(build))
        for key in ("s1", "s2"):
            host_setup(nx, hosts[key], [], lab, None)
    except (RuntimeError, subprocess.SubprocessError) as e:
        err = f"{type(e).__name__}: {e}"[:300]
    rows.append(chk("xdc2 pre-proof: stretched hosts built with the row's host_setup (bond, VLAN, address) and the "
                    "leaf stand-in (bridge + VXLAN)", err is None, err or f"S1 {hosts['s1']['ip']} S2 {hosts['s2']['ip']} "
                    f"VLAN {k['vlan']} VNI {v}"))
    if err is None:
        for key, h in hosts.items():
            txt = _sh(nx, key, f"ip -d -o link show {h['dev']}; ip -o -4 addr show dev {h['dev']}", check=False)
            ok = (re.search(rf"\b{re.escape(h['dev'])}@{re.escape(b)}\b", txt) is not None
                  and re.search(rf"vlan protocol 802\.1Q id {h['vlan']}\b", txt) is not None
                  and f"inet {h['ip']}/{h['prefixlen']}" in txt)
            rows.append(chk(f"xdc2 pre-proof: {key} {h['dev']} read back (VLAN {h['vlan']} on {b}, {h['ip']})", ok,
                            re.sub(r"\s+", " ", txt)[:300]))
        try:
            gw = F.mac(_sh(nx, "leaf", "cat /sys/class/net/xpbr/address").strip())
            p = stretch_probe(nx, hosts["s1"], hosts["s2"], {"underlay": "xpua"}, {**lab, "udp_port": port}, out)
            pcaps = {kk: (out / x).read_bytes() for kk, x in p["pcaps"].items() if (out / x).exists()}
            rows += stretch_checks(hosts["s1"], hosts["s2"], p, pcaps, {"underlay": "xpua"}, port, gw)
        except (RuntimeError, ValueError, subprocess.SubprocessError) as e:
            rows.append(chk("xdc2 pre-proof: row evidence and verdict lines ran", False, f"{type(e).__name__}: {e}"[:300]))
    _sh(dk, container, "; ".join([*(f"ip netns del {n}" for n in k["netns"]), "ip link del xpua", "ip link del xpl1",
                                  "ip link del xpvx", "ip link del xpbr", "ip link del xplb", "true"]), check=False)
    return rows


def host_setup(dk, h: dict, routes: list[str], lab: dict, mtu: int | None) -> dict | None:
    """Bond (all links LACP) or the one link, VLAN subinterface, address, routes to the other hosts' subnets.
    Bond host: {'bond', 'want', 'sysfs'} = the lacp_rate set and the one the kernel reads back."""
    for c in lab.get("host_prep") or []:
        _sh(dk, h["name"], c, timeout=300)
    ifs = [x["iface"] for x in h["links"]]
    lines = []
    if h["bond"]:
        b = h["bond"]
        lines += bond_lines(b, ifs, h.get("lacp_rate"))
        parent = b
    else:
        parent = ifs[0]
    lines += [f"ip link set {i} up" for i in ifs] + [f"ip link set {parent} up"]
    if mtu:
        lines += [f"ip link set {i} mtu {mtu}" for i in ifs] + ([f"ip link set {parent} mtu {mtu}"] if h["bond"] else [])
    lines += [f"ip link show {h['dev']} >/dev/null 2>&1 || ip link add link {parent} name {h['dev']} type vlan id {h['vlan']}",
              f"ip link set {h['dev']} up", f"ip addr replace {h['ip']}/{h['prefixlen']} dev {h['dev']}"]
    if mtu:
        lines.append(f"ip link set {h['dev']} mtu {mtu}")
    lines += [f"ip route replace {s} via {h['gw']} dev {h['dev']}" for s in routes]
    _sh(dk, h["name"], " && ".join(lines))
    if h["bond"]:
        return {"bond": h["bond"], "want": h.get("lacp_rate"), "sysfs": bond_sysfs_rate(_sh(
            dk, h["name"], f"cat /sys/class/net/{h['bond']}/bonding/lacp_rate", check=False))}
    return None


def bond_sysfs_rate(text: str | None) -> str | None:
    """/sys/class/net/<bond>/bonding/lacp_rate ('fast 1' / 'slow 0') -> 'fast' / 'slow'; None when unreadable."""
    m = re.match(r"\s*(fast|slow) [01]\s*$", text or "")
    return m.group(1) if m else None


def _ping(dk, a, dst, lab, extra=""):
    o = _sh(dk, a["name"], f"ping -n -c {lab['ping_count']} -W {lab['ping_wait_s']} {extra} {dst} 2>&1; true")
    return ping_stats(o)


def _captures(dk, plan, lab, leaf, tag):
    run = []
    for i, eth in plan["uplinks"].items():
        k = f"uplink {i}"
        p, f = F.capture(dk, leaf, eth, f"udp port {plan['udp_port']}", f"{tag}_{re.sub(r'[^A-Za-z0-9]+', '_', i)}",
                         {**lab, "capture_s": lab["capture_s"]})
        run.append((k, f, p))
    time.sleep(lab["capture_start_s"])
    return run


def _collect(dk, leaf, run, out, tag):
    got = {}
    for k, f, p in run:
        p.wait(timeout=60)
        rel = f"pcap/{tag}_{re.sub(r'[^A-Za-z0-9]+', '_', k)}.pcap"
        try:
            F.fetch(dk, leaf, f, out / rel)
            got[k] = rel
        except RuntimeError:
            pass
    return got


def meter_start(dk, host: str, dst: str, interval_ms: int, seconds: int, dev: str | None = None) -> subprocess.Popen:
    return subprocess.Popen(dk.argv(host, ["sh", "-c", meter_cmd(dst, interval_ms, seconds, dev) + " 2>&1; true"]),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def _mac(dk, h):
    return _sh(dk, h["name"], f"cat /sys/class/net/{h['dev']}/address").strip()


def run_rows(out: Path, lab: dict, rows: list[str], design: dict | None = None) -> dict:
    from lab.eos_transport import TransportError, lab_transport
    plan = json.loads((out / "plan.json").read_text())
    pre = plan["container_prefix"]
    t = lab_transport("docker", {d: d for d in plan["ceos"]}, pre, 60, out / "raw")
    dk = F.Docker(pre, out / "raw" / "docker.jsonl")
    H = plan["hosts"]
    ph: dict = {"time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    att = json.loads((out / "attach.json").read_text()) if (out / "attach.json").exists() else {}
    bad_att = {k: v["error"] for k, v in att.items() if v.get("error")}
    fm, ov = plan["fabric_mtu"], vxlan_overhead(design)
    ipm = fm - ov if fm and ov else None
    leaf1 = H["h1"]["links"][0]["leaf"]
    h1 = H["h1"]
    setups: dict = {}
    try:
        subnets = sorted({h["subnet"] for k, h in H.items() if k not in plan["absent"]})
        others = [s for s in subnets if s != h1["subnet"]]
        if others:   # existing mechanism (idempotent): bond, VLAN subinterface, address, one route via the gateway
            F.host_setup(dk, h1["fd"], others[0], F.load_lab())
        for c in lab.get("host_prep") or []:                                    # iputils, tcpdump on H1
            _sh(dk, h1["name"], c, timeout=300)
        _sh(dk, h1["name"], " && ".join(f"ip route replace {s} via {h1['gw']} dev {h1['dev']}"
                                        for s in subnets if s != h1["subnet"]) or "true")
        for k, h in H.items():
            if k != "h1" and k not in bad_att and k not in plan["absent"] and k in att:
                setups[k] = host_setup(dk, h, [s for s in subnets if s != h["subnet"]], lab, ipm)
    except (TransportError, RuntimeError, subprocess.SubprocessError) as e:
        ph["prep_error"] = f"{type(e).__name__}: {e}"[:400]

    def gate(keys):
        for k in keys:
            if k in plan["absent"]:
                return None
            if k != "h1" and (k not in att or k in bad_att):
                return f"host {k} not attached: {bad_att.get(k, 'attach not run')}"
        return ph.get("prep_error")

    def pod1():
        h2 = H["h2"]
        _ping(dk, h2, h2["gw"], lab)        # H2's MAC learned on its leaves before the capture
        cap = _captures(dk, plan, lab, leaf1, "pod1")
        p = {"ping": _ping(dk, h1, h2["ip"], lab)}
        p["pcaps"] = _collect(dk, leaf1, cap, out, "pod1")
        p["h1_mac"], p["h2_mac"] = _mac(dk, h1), _mac(dk, h2)
        p["type2"] = {}
        for who, mac, leaves in (("H1", p["h1_mac"], [x["leaf"] for x in h2["links"]]), ("H2", p["h2_mac"], [leaf1])):
            for leaf in leaves:
                cmd = T2_CMD.format(mac=dotted(mac))
                p["type2"][f"{who}@{leaf}"] = _poll(lambda: (lambda d: d if mac_paths(d, mac) else None)(t.run(leaf, [cmd])[0]),
                                                    lab["settle_s"], lab["poll_s"]) or t.run(leaf, [cmd])[0]
        return p

    def pod2():
        h3 = H["h3"]
        _ping(dk, h3, h3["gw"], lab)        # H3's ARP entry on its leaf -> type-2 MAC-IP -> /32 on H1's leaf
        p0 = _poll(lambda: f"{h3['ip']}/32" in route_to(t.run(leaf1, [f"show ip route vrf {h1['vrf']} {h3['ip']}"])[0],
                                                         h1["vrf"], h3["ip"]), lab["settle_s"], lab["poll_s"])
        cap = _captures(dk, plan, lab, leaf1, "pod2")
        p = {"ping": _ping(dk, h1, h3["ip"], lab), "h3_host_route": bool(p0)}
        p["pcaps"] = _collect(dk, leaf1, cap, out, "pod2")
        n = _sh(dk, h1["name"], f"ip neigh show {h1['gw']} dev {h1['dev']}", check=False)
        m = re.search(r"lladdr (\S+)", n)
        p["gw_mac"] = m.group(1) if m else None
        p["h3_default_ttl"] = int(_sh(dk, h3["name"], "cat /proc/sys/net/ipv4/ip_default_ttl").strip())
        return p

    def pod3():
        h2 = H["h2"]
        M = lab["meter"]
        ifs = [x["iface"] for x in h2["links"]]
        pcs = lambda: {f"{x['leaf']}|{x['pc']}": t.run(x["leaf"], [f"show interfaces {x['pc']}"])[0] for x in h2["links"]}
        bond = lambda: _sh(dk, h2["name"], f"cat /proc/net/bonding/{h2['bond']}", check=False)
        tx = lambda: {i: int(_sh(dk, h2["name"], f"cat /sys/class/net/{i}/statistics/tx_packets").strip()) for i in ifs}
        p = {"pc_before": pcs(), "bond_before": bond()}
        # read back at the phase start: the bond's rate as the kernel runs it
        p["bond_rate"] = {**(setups.get("h2") or {"bond": h2["bond"], "want": h2.get("lacp_rate")}),
                          "sysfs": bond_sysfs_rate(_sh(dk, h2["name"], f"cat /sys/class/net/{h2['bond']}/bonding/lacp_rate",
                                                       check=False))}
        if p["bond_rate"]["sysfs"] is None or p["bond_rate"]["sysfs"] != p["bond_rate"].get("want"):
            return p                                     # judged FAIL with the cause; no meaningless loss measured
        total = M["pre_s"] + M["hold_s"] + M["tail_s"]
        mp = meter_start(dk, h2["name"], h1["ip"], M["interval_ms"], total)
        a = tx()
        time.sleep(M["pre_s"])
        b = tx()
        busy = max(ifs, key=lambda i: b[i] - a[i])
        x = next(x for x in h2["links"] if x["iface"] == busy)
        p["shut"] = {"iface": busy, "leaf": x["leaf"], "leaf_iface": x["eos_iface"], "eth": x["eth"], "utc": time.time(),
                     "method": "host-link-down"}
        _sh(dk, h2["name"], MEMBER_DOWN.format(iface=busy))
        time.sleep(lab["poll_s"] / 5)
        p["shut"]["leaf_carrier_after"] = _sh(dk, x["leaf"], f"cat /sys/class/net/{x['eth']}/carrier 2>/dev/null || echo 0",
                                              check=False).strip()
        p["shut"]["host_slave_mii_after"] = (bonding(bond())["slaves"].get(busy) or {}).get("mii")
        c = tx()
        time.sleep(M["hold_s"])
        d = tx()
        p["tx_after_shut"] = {i: d[i] - c[i] for i in ifs}
        mo, _ = mp.communicate(timeout=total + 30)
        p["meter_text"] = mo[-4000:]
        p["meter"] = {k: v for k, v in parse_meter(mo, M["interval_ms"]).items() if k != "rx_ts"}
        _sh(dk, h2["name"], MEMBER_UP.format(iface=busy))
        _poll(lambda: all(line_up(v, k.split("|")[1]) for k, v in pcs().items()) and bond_ok(bonding(bond()), ifs)[0],
              lab["lacp_timeout_s"], lab["poll_s"])
        p["pc_after"], p["bond_after"] = pcs(), bond()
        # carrier-keeping member failure: EOS shutdown of the busiest member (cEOS keeps the veth
        # carrier), so only LACP detects it; restore with no shutdown
        k = {}
        mp = meter_start(dk, h2["name"], h1["ip"], M["interval_ms"], total)
        a = tx()
        time.sleep(M["pre_s"])
        b = tx()
        busy = max(ifs, key=lambda i: b[i] - a[i])
        x = next(x for x in h2["links"] if x["iface"] == busy)
        k["shut"] = {"iface": busy, "leaf": x["leaf"], "leaf_iface": x["eos_iface"], "eth": x["eth"], "utc": time.time(),
                     "method": "eos-shutdown"}
        try:
            t.run(x["leaf"], ["configure", f"interface {x['eos_iface']}", "shutdown", "end"])
            time.sleep(lab["poll_s"] / 5)
            k["shut"]["host_carrier_after"] = _sh(dk, h2["name"], f"cat /sys/class/net/{busy}/carrier 2>/dev/null || echo 0",
                                                  check=False).strip()
            k["shut"]["leaf_carrier_after"] = _sh(dk, x["leaf"], f"cat /sys/class/net/{x['eth']}/carrier 2>/dev/null || echo 0",
                                                  check=False).strip()
            c = tx()
            time.sleep(M["hold_s"])
            d = tx()
            k["tx_after_shut"] = {i: d[i] - c[i] for i in ifs}
            mo, _ = mp.communicate(timeout=total + 30)
            k["meter_text"] = mo[-4000:]
            k["meter"] = {kk: v for kk, v in parse_meter(mo, M["interval_ms"]).items() if kk != "rx_ts"}
        finally:
            t.run(x["leaf"], ["configure", f"interface {x['eos_iface']}", "no shutdown", "end"])
        _poll(lambda: all(line_up(v, kk.split("|")[1]) for kk, v in pcs().items()) and bond_ok(bonding(bond()), ifs)[0],
              lab["lacp_timeout_s"], lab["poll_s"])
        k["pc_after"], k["bond_after"] = pcs(), bond()
        p["keep"] = k
        return p

    def xdc1():
        rh = H["remote"]
        _poll(lambda: F.evpn_paths(t.run(leaf1, [f"show bgp evpn route-type ip-prefix {rh['subnet']}"])[0]),
              lab["settle_s"], lab["poll_s"])
        cap = _captures(dk, plan, lab, leaf1, "xdc1")
        p = {"ping": _ping(dk, h1, rh["ip"], lab)}
        p["pcaps"] = _collect(dk, leaf1, cap, out, "xdc1")
        p["type5"] = t.run(leaf1, [T5_CMD.format(prefix=rh["subnet"])])[0]
        return p

    def xdc2():
        rh, h2 = H["remote"], H["h2"]
        p = {"type2_all": t.run(leaf1, [T2_ALL_CMD])[0]}
        if "s1" in H and gate(["s1", "s2"]) is None:        # positive half on the stretched VLAN
            s1, s2 = H["s1"], H["s2"]
            p.update(stretch_probe(dk, s1, s2, plan["stretch_uplinks"], {**lab, "udp_port": plan["udp_port"]}, out))
            p["stretch_t2"] = t.run(s1["links"][0]["leaf"], [T2_ALL_CMD])[0]
        o = _sh(dk, h2["name"], f"arping -c {lab['ping_count']} -w {lab['ping_count'] * lab['ping_wait_s']} -I {h2['dev']} {h1['ip']} 2>&1; true")
        p["arp_control"] = arping_stats(o)
        parent = rh["bond"] or rh["links"][0]["iface"]
        dev = f"{parent}.{h1['vlan']}"
        probe = _addr(h1["gw"], h1["prefixlen"], lab["probe_offset"])
        _sh(dk, rh["name"], f"ip link show {dev} >/dev/null 2>&1 || ip link add link {parent} name {dev} type vlan id {h1['vlan']}; "
                            f"ip link set {dev} up && ip addr replace {probe}/{h1['prefixlen']} dev {dev}")
        try:
            o = _sh(dk, rh["name"], f"arping -c {lab['ping_count']} -w {lab['ping_count'] * lab['ping_wait_s']} -I {dev} {h1['ip']} 2>&1; true")
            p["arp_cross"] = arping_stats(o)
        finally:
            if dev != rh["dev"]:
                _sh(dk, rh["name"], f"ip link del {dev}", check=False)
            else:
                _sh(dk, rh["name"], f"ip addr del {probe}/{h1['prefixlen']} dev {dev}", check=False)
        return p

    def ten1():
        h4 = H["h4"]
        return {"ping_14": _ping(dk, h1, h4["ip"], lab), "ping_41": _ping(dk, h4, h1["ip"], lab),
                "route": t.run(leaf1, [f"show ip route vrf {h1['vrf']} {h4['ip']}"])[0], "ping_gw": _ping(dk, h4, h4["gw"], lab)}

    def mtu1():
        if ipm is None:
            return {"error": f"no DF size: fabric MTU {fm} or {OVERHEAD_KEY} missing from the design JSON"}
        h3 = H["h3"]
        before = {d: _sh(dk, h1["name"], f"cat /sys/class/net/{d}/mtu").strip() for d in (h1["fd"]["iface"], h1["bond"], h1["dev"]) if d}
        try:
            for d in (h1["fd"]["iface"], h1["bond"], h1["dev"]):
                if d:
                    _sh(dk, h1["name"], f"ip link set {d} mtu {ipm + 1}")
            return {"mtu_before": before, "df_ok": _ping(dk, h1, h3["ip"], lab, f"-M do -s {ipm - 28}"),
                    "df_over": _ping(dk, h1, h3["ip"], lab, f"-M do -s {ipm - 27}")}
        finally:
            for d in (h1["dev"], h1["bond"], h1["fd"]["iface"]):
                if d:
                    _sh(dk, h1["name"], f"ip link set {d} mtu {before[d]}", check=False)

    plan_rows = {"POD-1": (["h1", "h2"], pod1), "POD-2": (["h1", "h3"], pod2), "POD-3": (["h1", "h2"], pod3),
                 "XDC-1": (["h1", "remote"], xdc1), "XDC-2": (["h1", "h2", "remote"], xdc2), "TEN-1": (["h1", "h4"], ten1),
                 "NS-1": ([], None), "MTU-1": (["h1", "h3"], mtu1)}
    for r in rows:
        keys, fn = plan_rows[r]
        if fn is None:
            ph[r] = {}
            continue
        if any(k in plan["absent"] for k in keys):
            ph[r] = {}
            continue
        why = gate(keys)
        if why:
            ph[r] = {"error": why}
            continue
        try:
            ph[r] = fn()
        except (TransportError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as e:
            ph[r] = {"error": f"{type(e).__name__}: {e}"[:400]}
        print(f"SUMMARY: ran {r} at {time.strftime('%H:%M:%S', time.gmtime())} UTC", flush=True)
    old = json.loads((out / "phases.json").read_text()) if (out / "phases.json").exists() else {}
    (out / "phases.json").write_text(json.dumps({**old, **ph}, indent=1))
    return ph


def arping_stats(text: str) -> dict:
    """busybox / iputils arping: 'Sent N probe(s)' and 'Received M response(s)'."""
    s = re.search(r"Sent (\d+) probe", text or "")
    r = re.search(r"Received (\d+) (?:response|reply)", text or "")
    return {"sent": int(s.group(1)) if s else 0, "received": int(r.group(1)) if r else None}



# ---------------------------------------------------------------- re-deploy script (pure) [rm -rf of a cEOS lab dir fails]

def new_lab_dir(w: str, commit: str, exists) -> str:
    """A lab directory never used before: <w>/lab-<commit>-traffic, then -traffic2, -traffic3, ... (exists(path) -> bool)."""
    base, n = f"{w}/lab-{commit}-traffic", 1
    while exists(base if n == 1 else f"{base}{n}"):
        n += 1
    return base if n == 1 else f"{base}{n}"


def traffic_up_script(lab_up: str, lab_dir: str, old_clab: str) -> str:
    """The lab's lab-up.sh rewritten for the traffic re-deploy: the lab is built in lab_dir (new, never reused), the old
    lab is destroyed from its own topology file WITHOUT --cleanup and its directory is never removed (cEOS leaves
    root-owned flash files: `rm -rf` as the user fails), and the lab dir is recorded in a current-lab file.
    Raises when an expected line of lab-up.sh is not found (the script changed: refuse rather than guess)."""
    out, seen = [], set()
    for ln in lab_up.splitlines():
        if ln.startswith("C=$1; W=$HOME/fullab; ") and "L=$W/lab-$C;" in ln:
            ln = ln.replace("L=$W/lab-$C;", f'L="{lab_dir}";')
            seen.add("L")
        elif "containerlab destroy" in ln:
            ln = (f'if [ -f "{old_clab}" ]; then timeout 600 containerlab destroy -t "{old_clab}" > "$W/destroy.log" 2>&1 || true; '
                  'else timeout 600 containerlab destroy --name "$(python3 -c "import yaml; print(yaml.safe_load(open(\'lab/fullab/bringup_lab.yml\'))[\'lab_name\'])")" '
                  '> "$W/destroy.log" 2>&1 || true; fi   # old lab, no clean-up (its dir may be half-removed)\n'
                  'left=$(docker ps -aq --filter label=containerlab | wc -l); [ "$left" -eq 0 ] || '
                  '{ echo "STAGE destroy FAIL: $left containerlab containers left ($(tail -1 "$W/destroy.log"))"; exit 1; }')
            seen.add("destroy")
        elif ln.startswith('rm -rf "$L"; mkdir -p "$L" "$B";'):
            ln = ('[ ! -e "$L" ] || { echo "STAGE lab dir $L exists (never reused)"; exit 1; }\n'
                  + ln.replace('rm -rf "$L"; ', "", 1))
            seen.add("rm")
        elif ln.startswith("printf '{\"commit\"") and "lab-up.json" in ln:
            ln = ln + '\necho "$L" > "$W/current-lab"'
            seen.add("labup")
        out.append(ln)
    miss = sorted({"L", "destroy", "rm", "labup"} - seen)
    if miss:
        raise ValueError(f"lab-up.sh lines not found for {miss}: refuse to rewrite")
    text = "\n".join(out) + "\n"
    if re.search(r"\brm -rf\b", text) or "--cleanup" in text:
        raise ValueError("rewritten lab-up.sh still removes a lab directory")
    return text


def load_design(p: Path | None) -> dict | None:
    return json.loads(p.read_text()) if p and p.exists() else None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=["plan", "attach", "run", "verdict", "meter", "up-script", "bond-preproof",
                                       "xdc2-preproof"])
    ap.add_argument("--container", help="bond-preproof / xdc2-preproof: full container name (Linux, iproute2)")
    ap.add_argument("--rate", help="bond-preproof: EOS lacp timer keyword (fast|normal)")
    ap.add_argument("--out", type=Path)
    ap.add_argument("--lab", type=Path, default=LAB)
    ap.add_argument("--configs-dir", type=Path)
    ap.add_argument("--topology", type=Path)
    ap.add_argument("--inventory", type=Path)
    ap.add_argument("--mgmt-network", type=Path, help="plan: JSON {subnet, reserved} (monitoring addresses kept free)")
    ap.add_argument("--rows", default=",".join(ROWS))
    ap.add_argument("--design", type=Path,
                    help="design JSON (out/design.json shape) with failover_max_loss_ms")
    ap.add_argument("--host")
    ap.add_argument("--dst")
    ap.add_argument("--interval-ms", type=int, default=10)
    ap.add_argument("--seconds", type=int, default=30)
    ap.add_argument("--prefix", default="clab-fullab-")
    ap.add_argument("--lab-up", type=Path, help="up-script: the lab's lab-up.sh")
    ap.add_argument("--lab-dir", help="up-script: the new lab directory")
    ap.add_argument("--old-clab", help="up-script: fullab.clab.yml of the running lab (destroyed without --cleanup)")
    a = ap.parse_args(argv)
    lab = load_lab(a.lab)
    rows = [r for r in a.rows.split(",") if r]
    if set(rows) - set(ROWS):
        ap.error(f"--rows takes {ROWS}")
    try:
        if a.action == "up-script":
            sys.stdout.write(traffic_up_script(a.lab_up.read_text(), a.lab_dir, a.old_clab))
            return 0
        if a.action == "bond-preproof":
            if not (a.container and a.rate and a.out):
                ap.error("bond-preproof needs --container, --rate and --out")
            a.out.mkdir(parents=True, exist_ok=True)
            rs = bond_preproof(F.Docker("", a.out / "docker.jsonl"), a.container, a.rate, lab)
            (a.out / "bond-preproof.json").write_text(json.dumps(rs, indent=1))
            print("\n".join(f"SUMMARY: {s_} {n}: {d}" for n, s_, d in rs))
            print(f"RESULT bond-preproof: {row_status(rs)}")
            return 0 if row_status(rs) == "PASS" else 1
        if a.action == "xdc2-preproof":
            if not (a.container and a.out):
                ap.error("xdc2-preproof needs --container and --out")
            a.out.mkdir(parents=True, exist_ok=True)
            rs = xdc2_preproof(F.Docker("", a.out / "docker.jsonl"), a.container, lab, a.out)
            (a.out / "xdc2-preproof.json").write_text(json.dumps(rs, indent=1))
            print("\n".join(f"SUMMARY: {s_} {n}: {d}" for n, s_, d in rs))
            st = "PASS" if rs and all(s_ == "PASS" for _, s_, _ in rs) else "FAIL"
            print(f"RESULT xdc2-preproof: {st}")
            return 0 if st == "PASS" else 1
        if a.action == "meter":
            dk = F.Docker(a.prefix, Path("/dev/null"))
            o, _ = meter_start(dk, a.host, a.dst, a.interval_ms, a.seconds).communicate(timeout=a.seconds + 30)
            print(json.dumps({k: v for k, v in parse_meter(o, a.interval_ms).items() if k != "rx_ts"}))
            return 0
        if a.action == "plan":
            topo = json.loads(a.topology.read_text())
            res = json.loads(a.mgmt_network.read_text())["reserved"] if a.mgmt_network else ()
            plan = build_plan(F.load_configs(a.configs_dir), topo, json.loads(a.inventory.read_text()), lab, res)
            a.out.mkdir(parents=True, exist_ok=True)
            (a.out / "plan.json").write_text(json.dumps(plan, indent=1))
            (a.out / "lab_topology_traffic.json").write_text(json.dumps(extended_topology(topo, plan, lab), indent=1))
            for k, h in sorted(plan["hosts"].items()):
                print(f"SUMMARY: {k} {h['name']} {h['ip']} VLAN {h['vlan']} VRF {h['vrf']} on "
                      f"{[(x['leaf'], x['leaf_iface']) for x in h['links']]}")
            for k, why in plan["absent"].items():
                print(f"SUMMARY: ABSENT {k}: {why}")
            print("RESULT plan: PASS")
            return 0
        if a.action == "attach":
            rec = attach(json.loads((a.out / "plan.json").read_text()), lab, a.out)
            bad = {k: v["error"] for k, v in rec.items() if v.get("error")}
            print(f"SUMMARY: verified {sorted(set(rec) - set(bad))}; failed {bad}")
            print(f"RESULT attach: {'PASS' if not bad else 'FAIL'}")
            return 0 if not bad else 1
        if a.action == "run":
            run_rows(a.out, lab, rows, load_design(a.design))
        lines, st = judge(a.out, rows, load_design(a.design))
        print("\n".join(lines))
        return 0 if st and all(v == "PASS" for v in st.values()) else 1
    except (ValueError, KeyError, OSError) as e:
        print(f"ERROR {type(e).__name__}: {e}"[:600], file=sys.stderr)
        print(f"RESULT {a.action}: FAIL")
        return 2


if __name__ == "__main__":
    sys.exit(main())
