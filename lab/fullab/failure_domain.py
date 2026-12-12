"""lab pod failure-domain tests on the cEOS lab: two pods, one VRF, Linux test hosts.

  T1  cross-pod routed ping with captures: host A (pod A) pings host B (pod B) in one VRF. tcpdump on host A, on every
      fabric uplink of pod A's leaf and on host B. Checked: VXLAN VNI = the VRF's L3 VNI, outer VTEPs, inner router MACs
      (leaf system MACs read live, cross-checked with the EvpnRouterMac community of the type-5 path), TTL 64-63-62.
  T2  EVPN routes received vs importable on the pod A leaf, plain and with route-target constraint (rt-membership,
      lab-only lines; a rejection by EOS is recorded, not failed). Checked: pod B type-5 routes arrive, pod B type-2
      routes do not, unless they carry a stretched-VLAN route-target (pod boundary RCF on the pod spines).
  T3  /32 host routes of the VRF on the pod A leaf before and after adding hosts in pod B.
      EXPECTATION (host routes stop at the pod spine boundary): NO change on the pod A leaf; a pod B control leaf
      must show the new /32s (otherwise the test proves nothing and fails).

Test hosts are Linux containers (lab topology nodes with groups.role = host_role), not cEOS loopbacks in the VRF:
a loopback is a connected /32 that the leaf redistributes as type-5, which the pod boundary passes, so T3 would be
polluted, and a ping sourced on the leaf starts at the leaf (no 64-63-62 on the wire). A host on a LACP member port
gets a Linux 802.3ad bond and a VLAN subinterface, so the rendered leaf config is used unchanged.

  python3 -m lab.fullab.failure_domain plan --configs-dir DIR --topology lab_topology_input.json --out OUT [--vrf V]
  python3 -m lab.fullab.failure_domain run --out OUT [--only T1,T2,T3] [--insecure]
  python3 -m lab.fullab.failure_domain verdict --out OUT

plan writes OUT/plan.json; run executes the phases (eAPI for EOS reads and config, docker exec for hosts and tcpdump),
writes OUT/phases.json, OUT/pcap/*.pcap and OUT/raw/ (every eAPI reply), then prints the verdict; verdict recomputes it
offline from OUT. Output: SUMMARY: PASS|FAIL|RECORD lines, RESULT <test>: lines, RESULT: PASS|FAIL. Exit 0 only on PASS.
Credentials: EOS_USERNAME / EOS_PASSWORD.
"""
from __future__ import annotations

import argparse
import base64
import ipaddress
import json
import re
import struct
import subprocess
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from lab.checks.intent import _blocks, norm_iface, parse_config, pod_of  # noqa: E402
from lab.clab_topology import clab_interface  # noqa: E402

LAB = ROOT / "lab/fullab/failure_domain_lab.yml"
BGP_ROUTE_TYPES = ("ebgp", "ibgp", "bgp")
TESTS = ("T1", "T2", "T3")


# ---------------------------------------------------------------- config facts (pure)

def mac(s: str | None) -> str | None:
    """'0200.0000.00aa' / '02:00:00:00:00:AA' -> '02:00:00:00:00:aa'."""
    if not s:
        return None
    h = re.sub(r"[^0-9a-fA-F]", "", s).lower()
    return ":".join(h[i:i + 2] for i in range(0, 12, 2)) if len(h) == 12 else None


def vlan_list(spec: str) -> set[int]:
    out = set()
    for part in spec.split(","):
        a, _, b = part.strip().partition("-")
        if a.isdigit():
            out |= set(range(int(a), int(b or a) + 1))
    return out


def leaf_facts(text: str) -> dict:
    """intent.parse_config facts plus what the lab tests need: SVIs per VLAN, virtual-router MAC, VXLAN UDP port,
    LACP members, trunk VLANs, EVPN import route-targets per VLAN/VRF, the overlay peer group, extcommunity lists."""
    f = parse_config(text)
    f.update(svi={}, vrmac=None, udp_port=None, members={}, trunk={}, rt_vlan={}, rt_vrf={}, overlay_pg=None,
             extcomm={}, pc_of={})
    for head, body in _blocks(text):
        w = head.split()
        if head.startswith("interface "):
            name = norm_iface(w[1])
            vrf = next((b.split()[1] for b in body if b.startswith("vrf ")), None)
            addr = next((m.group(1) for b in body for m in [re.match(r"^ip address (?:virtual )?(\S+/\d+)$", b)] if m), None)
            if name.startswith("Vlan") and vrf and addr:
                f["svi"][int(name[4:])] = {"vrf": vrf, "cidr": addr}
            for b in body:
                m = re.match(r"^channel-group (\d+) mode (\S+)$", b)
                if m:
                    f["members"][name] = {"pc": f"Port-Channel{m.group(1)}", "mode": m.group(2)}
                m = re.match(r"^switchport trunk allowed vlan (\S+)$", b)
                if m:
                    f["trunk"][name] = sorted(vlan_list(m.group(1)))
                m = re.match(r"^switchport access vlan (\d+)$", b)
                if m:
                    f["trunk"][name] = [int(m.group(1))]
                m = re.match(r"^vxlan udp-port (\d+)$", b)
                if m and name == "Vxlan1":
                    f["udp_port"] = int(m.group(1))
        elif head.startswith("ip virtual-router mac-address "):
            f["vrmac"] = mac(w[-1])
        elif head.startswith("ip extcommunity-list ") and len(w) >= 6 and w[3] == "permit" and w[4] == "rt":
            f["extcomm"].setdefault(w[2], []).append(w[5])
        elif head.startswith("router bgp "):
            cur = None
            for b in body:
                m = re.match(r"^(vlan|vrf) (\S+)$", b)
                if m:
                    cur = (m.group(1), m.group(2))
                    continue
                if b.startswith("address-family "):
                    cur = None
                m = re.match(r"^neighbor (\d+\.\d+\.\d+\.\d+) peer[- ]group (\S+)$", b)
                if m and any(ip == m.group(1) for ip, _ in f["overlay"]):
                    f["overlay_pg"] = m.group(2)
                m = re.match(r"^route-target (?:both|import)(?: evpn)? (\S+)$", b)
                if m and cur:
                    key = "rt_vlan" if cur[0] == "vlan" else "rt_vrf"
                    f[key].setdefault(cur[1], []).append(m.group(1))
    return f


def load_configs(d: Path) -> dict[str, str]:
    out = {}
    for p in sorted(Path(d).glob("*.cfg")):
        m = re.search(r"^hostname (\S+)", p.read_text(), re.M)
        if not m or m.group(1) != p.stem:
            continue          # variants (another file for the same hostname) are not lab devices
        out[p.stem] = p.read_text()
    if not out:
        raise ValueError(f"no rendered <hostname>.cfg in {d}")
    return out


def load_lab(path: Path = LAB) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


# ---------------------------------------------------------------- plan (pure)

def _host_attach(topo: dict, host: str) -> tuple[str, str, str]:
    """(leaf node, leaf EOS interface, host Linux interface) of the host's one link to a cEOS node."""
    kinds = {n["name"]: n["kind"] for n in topo["nodes"]}
    ends = []
    for ln in topo["links"]:
        a, b = ln["a"], ln["b"]
        for me, other in ((a, b), (b, a)):
            if me["node"] == host and kinds.get(other["node"]) == "arista_ceos":
                ends.append((other["node"], norm_iface(other["interface"]), me["interface"]))
    if len(ends) != 1:
        raise ValueError(f"test host {host}: want one link to a cEOS leaf, topology has {len(ends)}")
    return ends[0]


def _offset(cidr: str, off: int) -> str:
    net = ipaddress.ip_interface(cidr).network
    ip = net.network_address + off
    if ip not in net or ip in (net.network_address, net.broadcast_address) or str(ip) == cidr.split("/")[0]:
        raise ValueError(f"host offset {off} is not a free host of {net}")
    return str(ip)


def build_plan(configs: dict[str, str], topo: dict, lab: dict, vrf: str | None = None,
               pods: tuple[str, str] | None = None) -> dict:
    facts = {d: leaf_facts(t) for d, t in configs.items()}
    nodes = {n["name"]: n for n in topo["nodes"]}
    hosts = sorted(n["name"] for n in topo["nodes"] if n["kind"] == "linux"
                   and (n.get("groups") or {}).get("role") == lab["host_role"])
    by_pod: dict[str, list[str]] = {}
    for h in hosts:
        by_pod.setdefault((nodes[h].get("groups") or {}).get("pod") or pod_of(_host_attach(topo, h)[0]), []).append(h)
    if pods is None:
        if len(by_pod) != 2:
            raise ValueError(f"want test hosts in exactly two pods, topology has {sorted(by_pod)}")
        pods = tuple(sorted(by_pod))
    pod_a, pod_b = pods
    att = {}
    for tag, pod in (("a", pod_a), ("b", pod_b)):
        if pod not in by_pod:
            raise ValueError(f"no test host ({lab['host_role']}) in pod {pod}")
        h = by_pod[pod][0]
        leaf, liface, hiface = _host_attach(topo, h)
        if leaf not in facts:
            raise ValueError(f"{leaf} (leaf of {h}) has no rendered config")
        att[tag] = {"name": h, "leaf": leaf, "leaf_iface": liface, "iface": hiface}
    fa, fb = facts[att["a"]["leaf"]], facts[att["b"]["leaf"]]

    def svi_vlans(f, a):
        member = f["members"].get(a["leaf_iface"])
        port = member["pc"] if member else a["leaf_iface"]
        allowed = set(f["trunk"].get(port, []))
        return {v: s for v, s in f["svi"].items() if v in allowed}, member

    va, mem_a = svi_vlans(fa, att["a"])
    vb, mem_b = svi_vlans(fb, att["b"])
    common = sorted(v for v in set(fa["vrf_vnis"]) & set(fb["vrf_vnis"]) if fa["vrf_vnis"][v] == fb["vrf_vnis"][v]
                    and any(s["vrf"] == v for s in va.values()) and any(s["vrf"] == v for s in vb.values()))
    if vrf is None:
        if not common:
            raise ValueError("no VRF with the same L3 VNI and a host-facing SVI on both leaves")
        vrf = common[0]
    elif vrf not in common:
        raise ValueError(f"VRF {vrf} not usable on both leaves (usable: {common})")
    lab_off, n_add = int(lab["host_offset"]), int(lab["added_hosts"])
    if n_add < 1:
        raise ValueError(f"added_hosts must be >= 1 (test 3 adds that many host addresses), got {n_add}")
    for tag, f, vs, mem in (("a", fa, va, mem_a), ("b", fb, vb, mem_b)):
        vlan = min(v for v, s in vs.items() if s["vrf"] == vrf)
        cidr = vs[vlan]["cidr"]
        net = ipaddress.ip_interface(cidr).network
        bond = lab["host_bond"] if mem else None
        att[tag].update(vlan=vlan, gw=cidr.split("/")[0], prefixlen=net.prefixlen, subnet=str(net),
                        ip=_offset(cidr, lab_off), lacp=bool(mem), bond=bond,
                        dev=f"{bond or att[tag]['iface']}.{vlan}")
    att["b"]["added"] = [_offset(f"{att['b']['gw']}/{att['b']['prefixlen']}", lab_off + i) for i in range(1, n_add + 1)]
    if fa["vrmac"] is None or fa["udp_port"] is None or fb["vrmac"] is None:
        raise ValueError("leaf config lacks ip virtual-router mac-address or vxlan udp-port")

    def vtep(d):
        return facts[d]["loopbacks"].get(facts[d]["vxlan_source"] or "")

    leaves = {d for d, f in facts.items() if f["vrf_vnis"].get(vrf) is not None and vtep(d)}
    pod_b_leaves = sorted(d for d in leaves if pod_of(d) == pod_b)
    serving_b = sorted(d for d in pod_b_leaves if any(s["vrf"] == vrf and str(ipaddress.ip_interface(s["cidr"]).network)
                                                      == att["b"]["subnet"] for s in facts[d]["svi"].values()))
    esi_b = set(facts[att["b"]["leaf"]]["esis"])
    # ES peers of host B's port: the other pod B leaves that configure the ESI of host B's Port-Channel. Host B has ONE
    # link (lab test host), so their copy of that ES is down. EOS then holds host B's type-2 MAC-IP (MAC on Vxlan1) but
    # installs no /32 in the VRF for a MAC-IP whose ESI is a locally configured ES (seen on DC1-POD02-L2: type-2 with RT
    # 50022:50022 and ESI 0000:0000:0201:0002:0001 received, MAC on Vx1, VRF route only the connected /24; L3: /32).
    # They are not expected to have host B's /32 (recorded, not counted) [lab topology: single-homed host on an ES].
    pc_b = (fb["members"].get(att["b"]["leaf_iface"]) or {}).get("pc")
    esi_hb = next((e for e, i in (fb.get("esi_info") or {}).items() if i.get("intf") == pc_b), None)
    es_peers_b = sorted(d for d in pod_b_leaves if d != att["b"]["leaf"] and esi_hb and esi_hb in facts[d]["esis"])
    control = [d for d in pod_b_leaves if d != att["b"]["leaf"] and not (set(facts[d]["esis"]) & esi_b)] or \
              [d for d in pod_b_leaves if d != att["b"]["leaf"]]
    if not control:
        raise ValueError(f"no second leaf with VRF {vrf} in {pod_b} for the T3 control")
    rid = {d: f["router_id"] for d, f in facts.items() if f["router_id"]}
    lo0 = {f["loopbacks"].get("Loopback0"): d for d, f in facts.items() if f["loopbacks"].get("Loopback0")}
    leaf_a = att["a"]["leaf"]
    spines_a = sorted({lo0[ip] for ip, _ in fa["overlay"] if ip in lo0})
    stretched = sorted({rt for d in spines_a for lst in facts[d]["extcomm"].values() for rt in lst})
    model_a = nodes[leaf_a]["model"]
    uplinks = {i: clab_interface(topo, nodes[leaf_a], i) for i in fa["routed_ifaces"]}
    for i in uplinks:
        if i not in topo["models"][model_a]["interfaces"]:
            raise ValueError(f"{leaf_a} uplink {i} not in model {model_a}")
    import_rts = sorted({rt for lst in list(fa["rt_vlan"].values()) + list(fa["rt_vrf"].values()) for rt in lst})
    need = sorted({leaf_a, att["b"]["leaf"], control[0], *serving_b, *spines_a})
    missing = [d for d in need if d not in nodes or "mgmt_ipv4" not in nodes[d]]
    if missing:
        raise ValueError(f"devices without a management address in the topology input: {missing}")
    prefix = lab["container_prefix"].format(lab_name=topo["lab_name"])
    return {
        "pod_a": pod_a, "pod_b": pod_b, "vrf": vrf, "l3vni": fa["vrf_vnis"][vrf],
        "vrf_rts": fa["rt_vrf"].get(vrf, []), "udp_port": fa["udp_port"], "vrmac_a": fa["vrmac"], "vrmac_b": fb["vrmac"],
        "host_a": att["a"], "host_b": att["b"], "leaf_a": leaf_a, "leaf_b": att["b"]["leaf"], "control_leaf": control[0],
        "leaf_a_vtep": vtep(leaf_a), "leaf_a_rid": rid.get(leaf_a), "uplinks": uplinks,
        "vtep_dev": {vtep(d): d for d in serving_b}, "esi_host_b": esi_hb, "es_peers_b": es_peers_b, "pod_b_vteps": sorted(vtep(d) for d in pod_b_leaves),
        "rid_pod": {r: pod_of(d) for d, r in rid.items()}, "spines_a": spines_a, "stretched_rts": stretched,
        "import_rts": import_rts, "overlay": {d: [ip for ip, _ in facts[d]["overlay"]] for d in need},
        "asn": {d: facts[d]["asn"] for d in need}, "overlay_pg": {d: facts[d]["overlay_pg"] for d in need},
        "targets": {d: nodes[d]["mgmt_ipv4"] for d in need}, "container_prefix": prefix,
        "ceos": sorted(d for d in need), "ttl0": int(lab["host_ttl"]),
    }


# ---------------------------------------------------------------- pcap decode (pure, standard library)

def read_pcap(data: bytes) -> list[tuple[int, bytes]]:
    """[(linktype, frame)] of a libpcap file (micro- or nanosecond, either byte order)."""
    if len(data) < 24:
        raise ValueError("pcap shorter than its global header")
    magic = data[:4]
    order = {b"\xd4\xc3\xb2\xa1": "<", b"\x4d\x3c\xb2\xa1": "<", b"\xa1\xb2\xc3\xd4": ">", b"\xa1\xb2\x3c\x4d": ">"}.get(magic)
    if order is None:
        raise ValueError(f"not a pcap file (magic {magic.hex()})")
    linktype = struct.unpack(order + "I", data[20:24])[0]
    out, off = [], 24
    while off + 16 <= len(data):
        incl = struct.unpack(order + "I", data[off + 8:off + 12])[0]
        out.append((linktype, data[off + 16:off + 16 + incl]))
        off += 16 + incl
    return out


def _m(b: bytes) -> str:
    return ":".join(f"{x:02x}" for x in b)


def decode(frame: bytes, linktype: int = 1, udp_port: int | None = None) -> dict | None:
    """Ethernet (1) or Linux cooked (113) frame -> {src_mac, dst_mac, ip:{src,dst,ttl,proto}, icmp_type, vxlan:{vni,
    flags, inner}}; None for anything that is not IPv4."""
    if linktype == 1:
        if len(frame) < 14:
            return None
        d = {"dst_mac": _m(frame[0:6]), "src_mac": _m(frame[6:12])}
        et, off = struct.unpack("!H", frame[12:14])[0], 14
    elif linktype == 113:
        d = {"dst_mac": None, "src_mac": _m(frame[6:12]) if frame[4:6] == b"\x00\x06" else None}
        et, off = struct.unpack("!H", frame[14:16])[0], 16
    else:
        raise ValueError(f"unsupported pcap linktype {linktype}")
    while et in (0x8100, 0x88A8) and len(frame) >= off + 4:
        d.setdefault("vlans", []).append(struct.unpack("!H", frame[off:off + 2])[0] & 0x0FFF)
        et, off = struct.unpack("!H", frame[off + 2:off + 4])[0], off + 4
    if et != 0x0800 or len(frame) < off + 20:
        return None
    ihl = (frame[off] & 0x0F) * 4
    d["ip"] = {"src": str(ipaddress.IPv4Address(frame[off + 12:off + 16])),
               "dst": str(ipaddress.IPv4Address(frame[off + 16:off + 20])), "ttl": frame[off + 8], "proto": frame[off + 9]}
    l4 = off + ihl
    if d["ip"]["proto"] == 1 and len(frame) > l4:
        d["icmp_type"] = frame[l4]
    if d["ip"]["proto"] == 17 and len(frame) >= l4 + 16:
        dport = struct.unpack("!H", frame[l4 + 2:l4 + 4])[0]
        if udp_port is not None and dport == udp_port:
            vx = frame[l4 + 8:l4 + 16]
            d["vxlan"] = {"flags": vx[0], "vni": int.from_bytes(vx[4:7], "big"), "inner": decode(frame[l4 + 16:], 1)}
    return d


def echo_requests(pkts: list[dict], src: str, dst: str) -> list[dict]:
    return [p for p in pkts if p and p.get("icmp_type") == 8 and p["ip"]["src"] == src and p["ip"]["dst"] == dst]


# ---------------------------------------------------------------- EOS reply readers (pure)

def strings(x) -> list[str]:
    out, stack = [], [x]
    while stack:
        y = stack.pop()
        if isinstance(y, str):
            out.append(y)
        elif isinstance(y, dict):
            stack.extend(y.values())
        elif isinstance(y, list):
            stack.extend(y)
    return out


def rts_of(path: dict) -> set[str]:
    """Route-targets of one EVPN path: 'Route-Target-AS:<rt>' strings in routeDetail.extCommunities (ANTA-documented form)."""
    return {s.split(":", 1)[1] for s in strings((path.get("routeDetail") or {}).get("extCommunities") or [])
            if s.startswith("Route-Target-AS:")}


def router_mac_of(path: dict) -> str | None:
    """EvpnRouterMac:<mac> anywhere in the path (string form ASSUMED by analogy with Route-Target-AS)."""
    for s in strings(path):
        m = re.match(r"^EvpnRouterMac:(\S+)$", s)
        if m:
            return mac(m.group(1))
    return None


ROUTE_TYPES = {"mac-ip": "mac-ip", "ip-prefix": "ip-prefix", "imet": "imet", "auto-discovery": "auto-discovery",
               "ethernet-segment": "ethernet-segment"}


def evpn_paths(doc: dict) -> list[dict]:
    """[{key, type, rd, rd_ip, rts, nexthop, router_mac}] per path of `show bgp evpn` style replies
    (evpnRoutes -> key -> routeKeyDetail.rd / evpnRoutePaths[])."""
    if not isinstance(doc, dict) or not isinstance(doc.get("evpnRoutes"), dict):
        raise ValueError("reply has no 'evpnRoutes' mapping")
    out = []
    for key, r in doc["evpnRoutes"].items():
        kd = r.get("routeKeyDetail") or {}
        rd = kd.get("rd") or (re.search(r"RD: (\S+)", key) or [None, None])[1]
        typ = kd.get("entryType") or next((t for t in ROUTE_TYPES if f" {t} " in f" {key} "), "unknown")
        for p in r.get("evpnRoutePaths") or []:
            out.append({"key": key, "type": typ, "rd": rd, "rd_ip": (rd or "").rsplit(":", 1)[0], "rts": sorted(rts_of(p)),
                        "nexthop": p.get("nextHop"), "router_mac": router_mac_of(p), "has_detail": "routeDetail" in p})
    return out


def host_routes(doc: dict, vrf: str) -> dict[str, str]:
    """{prefix: routeType} of the /32 routes of one VRF in `show ip route vrf <vrf>`."""
    r = ((doc.get("vrfs") or {}).get(vrf) or {}).get("routes")
    if not isinstance(r, dict):
        raise ValueError(f"reply has no vrfs.{vrf}.routes mapping")
    return {p: (x or {}).get("routeType") for p, x in r.items() if p.endswith("/32")}


# ---------------------------------------------------------------- verdicts (pure)

def row(name: str, ok: bool | None, detail: str) -> tuple[str, str, str]:
    """ok None = RECORD (an observation, not a pass criterion)."""
    return (name, "RECORD" if ok is None else ("PASS" if ok else "FAIL"), detail)


def t1_rows(plan: dict, ph: dict, pcaps: dict[str, bytes]) -> list:
    a, b, ttl0, port = plan["host_a"], plan["host_b"], plan["ttl0"], plan["udp_port"]
    rows = []
    png = ph.get("ping") or {}
    rows.append(row("T1 ping host A -> host B", bool(png.get("sent")) and png.get("received") == png.get("sent"),
                    f"{png.get('received')}/{png.get('sent')} from {a['ip']} to {b['ip']} (VRF {plan['vrf']})"))

    def pk(name):
        return [decode(f, lt, port) for lt, f in read_pcap(pcaps[name])] if name in pcaps else []

    w = ph.get("warm") or {}
    rows.append(row("T1 host B /32 on every serving pod B leaf (not host B's ES peers) before the ping",
                    bool(w.get("host_b_route_on")) and not w.get("missing"),
                    f"on {w.get('host_b_route_on')}, missing {w.get('missing')}, gateway replies {w.get('gateway_replies')}"))
    if plan.get("es_peers_b"):
        rows.append(row("T1 host B's ES peers (local ES down: no /32 by EOS design)", None,
                        f"{plan['es_peers_b']} share ESI {plan.get('esi_host_b')}; host B is single-homed in the lab"))
    ra = echo_requests(pk("host_a"), a["ip"], b["ip"])
    ok = bool(ra) and all(p["ip"]["ttl"] == ttl0 and p["dst_mac"] == plan["vrmac_a"] for p in ra)
    rows.append(row(f"T1 host A sends TTL {ttl0} to the virtual-router MAC", ok,
                    f"{len(ra)} requests, ttl {sorted({p['ip']['ttl'] for p in ra})}, dst mac "
                    f"{sorted({p['dst_mac'] for p in ra})} want {plan['vrmac_a']}"))
    vx = []
    for i in plan["uplinks"]:
        for p in pk(f"uplink {i}"):
            inner = (p or {}).get("vxlan", {}).get("inner")
            if inner and echo_requests([inner], a["ip"], b["ip"]):
                vx.append((i, p))
    rows.append(row("T1 echo requests seen VXLAN-encapsulated on a pod A leaf uplink", bool(vx),
                    f"{len(vx)} on {sorted({i for i, _ in vx})} of {sorted(plan['uplinks'])}"))
    vnis = sorted({p["vxlan"]["vni"] for _, p in vx})
    rows.append(row("T1 VXLAN VNI = the VRF's L3 VNI", bool(vx) and vnis == [plan["l3vni"]],
                    f"vni {vnis} want {plan['l3vni']} (VRF {plan['vrf']})"))
    dsts = sorted({p["ip"]["dst"] for _, p in vx})
    srcs = sorted({p["ip"]["src"] for _, p in vx})
    ok = bool(vx) and srcs == [plan["leaf_a_vtep"]] and len(dsts) == 1 and dsts[0] in plan["vtep_dev"]
    rows.append(row("T1 outer src = pod A leaf VTEP, dst = a pod B leaf VTEP serving host B's subnet", ok,
                    f"src {srcs} want {plan['leaf_a_vtep']}; dst {dsts} "
                    f"({[plan['vtep_dev'].get(x, 'not a serving pod B leaf') for x in dsts]})"))
    egress = plan["vtep_dev"].get(dsts[0]) if len(dsts) == 1 else None
    sysmac = {d: mac((v or {}).get("systemMacAddress")) for d, v in (ph.get("show_version") or {}).items()}
    smacs = sorted({p["vxlan"]["inner"]["src_mac"] for _, p in vx})
    want = sysmac.get(plan["leaf_a"])
    rows.append(row("T1 inner src MAC = pod A leaf router MAC (system MAC)", bool(vx) and want is not None and smacs == [want],
                    f"inner src {smacs} want {want}"))
    dmacs = sorted({p["vxlan"]["inner"]["dst_mac"] for _, p in vx})
    want = sysmac.get(egress)
    rows.append(row("T1 inner dst MAC = router MAC of the egress pod B leaf", bool(vx) and want is not None and dmacs == [want],
                    f"inner dst {dmacs} want {want} ({egress})"))
    rmacs = sorted({p["router_mac"] for p in ph.get("type5_paths") or [] if p["nexthop"] in dsts and p["router_mac"]})
    if not rmacs:
        rows.append(row("T1 EvpnRouterMac community of the type-5 path = inner dst MAC", None,
                        "no EvpnRouterMac in the type-5 reply for that next hop (reply shape unverified)"))
    else:
        rows.append(row("T1 EvpnRouterMac community of the type-5 path = inner dst MAC", rmacs == dmacs,
                        f"community {rmacs}, inner dst {dmacs}"))
    ittl = sorted({p["vxlan"]["inner"]["ip"]["ttl"] for _, p in vx})
    rows.append(row(f"T1 inner TTL = {ttl0 - 1} on the uplink", bool(vx) and ittl == [ttl0 - 1], f"inner ttl {ittl}"))
    direct = egress == plan["leaf_b"]
    rows.append(row("T1 path", None, f"tunnel to {egress}: " + ("the leaf of host B (one routed hop per leaf)" if direct
                    else f"not the leaf of host B ({plan['leaf_b']}); pod A holds only the pod B subnet route, so the "
                         "egress leaf re-routes to host B inside pod B")))
    want_ttl = ttl0 - 2 if direct else ttl0 - 3
    rb = echo_requests(pk("host_b"), a["ip"], b["ip"])
    rows.append(row(f"T1 host B receives TTL {want_ttl}", bool(rb) and all(p["ip"]["ttl"] == want_ttl for p in rb),
                    f"{len(rb)} requests, ttl {sorted({p['ip']['ttl'] for p in rb})}"))
    hb = mac(ph.get("host_b_mac"))
    # EOS: "The virtual MAC address is only for inbound packets and never used in the source field of outbound packets"
    # (EOS User Manual, VRRP and VARP). The last routed hop is host B's leaf, so the frame source is its system MAC.
    want = sysmac.get(plan["leaf_b"])
    ok = bool(rb) and want is not None and all(p["dst_mac"] == hb and p["src_mac"] == want for p in rb)
    rows.append(row("T1 host B frame: src = host B leaf router MAC (system MAC), dst = host B MAC", ok,
                    f"src {sorted({p['src_mac'] for p in rb})} want {want} ({plan['leaf_b']}); dst "
                    f"{sorted({p['dst_mac'] for p in rb})} want {hb}"))
    return rows


def classify(plan: dict, paths: list[dict]) -> dict:
    """Received paths (RD not the pod A leaf's own) by origin pod and type, and how many carry an import RT of the leaf."""
    imp = set(plan["import_rts"])
    own = plan["leaf_a_rid"]
    c = {"received": 0, "importable": 0, "not_importable": 0, "by": {}}
    for p in paths:
        if p["rd_ip"] == own:
            continue
        c["received"] += 1
        hit = bool(set(p["rts"]) & imp)
        c["importable" if hit else "not_importable"] += 1
        k = f"{plan['rid_pod'].get(p['rd_ip'], 'other')} {p['type']}"
        c["by"][k] = c["by"].get(k, 0) + 1
    return c


def summary_counts(doc: dict) -> dict:
    peers = ((doc.get("vrfs") or {}).get("default") or {}).get("peers") or {}
    return {ip: {k: p.get(k) for k in ("peerState", "prefixReceived", "prefixAccepted")} for ip, p in peers.items()}


def t2_rows(plan: dict, ph: dict) -> list:
    rows = []
    plain = ph.get("plain") or {}
    paths = evpn_paths(plain["routes"]) if plain.get("routes") else []
    if paths and not any(p["has_detail"] for p in paths):
        raise ValueError("EVPN reply without routeDetail on every path (not the detail reply): route-targets unreadable")
    c = classify(plan, paths)
    pb = plan["pod_b"]
    rows.append(row("T2 pod A leaf receives EVPN routes", c["received"] > 0, f"{c['received']} received paths"))
    leak = [p for p in paths if plan["rid_pod"].get(p["rd_ip"]) == pb and p["type"] == "mac-ip"
            and not set(p["rts"]) & set(plan["stretched_rts"])]
    rows.append(row(f"T2 no {pb} type-2 route without a stretched-VLAN RT (pod boundary)", bool(paths) and not leak,
                    f"{len(leak)} leaked" + (f", first {leak[0]['key']}" if leak else "")
                    + f"; stretched RTs {plan['stretched_rts'] or 'none'}"))
    t5 = [p for p in paths if plan["rid_pod"].get(p["rd_ip"]) == pb and p["type"] == "ip-prefix"
          and set(p["rts"]) & set(plan["vrf_rts"])]
    rows.append(row(f"T2 {pb} type-5 routes of VRF {plan['vrf']} received", bool(t5), f"{len(t5)} paths, VRF RTs {plan['vrf_rts']}"))
    s = summary_counts(plain.get("summary") or {})
    rows.append(row("T2 plain: received / importable / not importable", None,
                    f"{c['received']} / {c['importable']} / {c['not_importable']}; by origin {c['by']}; "
                    f"per peer received/accepted {[(ip, v['prefixReceived'], v['prefixAccepted']) for ip, v in sorted(s.items())]}"))
    rtc = ph.get("rtc") or {}
    if rtc.get("error"):
        rows.append(row("T2 route-target constraint", None, f"not applied: {rtc['error'][:200]}"))
    elif rtc.get("routes"):
        c2 = classify(plan, evpn_paths(rtc["routes"]))
        rows.append(row("T2 rt-membership: received / importable / not importable", None,
                        f"{c2['received']} / {c2['importable']} / {c2['not_importable']} (plain {c['received']} / "
                        f"{c['importable']} / {c['not_importable']}); expectation: not importable falls to 0"))
    else:
        rows.append(row("T2 route-target constraint", None, "not run"))
    return rows


def t3_rows(plan: dict, ph: dict) -> list:
    v, added, hb = plan["vrf"], plan["host_b"]["added"], plan["host_b"]["ip"]
    rows = []
    cb, ca = host_routes(ph["control_before"], v), host_routes(ph["control_after"], v)
    want = {f"{ip}/32" for ip in added}
    # no added host proves nothing: both control rows FAIL rather than pass on an empty set
    pre = ph.get("pre_clean")
    rows.append(row(f"T3 {plan['leaf_b']}: ARP of the added addresses cleared before (no state from an earlier run)",
                    bool(want) and pre is not None and not pre.get("left_on_control"),
                    f"left on the control leaf {pre.get('left_on_control')}" if pre else "pre-clean not run"))
    rows.append(row(f"T3 control {plan['control_leaf']}: added host /32s absent before", bool(want) and not (want & set(cb)),
                    f"{sorted(want & set(cb))}" if want else "no added host in the plan"))
    rows.append(row(f"T3 control {plan['control_leaf']}: added host /32s learned over EVPN after",
                    bool(want) and all(str(ca.get(p, "")).lower() in BGP_ROUTE_TYPES for p in want),
                    f"{len(want & set(ca))}/{len(want)} present, types {sorted({str(ca.get(p)) for p in want})}"))
    ab, aa = host_routes(ph["leaf_a_before"], v), host_routes(ph["leaf_a_after"], v)
    rows.append(row(f"T3 {plan['leaf_a']}: VRF {v} /32 set unchanged after adding {len(added)} hosts in {plan['pod_b']} "
                    "(pod boundary: expect no change)", bool(want) and set(ab) == set(aa),
                    f"before {len(ab)}, after {len(aa)}, new {sorted(set(aa) - set(ab))[:5]}, gone {sorted(set(ab) - set(aa))[:5]}"))
    bad = sorted((want | {f"{hb}/32"}) & set(aa))
    rows.append(row(f"T3 {plan['leaf_a']}: no {plan['pod_b']} host /32 (added hosts, host B)", bool(want) and not bad,
                    f"present {bad}"))
    return rows


def verdict(rows_by_test: dict[str, list]) -> tuple[list[str], bool]:
    lines, ok_all = [], bool(rows_by_test)
    for t, rows in rows_by_test.items():
        lines += [f"SUMMARY: {r} {n}: {d}" for n, r, d in rows]
        ok = any(r == "PASS" for _, r, _ in rows) and not any(r == "FAIL" for _, r, _ in rows)
        lines.append(f"RESULT {t}: {'PASS' if ok else 'FAIL'}")
        ok_all &= ok
    return lines + [f"RESULT: {'PASS' if ok_all else 'FAIL'}"], ok_all


def judge(out: Path) -> tuple[list[str], bool]:
    plan = json.loads((out / "plan.json").read_text())
    ph = json.loads((out / "phases.json").read_text())
    res = {}
    for t, fn in (("T1", t1_rows), ("T2", t2_rows), ("T3", t3_rows)):
        p = ph.get(t)
        if p is None:
            continue
        if p.get("error"):
            res[t] = [row(f"{t} run completed", False, p["error"][:300])]
            continue
        try:
            if t == "T1":
                pcaps = {k: (out / v).read_bytes() for k, v in (p.get("pcaps") or {}).items() if (out / v).exists()}
                res[t] = fn(plan, p, pcaps)
            else:
                res[t] = fn(plan, p)
        except (KeyError, ValueError, TypeError) as e:
            res[t] = [row(f"{t} evidence readable", False, f"{type(e).__name__}: {e}"[:300])]
    return verdict(res)


# ---------------------------------------------------------------- live run

class Docker:
    """docker exec with recorded calls (out/raw/docker.jsonl)."""

    def __init__(self, prefix: str, log: Path):
        self.prefix, self.log = prefix, log

    def argv(self, node: str, cmd: list[str]) -> list[str]:
        return ["docker", "exec", self.prefix + node, *cmd]

    def sh(self, node: str, script: str, timeout: int = 120, check: bool = True) -> str:
        t0 = time.monotonic()
        p = subprocess.run(self.argv(node, ["sh", "-c", script]), capture_output=True, text=True, timeout=timeout)
        self.log.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log, "a") as f:
            f.write(json.dumps({"node": node, "sh": script, "rc": p.returncode, "s": round(time.monotonic() - t0, 2),
                                "stdout": p.stdout[-2000:], "stderr": p.stderr[-1000:]}) + "\n")
        if check and p.returncode != 0:
            raise RuntimeError(f"{node}: '{script}' rc {p.returncode}: {p.stderr.strip()[:200]}")
        return p.stdout


def lab_flags(dk: Docker, plan: dict, lab: dict) -> dict:
    """Known lab pitfalls, behind lab flags: cEOS kernel INPUT DROP (set ACCEPT) and Docker kernel default routes on the
    mgmt device (EOS kernel routes, preference 40, beat BGP: delete). Before and after are recorded per device."""
    fl, rec = lab["lab_flags"], {}
    dev = lab["mgmt_kernel_dev"]
    for d in plan["ceos"]:
        r = {}
        if fl.get("ceos_input_accept"):
            r["input_before"] = dk.sh(d, "iptables -S INPUT | head -1; ip6tables -S INPUT | head -1", check=False).strip()
            dk.sh(d, "iptables -P INPUT ACCEPT && ip6tables -P INPUT ACCEPT")
        if fl.get("ceos_delete_docker_default"):
            gone = []
            for fam in ("-4", "-6"):
                for ln in dk.sh(d, f"ip {fam} route show default", check=False).splitlines():
                    if re.search(rf"\bdev {re.escape(dev)}\b", ln):
                        dk.sh(d, f"ip {fam} route del {ln.strip()}")
                        gone.append(f"{fam} {ln.strip()}")
            r["deleted_defaults"] = gone
        rec[d] = r
    return rec


def wait_evpn_ready(t, node: str, peers: list[str], lab: dict, now=time.monotonic, sleep=time.sleep) -> dict:
    """Poll 'show bgp evpn summary': eAPI 1000 ('BGP inactive' right after config) means not ready yet; then wait until
    every rendered overlay peer is Established."""
    from lab.eos_transport import CommandError
    t0, rec = now(), {"ok": False, "ready_s": None, "established_s": None, "inactive_replies": 0, "detail": ""}
    deadline = t0 + lab["bgp_ready_timeout_s"]
    while True:
        try:
            s = t.run(node, ["show bgp evpn summary"])[0]
            if rec["ready_s"] is None:
                rec["ready_s"] = round(now() - t0, 1)
                deadline = now() + lab["established_timeout_s"]
            st = {ip: v["peerState"] for ip, v in summary_counts(s).items() if ip in peers}
            if peers and all(st.get(ip) == "Established" for ip in peers):
                rec.update(ok=True, established_s=round(now() - t0, 1), detail="all overlay peers Established")
                return rec
            rec["detail"] = f"not Established: {sorted(ip for ip in peers if st.get(ip) != 'Established')}"
        except CommandError as e:
            if e.code != 1000:
                raise
            rec["inactive_replies"] += 1
            rec["detail"] = f"BGP inactive: {e}"
        if now() > deadline:
            return rec
        sleep(lab["poll_s"])


def host_setup(dk: Docker, h: dict, peer_subnet: str, lab: dict) -> None:
    for c in lab.get("host_prep") or []:
        dk.sh(h["name"], c, timeout=300)
    i, dev = h["iface"], h["dev"]
    lines = []
    if h["lacp"]:
        b = h["bond"]
        # idempotent: re-running the setup must not flap the bond member (seen in the lab: every FAIL row's setup set eth1 down
        # and re-enslaved it, so LACP renegotiated and the ES re-elected while the loss meter started; 30 and 4 pings
        # lost at the start = "baseline not clean"). Enslave only when the interface is not already in the bond.
        lines += [f"{{ ip link show {b} >/dev/null 2>&1 || ip link add {b} type bond mode 802.3ad; }}",
                  f"{{ [ \"$(cat /sys/class/net/{i}/master/uevent 2>/dev/null | grep -c INTERFACE={b})\" = 1 ] || "
                  f"{{ ip link set {i} down && ip link set {i} master {b}; }}; }}", f"ip link set {b} up"]
        parent = b
    else:
        parent = i
    lines += [f"ip link set {i} up", f"{{ ip link show {dev} >/dev/null 2>&1 || ip link add link {parent} name {dev} type vlan id {h['vlan']}; }}",
              f"ip link set {dev} up", f"ip addr replace {h['ip']}/{h['prefixlen']} dev {dev}",
              f"ip route replace {peer_subnet} via {h['gw']} dev {dev}"]
    dk.sh(h["name"], " && ".join(lines))


def capture(dk: Docker, node: str, iface: str, flt: str, tag: str, lab: dict) -> tuple[subprocess.Popen, str]:
    f = f"/tmp/fullab-{tag}.pcap"
    cmd = (f"rm -f {f}; timeout {lab['capture_s']} tcpdump -i {iface} -nn -U -s {lab['capture_snaplen']} "
           f"-c {lab['capture_packets']} -w {f} {flt}; true")
    return subprocess.Popen(dk.argv(node, ["sh", "-c", cmd]), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True), f


def fetch(dk: Docker, node: str, path: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(base64.b64decode(dk.sh(node, f"base64 {path}")))


def warm_host_b(t, dk: Docker, plan: dict, lab: dict) -> dict:
    """Host B pings its gateway once per poll until it answers AND every pod B leaf serving its subnet (host B's own leaf
    excluded: it holds host B as ARP) has host B's /32 in the VRF, learned over EVPN (type-2 MAC-IP). One ping before
    the wait is not enough: in one lab run it ran while host B's LACP bundle was still coming up (Port-Channel1
    joined 02:16:32, pings 02:16:29.7-32.8), was lost, host B stayed silent and no leaf learned it."""
    b, v = plan["host_b"], plan["vrf"]
    want, end = f"{b['ip']}/32", time.monotonic() + lab["settle_s"]
    leaves = sorted(set(plan["vtep_dev"].values()) - {plan["leaf_b"], *plan.get("es_peers_b", [])})
    gw_ok = 0
    while True:
        o = dk.sh(b["name"], f"ping -c 1 -W 1 {b['gw']} >/dev/null 2>&1 && echo GW-OK; true", check=False)
        gw_ok += "GW-OK" in o
        have = {d: want in host_routes(t.run(d, [f"show ip route vrf {v}"])[0], v) for d in leaves}
        if (gw_ok and all(have.values())) or time.monotonic() > end:
            return {"host_b_route_on": sorted(d for d, ok in have.items() if ok),
                    "missing": sorted(d for d, ok in have.items() if not ok), "gateway_replies": gw_ok}
        time.sleep(lab["poll_s"])


def run_t1(t, dk: Docker, plan: dict, lab: dict, out: Path) -> dict:
    a, b = plan["host_a"], plan["host_b"]
    ph = {"pcaps": {}, "warm": warm_host_b(t, dk, plan, lab)}
    procs = [("host_a", a["name"], a["dev"], "icmp"), ("host_b", b["name"], b["dev"], "icmp")]
    procs += [(f"uplink {i}", plan["leaf_a"], eth, f"udp port {plan['udp_port']}") for i, eth in plan["uplinks"].items()]
    running = []
    for key, node, iface, flt in procs:
        tag = re.sub(r"[^A-Za-z0-9]+", "_", key)
        p, f = capture(dk, node, iface, flt, tag, lab)
        running.append((key, node, f, p, tag))
    time.sleep(lab["capture_start_s"])
    o = dk.sh(a["name"], f"ping -c {lab['ping_count']} -t {plan['ttl0']} -W 2 {b['ip']}", check=False)
    m = re.search(r"(\d+) packets transmitted, (\d+) (?:packets )?received", o)
    ph["ping"] = {"sent": int(m.group(1)), "received": int(m.group(2))} if m else {"sent": 0, "received": None, "text": o[-300:]}
    for key, node, f, p, tag in running:
        p.wait(timeout=lab["capture_s"] + 30)
        rel = f"pcap/{tag}.pcap"
        try:
            fetch(dk, node, f, out / rel)
            ph["pcaps"][key] = rel
        except RuntimeError as e:
            ph.setdefault("capture_errors", {})[key] = str(e)[:300]
    ph["host_b_mac"] = dk.sh(b["name"], f"cat /sys/class/net/{b['dev']}/address").strip()
    ph["show_version"] = {d: t.run(d, ["show version"])[0] for d in sorted({plan["leaf_a"], *plan["vtep_dev"].values()})}
    t5 = t.run(plan["leaf_a"], [f"show bgp evpn route-type ip-prefix {b['subnet']} vni {plan['l3vni']}"])[0]
    ph["type5"] = t5
    ph["type5_paths"] = evpn_paths(t5)
    return ph


EVPN_ROUTES = "show bgp evpn detail"


def run_t2(t, plan: dict, lab: dict) -> dict:
    from lab.eos_transport import TransportError
    leaf = plan["leaf_a"]
    # `show bgp evpn detail`: only the detail reply carries routeDetail.extCommunities (route-targets); the plain reply on
    # cEOS 4.36.2F has none, so every path read as "no RT" (seen in the plain phase of the T2 lab test).
    ph = {"plain": {"summary": t.run(leaf, ["show bgp evpn summary"])[0], "routes": t.run(leaf, [EVPN_ROUTES])[0]}}
    devs = [leaf, *plan["spines_a"]]

    def lines(key, d):
        return [ln.format(asn=plan["asn"][d], peer_group=plan["overlay_pg"][d]) for ln in lab[key]]

    rtc: dict = {"devices": devs}
    try:
        for d in devs:
            t.run(d, ["configure", *lines("rtc_add", d), "end"])
        rtc["ready"] = {d: wait_evpn_ready(t, d, plan["overlay"].get(d) or [], lab) for d in [leaf]}
        time.sleep(lab["settle_s"])
        rtc["summary"] = t.run(leaf, ["show bgp evpn summary"])[0]
        rtc["routes"] = t.run(leaf, [EVPN_ROUTES])[0]
    except TransportError as e:
        rtc["error"] = f"{type(e).__name__}: {e}"
    finally:
        for d in devs:
            try:
                t.run(d, ["configure", *lines("rtc_remove", d), "end"])
            except TransportError as e:
                rtc.setdefault("remove_errors", {})[d] = str(e)[:200]
        rtc["ready_after_remove"] = wait_evpn_ready(t, leaf, plan["overlay"][leaf], lab)
    ph["rtc"] = rtc
    return ph


ARP_CLEAR = "clear arp vrf {vrf} {ip}"   # EOS exec command (no config change); syntax per EOS guide, unverified live


def clear_added_arp(t, plan: dict, lab: dict) -> dict:
    """Remove the ARP entries of the T3 added addresses on host B's leaf and wait until the control leaf has none of
    their /32s. Why: host B's leaf keeps ARP for removed addresses for the EOS default aging (4 h; seen in the lab: 10.64.168.12-14
    age 2:11 on DC1-POD02-L1, MAC 'not learned'); whenever host B's MAC is learned again (the T1 warm-up pings) the leaf
    re-advertises their type-2 MAC-IP routes, so a re-run finds them on the control leaf before it adds them."""
    v, b, ctl = plan["vrf"], plan["host_b"], plan["control_leaf"]
    want = {f"{ip}/32" for ip in b["added"]}
    for ip in b["added"]:
        t.run(plan["leaf_b"], [ARP_CLEAR.format(vrf=v, ip=ip)], fmt="text")
    end = time.monotonic() + lab["settle_s"]
    while True:
        left = sorted(want & set(host_routes(t.run(ctl, [f"show ip route vrf {v}"])[0], v)))
        if not left or time.monotonic() > end:
            return {"cleared_on": plan["leaf_b"], "left_on_control": left}
        time.sleep(lab["poll_s"])


def run_t3(t, dk: Docker, plan: dict, lab: dict) -> dict:
    v, b, ctl, leaf = plan["vrf"], plan["host_b"], plan["control_leaf"], plan["leaf_a"]
    cmd = f"show ip route vrf {v}"
    pre = clear_added_arp(t, plan, lab)
    ph = {"pre_clean": pre, "leaf_a_before": t.run(leaf, [cmd])[0], "control_before": t.run(ctl, [cmd])[0], "added": b["added"]}
    for ip in b["added"]:
        dk.sh(b["name"], f"ip addr replace {ip}/{b['prefixlen']} dev {b['dev']} && ping -c 2 -W 1 -I {ip} {b['gw']} >/dev/null; true")
    want = {f"{ip}/32" for ip in b["added"]}
    end = time.monotonic() + lab["settle_s"]
    while True:
        ph["control_after"] = t.run(ctl, [cmd])[0]
        if want <= set(host_routes(ph["control_after"], v)) or time.monotonic() > end:
            break
        time.sleep(lab["poll_s"])
    time.sleep(lab["hold_s"])
    ph["leaf_a_after"] = t.run(leaf, [cmd])[0]
    for ip in b["added"]:
        dk.sh(b["name"], f"ip addr del {ip}/{b['prefixlen']} dev {b['dev']}", check=False)
    ph["post_clean"] = clear_added_arp(t, plan, lab)   # leave no ARP / type-2 for the next run
    return ph


def run(out: Path, lab: dict, only: list[str], insecure: bool, timeout: float, transport: str = "docker") -> int:
    from lab.eos_transport import TransportError, lab_transport
    plan = json.loads((out / "plan.json").read_text())
    t = lab_transport(transport, plan["targets"], plan["container_prefix"], timeout, out / "raw", insecure)
    dk = Docker(plan["container_prefix"], out / "raw" / "docker.jsonl")
    ph: dict = {"time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        ph["lab_flags"] = lab_flags(dk, plan, lab)
        ph["ready"] = {d: wait_evpn_ready(t, d, plan["overlay"][d], lab)
                       for d in (plan["leaf_a"], plan["leaf_b"], plan["control_leaf"])}
        for d, r in ph["ready"].items():
            print(f"SUMMARY: {d} EVPN ready after {r['ready_s']} s ({r['inactive_replies']} inactive replies), "
                  f"peers Established after {r['established_s']} s")
        host_setup(dk, plan["host_a"], plan["host_b"]["subnet"], lab)
        host_setup(dk, plan["host_b"], plan["host_a"]["subnet"], lab)
    except (TransportError, RuntimeError, subprocess.SubprocessError) as e:
        ph["prep_error"] = f"{type(e).__name__}: {e}"[:400]
    not_ready = [d for d, r in (ph.get("ready") or {}).items() if not r["ok"]]
    for name, fn in (("T1", lambda: run_t1(t, dk, plan, lab, out)), ("T2", lambda: run_t2(t, plan, lab)),
                     ("T3", lambda: run_t3(t, dk, plan, lab))):
        if name not in only:
            continue
        if ph.get("prep_error") or not_ready:
            ph[name] = {"error": ph.get("prep_error") or f"EVPN not ready on {not_ready}"}
            continue
        try:
            ph[name] = fn()
        except (TransportError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
            ph[name] = {"error": f"{type(e).__name__}: {e}"[:400]}
    (out / "phases.json").write_text(json.dumps(ph, indent=1))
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
    ap.add_argument("--vrf")
    ap.add_argument("--pods", nargs=2, metavar=("POD_A", "POD_B"))
    ap.add_argument("--only", default="T1,T2,T3")
    ap.add_argument("--insecure", action="store_true")
    ap.add_argument("--transport", choices=["docker", "eapi"], default="docker", help="docker exec Cli (default: eAPI on Management1 never answered on cEOS) or eAPI")
    ap.add_argument("--timeout", type=float, default=60)
    a = ap.parse_args(argv)
    lab = load_lab(a.lab)
    if a.action == "plan":
        if not (a.configs_dir and a.topology):
            ap.error("plan needs --configs-dir and --topology")
        try:
            plan = build_plan(load_configs(a.configs_dir), json.loads(a.topology.read_text()), lab, a.vrf,
                              tuple(a.pods) if a.pods else None)
        except (ValueError, KeyError) as e:
            print(f"ERROR {type(e).__name__}: {e}", file=sys.stderr)
            return 2
        a.out.mkdir(parents=True, exist_ok=True)
        (a.out / "plan.json").write_text(json.dumps(plan, indent=1))
        print(f"SUMMARY: plan {plan['pod_a']} {plan['host_a']['name']}@{plan['leaf_a']} -> {plan['pod_b']} "
              f"{plan['host_b']['name']}@{plan['leaf_b']}, VRF {plan['vrf']} L3 VNI {plan['l3vni']}, "
              f"control {plan['control_leaf']}, uplinks {plan['uplinks']}")
        return 0
    if a.action == "run":
        only = [x for x in a.only.split(",") if x]
        if set(only) - set(TESTS):
            ap.error(f"--only takes {TESTS}")
        return run(a.out, lab, only, a.insecure, a.timeout, a.transport)
    lines, ok = judge(a.out)
    print("\n".join(lines))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
