"""Logical views of the fabric (underlay, overlay, tenancy, services, management) as Graphviz DOT, plus the checks that
prove each page covers the reply. Pure: no I/O; the same replies always give the same text.

The sessions drawn follow the rules the config templates apply to the same Infrahub data, so the drawing and the
rendered configs agree:
  underlay   one eBGP session per cable whose two ends both have interface role "fabric" (the templates peer on the
             interface, no address: `neighbor interface <port> ... remote-as <peer ASN>`).
  overlay    one EVPN session between the Loopback0 of the two devices of every such cable (once per device pair).
             A device with no VTEP loopback (Loopback1) carries no tenant traffic: the templates make it an EVPN
             route server that keeps the next hop. Over the "dci_circuit" links the two DCI switches peer as EVPN
             gateways (type-5 only) between their Loopback0 addresses.
  tenancy    every VTEP of a pod carries every segment of the pod plus the stretched segments that span the pod.
             L2 route target <VLAN>:<L2 VNI>, L3 route target <L3 VNI>:<L3 VNI>, anycast gateway = host
             FabricDesign.anycast_gateway_host_offset of the segment prefix.
  services   the border pod on two pages per DC: the edge (every routed cable that is not fabric: ISP, edge, border
             leaf and DCI circuits, with interface names and addresses, and the EVPN gateway to the other DC), and
             the firewalls (their cables, the VRF attachments and the L2-only VLANs with their gateways).
  management the Management1 address of every device, its subnet, the management VRF and the monitoring target
             port from FabricDesign; a device is a monitoring target when its platform is the monitoring platform.
Values are never assumed here: a value the page needs and the reply lacks is printed as "-" or refused.
"""
from __future__ import annotations

import ipaddress
import re
from collections import Counter
from dataclasses import dataclass, field

from diagrams.build import INCH_PER_CABLE, _colours, _header, dot_nodes_edges, hall_pods, q
from diagrams.model import Fabric, ModelError, _nodes, _peer, _peer_name, _val
from generators.pod_plan import POD_CLASS_BORDER, ROLE_FIREWALL, ROLE_SUPER_SPINE  # schema dropdown values

VIEWS = ("underlay", "overlay", "tenancy", "services", "management")
LOOPBACK0, VTEP_LOOPBACK = "Loopback0", "Loopback1"   # interface names the config queries select by
ROLE_FABRIC, ROLE_MGMT, ROLE_DCI_CIRCUIT = "fabric", "management", "dci_circuit"   # InterfacePhysical.role values
DESIGN_FIELDS = ("mgmt_vrf", "anycast_gateway_host_offset", "oob_gateway_host_offset", "monitoring_platform",
                 "gnmi_port", "gnmi_transport_name", "ntp_servers", "syslog_servers", "tacacs_servers",
                 "name_servers", "server_homing", "leaf_server_ports", "server_lacp_mode", "access_lacp_rate",
                 "server_port_stp_edge", "server_port_bpduguard")
_EDGE_LABEL = re.compile(r'^\s*"((?:[^"\\]|\\.)*)" -> "((?:[^"\\]|\\.)*)" \[(.*)\];$')


@dataclass(frozen=True)
class Vrf:
    name: str
    l3_vni: int | None
    role: str | None
    description: str | None
    sites: tuple[str, ...]


@dataclass(frozen=True)
class Segment:
    name: str
    vlan: int | None
    l2_vni: int | None
    vrf: str
    pod: str | None
    site: str | None
    prefix: str | None
    stretched: bool
    pods: tuple[str, ...]


@dataclass(frozen=True)
class Attachment:
    name: str
    vlan: int | None
    pair: str
    vrf: str
    prefixes: tuple[str, ...]
    peers: tuple[str, ...]
    peer_addresses: tuple[str, ...]
    peer_asn: int | None
    pod: str | None


@dataclass(frozen=True)
class L2Vlan:
    name: str
    vlan: int | None
    pair: str
    prefixes: tuple[str, ...]
    gateways: tuple[str, ...]
    gateway_addresses: tuple[str, ...]
    pod: str | None


@dataclass
class Views:
    asn: dict[str, int] = field(default_factory=dict)
    platform: dict[str, str | None] = field(default_factory=dict)
    addresses: dict[tuple[str, str], list[str]] = field(default_factory=dict)   # (device, interface) -> addresses
    intf_role: dict[tuple[str, str], str | None] = field(default_factory=dict)
    vrfs: dict[str, Vrf] = field(default_factory=dict)
    segments: list[Segment] = field(default_factory=list)
    pairs: dict[str, tuple[str, ...]] = field(default_factory=dict)
    attachments: list[Attachment] = field(default_factory=list)
    l2vlans: list[L2Vlan] = field(default_factory=list)
    design: dict = field(default_factory=dict)
    speed: dict[tuple[str, str], int] = field(default_factory=dict)   # (device, interface) -> Gb/s from the port map
    port_map_verified: dict[str, bool] = field(default_factory=dict)  # device -> its model's port map is verified
    model: dict[str, str] = field(default_factory=dict)               # device -> device type name
    access: dict[str, list[tuple[str, str, int | None]]] = field(default_factory=dict)   # leaf -> (port, description, mcast pps)

    def addr(self, device: str, intf: str) -> list[str]:
        return self.addresses.get((device, intf), [])


# ---------------------------------------------------------------- reply parsing

def _many(node: dict, rel: str, attr: str, what: str) -> tuple:
    return tuple(sorted(_val(x, attr) for x in _nodes(((node or {}).get(rel) or {}).get("edges") or [], what)))


def _addr_key(a: str):
    return ipaddress.ip_interface(a).version, ipaddress.ip_interface(a)


def _opt(*values) -> tuple:
    return tuple(v for v in values if v)


def parse_views(device_edges, extra: dict, design: dict | None) -> Views:
    """Views from the device reply (ASN, platform), the extra replies of queries/diagrams_*.gql and the design node."""
    v = Views(design={k: ((design or {}).get(k) or {}).get("value") for k in DESIGN_FIELDS})
    for n in _nodes(device_edges, "DcimDevice"):
        name = _val(n, "name")
        v.asn[name] = _val(_peer(n, "asn"), "asn")
        v.platform[name] = _peer_name(n, "platform")
        dt = _peer(n, "device_type")
        if dt:
            for g in _val(dt, "port_groups") or []:
                for i in g["interfaces"]:
                    v.speed[(name, i)] = int(g["speed_gbps"])
            v.port_map_verified[name] = bool(_val(dt, "port_map_verified"))
            v.model[name] = _val(dt, "name")
    for n in _nodes(extra.get("IpamIPAddress"), "IpamIPAddress"):
        address, intf = _val(n, "address"), _peer(n, "interface")
        if not address:
            raise ModelError(f"IP address {n.get('id')} without a value")
        if not intf:       # an attachment or gateway address: drawn through its attachment or VLAN
            continue
        dev, name = _peer_name(intf, "device"), _val(intf, "name")
        if not dev or not name:
            raise ModelError(f"address {address}: interface without device or name")
        v.addresses.setdefault((dev, name), []).append(address)
        v.intf_role[(dev, name)] = _val(intf, "role")
    for lst in v.addresses.values():
        lst.sort(key=_addr_key)
    for n in _nodes(extra.get("FabricVRF"), "FabricVRF"):
        name = _val(n, "name")
        if not name or name in v.vrfs:
            raise ModelError(f"VRF name {name!r} missing or twice in the reply")
        v.vrfs[name] = Vrf(name, _val(n, "l3_vni"), _val(n, "vrf_role"), _val(n, "description"),
                           _many(n, "sites", "name", f"VRF {name} sites"))
    seen: set = set()
    for n in _nodes(extra.get("FabricSegment"), "FabricSegment"):
        name, vrf = _val(n, "name"), _peer_name(n, "vrf")
        if not name or name in seen:
            raise ModelError(f"segment name {name!r} missing or twice in the reply")
        seen.add(name)
        if vrf not in v.vrfs:
            raise ModelError(f"segment {name}: VRF {vrf!r} not in the VRF reply")
        v.segments.append(Segment(name, _val(n, "vlan_id"), _val(n, "l2_vni"), vrf, _peer_name(n, "pod"),
                                  _peer_name(n, "site"), _val(_peer(n, "prefix"), "prefix"), bool(_val(n, "stretched")),
                                  _many(n, "stretched_pods", "name", f"segment {name} pods")))
    v.segments.sort(key=lambda s: (s.vrf, s.vlan or 0, s.name))
    for n in _nodes(extra.get("FabricEsiPair"), "FabricEsiPair"):
        name = _val(n, "name")
        if not name or name in v.pairs:
            raise ModelError(f"switch pair name {name!r} missing or twice in the reply")
        v.pairs[name] = _many(n, "members", "name", f"pair {name} members")
    for n in _nodes(extra.get("FabricAttachment"), "FabricAttachment"):
        name, pair, vrf = _val(n, "name"), _peer_name(n, "switch_pair"), _peer_name(n, "vrf")
        if pair not in v.pairs or vrf not in v.vrfs:
            raise ModelError(f"attachment {name}: pair {pair!r} or VRF {vrf!r} not in the reply")
        v.attachments.append(Attachment(
            name, _val(n, "vlan_id"), pair, vrf, _opt(_val(_peer(n, "prefix"), "prefix"),
                                                      _val(_peer(n, "prefix_v6"), "prefix")),
            _many(n, "peer_devices", "name", f"attachment {name} peers"),
            _opt(_val(_peer(n, "peer_address"), "address"), _val(_peer(n, "peer_address_v6"), "address")),
            _val(_peer(n, "peer_asn"), "asn"), _peer_name(n, "pod")))
    for n in _nodes(extra.get("FabricL2Vlan"), "FabricL2Vlan"):
        name, pair = _val(n, "name"), _peer_name(n, "switch_pair")
        if pair not in v.pairs:
            raise ModelError(f"L2 VLAN {name}: pair {pair!r} not in the reply")
        v.l2vlans.append(L2Vlan(
            name, _val(n, "vlan_id"), pair, _opt(_val(_peer(n, "prefix"), "prefix"),
                                                 _val(_peer(n, "prefix_v6"), "prefix")),
            _many(n, "gateway_devices", "name", f"L2 VLAN {name} gateways"),
            _opt(_val(_peer(n, "gateway_address"), "address"), _val(_peer(n, "gateway_address_v6"), "address")),
            _peer_name(n, "pod")))
    for n in _nodes(extra.get("InterfacePhysical", []), "InterfacePhysical"):
        dev = _peer_name(n, "device")
        v.access.setdefault(dev, []).append((_val(n, "name"), _val(n, "description"),
                                             _val(n, "storm_control_multicast_pps")))
    v.attachments.sort(key=lambda a: a.name)
    v.l2vlans.sort(key=lambda a: a.name)
    return v


# ---------------------------------------------------------------- shared drawing

class Page:
    def __init__(self, name: str, title: str, rankdir: str = "BT", ranksep: float = 0.9, edge_font: int = 7):
        self.out = _header(name, title, rankdir, ranksep, edge_font, " remincross=false;")
        self.rankdir = rankdir
        self.n = 0

    def cluster(self, label: str, lines: list[str], dashed: bool = False) -> None:
        if not lines:
            return
        self.out += [f"  subgraph cluster_{self.n} {{",
                     f"    label={q(label)}; fontsize=10; style={q('dashed' if dashed else 'solid')}; "
                     f"color=\"#999999\";", *lines, "  }"]
        self.n += 1

    def edge(self, a: str, b: str, label: str, **attrs) -> None:
        extra = "".join(f", {k}={q(x)}" for k, x in attrs.items())
        self.out.append(f"  {q(a)} -> {q(b)} [label={q(label)}{extra}];")

    def text(self) -> str:
        return "\n".join(self.out + ["}"]) + "\n"


def node(nid: str, label: str, fill: str, **attrs) -> str:
    extra = "".join(f", {k}={q(x)}" for k, x in attrs.items())
    return f"    {q(nid)} [label={q(label)}, fillcolor={q(fill)}{extra}];"


def _unescape(text: str) -> str:
    return re.sub(r"\\(.)", lambda m: "\n" if m.group(1) == "n" else m.group(1), text)


def edge_labels(dot: str) -> dict[tuple[str, str], list[str]]:
    """{(tail, head): [label text]}: the label of every edge, with its line breaks."""
    out: dict = {}
    for line in dot.splitlines():
        m = _EDGE_LABEL.match(line)
        if m:
            lab = re.search(r'(?:^|, )label="((?:[^"\\]|\\.)*)"', m.group(3))
            key = (_unescape(m.group(1)), _unescape(m.group(2)))
            out.setdefault(key, []).append(_unescape(lab.group(1)) if lab else "")
    return out


def check_page(unit: str, dot: str, nodes: set, edges: Counter, facts: dict | None = None,
               once: list[str] | None = None) -> list[str]:
    """Every wanted node once and nothing else, the wanted edges exactly, each edge label holding its facts, and
    each `once` text exactly once in the page."""
    got_nodes, got_edges = dot_nodes_edges(dot)
    count = Counter(got_nodes)
    errs = [f"{unit}: {n} is not a node" for n in sorted(nodes - set(count))]
    errs += [f"{unit}: node {n} {k} times" for n, k in sorted(count.items()) if k > 1]
    errs += [f"{unit}: node {n} is not in the reply for this page" for n in sorted(set(count) - nodes)]
    if Counter(got_edges) != edges:
        miss, extra = edges - Counter(got_edges), Counter(got_edges) - edges
        errs.append(f"{unit}: edges differ from the reply (missing {sorted(miss)[:3]}, extra {sorted(extra)[:3]})")
    labels = edge_labels(dot)
    for key, want in sorted((facts or {}).items()):
        text = "\n".join(labels.get(key, []))
        errs += [f"{unit}: edge {key[0]} - {key[1]} lacks {w!r}" for w in want if w not in text]
    errs += [f"{unit}: {t!r} {dot.count(t)} times (want 1)" for t in (once or []) if dot.count(t) != 1]
    return errs


def _first(xs) -> str:
    return ", ".join(xs) if xs else "-"


def fabric_cables(fabric: Fabric) -> list:
    return [c for c in fabric.cables if c.a.role == ROLE_FABRIC and c.b.role == ROLE_FABRIC]


def _by_pair(cables) -> dict[tuple[str, str], list]:
    out: dict = {}
    for c in cables:
        out.setdefault((c.a.device, c.b.device), []).append(c)
    return out


def site_pods(fabric: Fabric, site: str) -> list[str]:
    return [p for h in sorted({p.hall or "" for p in fabric.pods.values() if p.site == site})
            for p in hall_pods(fabric, h) if fabric.pods[p].site == site]


def sites(fabric: Fabric) -> list[str]:
    return sorted({p.site for p in fabric.pods.values() if p.site})


def _role_order(fabric: Fabric, names) -> list[tuple[str, list[str]]]:
    by: dict = {}
    for n in sorted(names):
        by.setdefault(fabric.devices[n].role or "-", []).append(n)
    return sorted(by.items())


def _clusters_by_pod(page: Page, fabric: Fabric, names: set, label_of, colour, own: str | None = None,
                     by_role: bool = True, degree: Counter | None = None) -> None:
    """One cluster per (owning pod, role); devices of another pod than `own` in dashed clusters. A node is widened by
    its link count (`degree`) so the interface labels at its edge ends do not overlap."""
    groups: dict = {}
    for n in sorted(names):
        d = fabric.devices[n]
        key = (d.pod != own if own else False, d.pod or "-", (d.role or "-") if by_role else "")
        groups.setdefault(key, []).append(n)
    for (far, pod, role), members in sorted(groups.items()):
        members.sort(key=lambda n: natural((n,)))
        page.cluster(f"{pod}" + (f" / {role}" if role else ""),
                     [node(n, label_of(n), colour[fabric.devices[n].role or ""],
                           **({"width": f"{degree[n] * INCH_PER_CABLE:.1f}"} if degree and
                              degree[n] * INCH_PER_CABLE > 1.5 else {})) for n in members]
                     + _order(members, page.rankdir),
                     dashed=far)


def _order(members: list[str], rankdir: str = "BT") -> list[str]:
    """An invisible chain that keeps a row in name order (SS1A, SS1B, SS2A ...), with remincross off in the header.
    Written inside a { rank=same; } block so the page checks, which read lines that start with a node name, skip it."""
    # left to right in a vertical layout; in a left-to-right layout the chain runs bottom up, so it is reversed to
    # read top down
    chain = " -> ".join(q(n) for n in (members[::-1] if rankdir == "LR" else members))
    return [f"    {{ rank=same; {chain} [style=invis]; }}"] if len(members) >= 2 else []


# ---------------------------------------------------------------- underlay and overlay

def _ul_label(fabric: Fabric, v: Views, n: str) -> str:
    d = fabric.devices[n]
    return "\n".join([n, d.role or "-", f"AS {v.asn.get(n) or '-'}", f"Lo0 {_first(v.addr(n, LOOPBACK0))}"])


def _ov_label(fabric: Fabric, v: Views, n: str) -> str:
    d = fabric.devices[n]
    vtep = v.addr(n, VTEP_LOOPBACK)
    return "\n".join([n, d.role or "-", f"AS {v.asn.get(n) or '-'}", f"Lo0 {_first(v.addr(n, LOOPBACK0))}",
                      f"VTEP Lo1 {_first(vtep)}" if vtep else "no VTEP: route server (template rule)"])


def _end_text(v: Views, dev: str, intf: str) -> str:
    return " ".join([intf] + v.addr(dev, intf))


def port_pair(v: Views, c) -> str:
    """One session as "<A port> - <B port>", with the addresses when the link is numbered."""
    return f"{_end_text(v, c.a.device, c.a.interface)} - {_end_text(v, c.b.device, c.b.interface)}"


def _ul_edges(v: Views, cables) -> tuple[dict, dict]:
    """{pair: label} and {pair: facts}: one line per session, the A end (tail) port first."""
    labels, facts = {}, {}
    for (a, b), cs in sorted(_by_pair(cables).items()):
        lines = [port_pair(v, c) for c in cs]
        labels[(a, b)] = "\n".join([f"{a} - {b}"] + lines)     # names first: each label reads on its own
        facts[(a, b)] = lines
    return labels, facts


def _hall_of(fabric: Fabric, pod: str | None) -> str | None:
    return fabric.pods[pod].hall if pod in fabric.pods else None


def hall_fabric_cables(fabric: Fabric, hall: str) -> list:
    """Fabric cables that end on a super-spine, owned by a pod of the hall: the pod-to-super-spine tier of the hall's
    pods (and the border pod's own links in its hall). A DC page split by hall keeps each page readable."""
    return [c for c in fabric_cables(fabric) if _hall_of(fabric, c.pod) == hall
            and ROLE_SUPER_SPINE in (fabric.devices[c.a.device].role, fabric.devices[c.b.device].role)]


def gateway_cables(fabric: Fabric, hall: str | None = None, site: str | None = None) -> list:
    """DCI circuits owned by a pod of the hall, or with an end in the site."""
    return [c for c in fabric.cables if c.a.role == ROLE_DCI_CIRCUIT and c.b.role == ROLE_DCI_CIRCUIT
            and (hall is None or _hall_of(fabric, c.pod) == hall)
            and (site is None or site in (fabric.devices[c.a.device].site, fabric.devices[c.b.device].site))]


def underlay_dot(fabric: Fabric, v: Views, unit: str, cables, colour, own: str | None) -> str:
    labels, _f = _ul_edges(v, cables)
    names = {e.device for c in cables for e in (c.a, c.b)}
    page = Page(unit, f"{unit}: eBGP underlay\n{len(names)} devices, {len(cables)} eBGP sessions on "
                      f"{len(labels)} device pairs (one session per fabric cable, peering on the interface); "
                      "each line: "
                      "lower-tier port - upper-tier port, under the device pair",
                rankdir="LR", ranksep=4)
    _clusters_by_pod(page, fabric, names, lambda n: _ul_label(fabric, v, n), colour, own,
                     degree=Counter(e.device for c in cables for e in (c.a, c.b)))
    for (a, b), text in sorted(labels.items()):
        page.edge(a, b, text, fontcolor="#333333")
    return page.text()


def check_underlay(fabric: Fabric, v: Views, unit: str, cables, dot: str) -> list[str]:
    _l, facts = _ul_edges(v, cables)
    names = {e.device for c in cables for e in (c.a, c.b)}
    errs = check_page(unit, dot, names, Counter(_by_pair(cables).keys()), facts)
    want = [q(_ul_label(fabric, v, n))[1:-1] for n in sorted(names)]
    return errs + [f"{unit}: label of {n} not drawn" for n, t in zip(sorted(names), want, strict=True) if t not in dot]


def _ov_sessions(fabric: Fabric, cables, gateways) -> dict[tuple[str, str], str]:
    out = {}
    for c in cables:
        out.setdefault((c.a.device, c.b.device), "EVPN")
    for c in gateways:
        out[(c.a.device, c.b.device)] = "EVPN gateway (type-5)"
    return out


def overlay_dot(fabric: Fabric, v: Views, unit: str, cables, gateways, colour, own: str | None) -> str:
    sessions = _ov_sessions(fabric, cables, gateways)
    names = {n for k in sessions for n in k}
    vteps = sum(1 for n in names if v.addr(n, VTEP_LOOPBACK))
    page = Page(unit, f"{unit}: EVPN overlay\n{len(names)} devices ({vteps} VTEPs), {len(sessions)} EVPN sessions "
                      "between Loopback0 addresses\nsessions, multihop and route servers follow the template rules "
                      "on this "
                      "cabling; "
                      "blue line: EVPN session; dashed orange: EVPN gateway "
                      "to the other DC", ranksep=2.0)
    _clusters_by_pod(page, fabric, names, lambda n: _ov_label(fabric, v, n), colour, own)
    for (a, b), kind in sorted(sessions.items()):
        lo = f"{_first(v.addr(a, LOOPBACK0))} - {_first(v.addr(b, LOOPBACK0))}"
        style = {"style": "dashed", "color": "#b45f06", "penwidth": "2"} if kind != "EVPN" else {"color": "#3d85c6"}
        page.edge(a, b, f"{kind}\n{lo}" if kind != "EVPN" else "", **style)
    return page.text()


def check_overlay(fabric: Fabric, v: Views, unit: str, cables, gateways, dot: str) -> list[str]:
    sessions = _ov_sessions(fabric, cables, gateways)
    names = {n for k in sessions for n in k}
    facts = {k: [kind] for k, kind in sessions.items() if kind != "EVPN"}
    want_text = [f"VTEP Lo1 {_first(v.addr(n, VTEP_LOOPBACK))}" for n in sorted(names) if v.addr(n, VTEP_LOOPBACK)]
    errs = check_page(unit, dot, names, Counter(sessions.keys()), facts)
    errs += [f"{unit}: {t!r} not drawn" for t in want_text if t not in dot]
    return errs


# ---------------------------------------------------------------- tenancy

def _host(prefix: str | None, offset) -> str:
    if not prefix or not isinstance(offset, int):
        return "-"
    net = ipaddress.ip_network(prefix, strict=False)
    return f"{net.network_address + offset}/{net.prefixlen}"


def pod_segments(v: Views, pod: str) -> list[Segment]:
    return [s for s in v.segments if (s.pod == pod and not s.stretched) or (s.stretched and pod in s.pods)]


def l2_rt(s: Segment) -> str:
    return f"RT {s.vlan}:{s.l2_vni}"


def l3_rt(vrf: Vrf) -> str:
    return f"RT {vrf.l3_vni}:{vrf.l3_vni}"


def _carriers(fabric: Fabric, v: Views, pod: str) -> dict[str, tuple[str, ...]]:
    """VTEPs of the pod, grouped by switch pair; a VTEP in no pair stands alone."""
    vteps = {d.name for d in fabric.pod_devices(pod) if v.addr(d.name, VTEP_LOOPBACK)}
    out = {f"pair:{p}": m for p, m in v.pairs.items() if m and set(m) <= vteps}
    alone = vteps - {n for m in out.values() for n in m}
    out.update({f"vtep:{n}": (n,) for n in alone})
    return dict(sorted(out.items(), key=lambda kv: natural((kv[0],))))


def tenancy_dot(fabric: Fabric, v: Views, pod: str) -> str:
    segs, carriers = pod_segments(v, pod), _carriers(fabric, v, pod)
    vrfs = sorted({s.vrf for s in segs})
    p = fabric.pods[pod]
    page = Page(pod, f"{pod}: tenancy ({p.site} / {p.hall})\n{len(vrfs)} VRFs, {len(segs)} segments "
                     f"({sum(s.stretched for s in segs)} stretched), on {len(carriers)} leaf pairs: every VTEP of "
                     "the pod carries every segment shown\nroute targets and gateway by the leaf template rule: L2 RT "
                     "<VLAN>:<L2 VNI>, L3 RT <L3 VNI>:<L3 VNI>, gateway = segment prefix host "
                     f"{v.design.get('anycast_gateway_host_offset')}", rankdir="LR")
    gw = v.design.get("anycast_gateway_host_offset")
    page.cluster("leaf pairs (VTEPs)", [node(k, "\n".join(
        [k.split(":", 1)[1]] + [f"{m}  VTEP {_first(v.addr(m, VTEP_LOOPBACK))}" for m in members]), "#d9ead3")
        for k, members in carriers.items()])
    for name in vrfs:
        vrf = v.vrfs[name]
        lines = [node(f"vrf:{name}", "\n".join([f"VRF {name}", vrf.role or "-", f"L3 VNI {vrf.l3_vni}", l3_rt(vrf)]),
                      "#cfe2f3", shape="box3d")]
        for s in (s for s in segs if s.vrf == name):
            label = [s.name, f"VLAN {s.vlan}  L2 VNI {s.l2_vni}", f"{s.prefix or '-'}",
                     f"gateway {_host(s.prefix, gw)}", l2_rt(s)]
            if s.stretched:
                label.append("stretched: " + ", ".join(s.pods))
            lines.append(node(f"seg:{s.name}", "\n".join(label), "#fce5cd" if s.stretched else "#fff2cc",
                              **({"style": "rounded,filled,dashed", "penwidth": "2"} if s.stretched else {})))
        page.cluster(f"VRF {name}", lines)
    for k in carriers:
        for name in vrfs:
            page.edge(k, f"vrf:{name}", f"L3 VNI {v.vrfs[name].l3_vni}")
    for s in segs:
        page.edge(f"vrf:{s.vrf}", f"seg:{s.name}", f"VNI {s.l2_vni}")
    return page.text()


def check_tenancy(fabric: Fabric, v: Views, pod: str, dot: str) -> list[str]:
    segs, carriers = pod_segments(v, pod), _carriers(fabric, v, pod)
    vrfs = {s.vrf for s in segs}
    nodes = {f"vrf:{n}" for n in vrfs} | {f"seg:{s.name}" for s in segs} | set(carriers)
    edges = Counter([(k, f"vrf:{n}") for k in carriers for n in vrfs] +
                    [(f"vrf:{s.vrf}", f"seg:{s.name}") for s in segs])
    gw = v.design.get("anycast_gateway_host_offset")
    errs = check_page(pod, dot, nodes, edges)
    want = [l2_rt(s) for s in segs] + [f"gateway {_host(s.prefix, gw)}" for s in segs] + \
        [l3_rt(v.vrfs[n]) for n in vrfs] + [", ".join(s.pods) for s in segs if s.stretched]
    errs += [f"{pod}: {t!r} not drawn" for t in want if t not in dot]
    if segs and not carriers:
        errs.append(f"{pod}: segments but no VTEP to carry them")
    return errs


# ---------------------------------------------------------------- services

def border_pods(fabric: Fabric, site: str) -> list[str]:
    return [p for p in site_pods(fabric, site) if fabric.pods[p].pod_class == POD_CLASS_BORDER]


def service_cables(fabric: Fabric, site: str) -> list:
    """Cables with an end in the site that are neither fabric nor management, whichever pod owns them."""
    return [c for c in fabric.cables if not (c.a.role == ROLE_FABRIC and c.b.role == ROLE_FABRIC)
            and ROLE_MGMT not in (c.a.role, c.b.role)
            and site in (fabric.devices[c.a.device].site, fabric.devices[c.b.device].site)]


def bgp_speakers(fabric: Fabric, v: Views) -> set[str]:
    """Devices that peer: an end of a fabric cable, an address on a port that is not a loopback or management, or a
    firewall VRF attachment peer. An L2-only switch (the DMZ) has an ASN in Infrahub but no BGP."""
    out = {e.device for c in fabric_cables(fabric) for e in (c.a, c.b)}
    out |= {d for (d, i), _a in v.addresses.items() if v.intf_role.get((d, i)) not in (ROLE_MGMT, None)}
    return out | {p for a in v.attachments for p in a.peers}


def _pod_site(fabric: Fabric, pod: str | None) -> str | None:
    return fabric.pods[pod].site if pod in fabric.pods else None


SERVICE_PARTS = ("edge", "dci", "firewalls")   # services pages per DC: ISP edge; DCI; firewalls and DMZ


def _is_fw(fabric: Fabric, c) -> bool:
    return ROLE_FIREWALL in (fabric.devices[c.a.device].role, fabric.devices[c.b.device].role)


def _l2_groups(v: Views, l2s) -> dict[str, list[L2Vlan]]:
    """L2-only VLANs grouped by (switch pair, gateway units): one node per group, one line per VLAN."""
    out: dict = {}
    for x in l2s:
        out.setdefault(f"l2:{x.pair}:{'+'.join(x.gateways)}", []).append(x)
    return out


def _l2_line(x: L2Vlan) -> str:
    return f"VLAN {x.vlan}  {'  '.join(x.prefixes)}  gateway {_first(x.gateway_addresses)}"


def _services(fabric: Fabric, v: Views, site: str, part: str):
    fw = part == "firewalls"
    dci = part == "dci"
    cables = [c for c in service_cables(fabric, site)
              if _is_fw(fabric, c) == fw and (ROLE_DCI_CIRCUIT in (c.a.role, c.b.role)) == dci]
    gateways = gateway_cables(fabric, site=site) if dci else []
    atts = [a for a in v.attachments if _pod_site(fabric, a.pod) == site] if fw else []
    groups = _l2_groups(v, [x for x in v.l2vlans if _pod_site(fabric, x.pod) == site]) if fw else {}
    edges: Counter = Counter((c.a.device, c.b.device) for c in cables)
    gw = {(c.a.device, c.b.device) for c in gateways}
    edges.update(gw)
    for a in atts:
        edges.update([(m, f"att:{a.name}") for m in v.pairs[a.pair]] + [(f"att:{a.name}", p) for p in a.peers])
    for key, xs in groups.items():
        edges.update([(m, key) for m in v.pairs[xs[0].pair]] + [(key, g) for g in xs[0].gateways])
    devs = {n for k in edges for n in k if n in fabric.devices}
    nodes = devs | {f"att:{a.name}" for a in atts} | set(groups) | ({f"vrfs:{site}"} if fw else set())
    return cables, sorted(gw), atts, groups, devs, nodes, edges


def _vrfs_of(v: Views, site: str) -> list[Vrf]:
    return [x for x in sorted(v.vrfs.values(), key=lambda x: x.name) if not x.sites or site in x.sites]


def services_dot(fabric: Fabric, v: Views, site: str, part: str, colour) -> str:
    cables, gw, atts, groups, devs, _n, _e = _services(fabric, v, site, part)
    _e = {k: n for k, n in _e.items() if k[0] in fabric.devices or k[1] in fabric.devices}
    nl2 = sum(len(x) for x in groups.values())
    what = (f"{len(cables)} routed links (ISP, edge, border leaf)" if part == "edge" else
            f"{len(cables)} DCI circuits, {len(gw)} EVPN gateway sessions to the other DC" if part == "dci" else
            f"{len(cables)} firewall links, {len(atts)} firewall VRF attachments, {nl2} L2-only VLANs")
    page = Page(f"{site}-services-{part}", f"{site}: services, {part} (border pods "
                f"{', '.join(border_pods(fabric, site)) or '-'})\n{what}; link labels: A end then B end of the cable, "
                "port and "
                "addresses", rankdir="TB", ranksep=1.5, edge_font=8)
    if part == "firewalls":
        page.cluster("VRFs (vrf_role; no zone object in Infrahub)", [node(f"vrfs:{site}", "\n".join(
            f"VRF {x.name}: {x.role or '-'}, L3 VNI {x.l3_vni if x.l3_vni is not None else '-'}"
            for x in _vrfs_of(v, site))
            or "-", "#cfe2f3", shape="note")])

    bgp = bgp_speakers(fabric, v)

    def label(n: str) -> str:
        lo = v.addr(n, LOOPBACK0)
        return "\n".join([n, fabric.devices[n].role or "-"] + ([f"AS {v.asn.get(n) or '-'}"] if n in bgp else []) +
                         ([f"Lo0 {_first(lo)}"] if lo else []))
    local = {n for n in devs if fabric.devices[n].site == site}
    degree: Counter = Counter()
    for k, cnt in _e.items():
        degree.update({n: cnt for n in k})

    def dnode(n: str) -> str:
        w = degree[n] * INCH_PER_CABLE
        return node(n, label(n), colour[fabric.devices[n].role or ""], **({"width": f"{w:.1f}"} if w > 1.5 else {}))
    for _role, members in _role_order(fabric, local):     # one row per role, no box: rows of boxes would overlap
        members.sort(key=lambda n: natural((n,)))
        page.out += ["  { rank=same;", *(dnode(n) for n in members), "  }", *_order(members, page.rankdir)]
    page.cluster("other DC", [dnode(n) for n in sorted(devs - local)], dashed=True)
    page.cluster("firewall VRF attachments", [node(f"att:{a.name}", "\n".join(
        [a.name, f"VRF {a.vrf} ({v.vrfs[a.vrf].role or '-'})", f"VLAN {a.vlan}", *a.prefixes,
         f"firewall {_first(a.peer_addresses)}", f"firewall AS {a.peer_asn or '-'}"]), "#f4cccc") for a in atts])
    page.cluster("L2-only VLANs (gateway on the firewall)", [node(key, "\n".join(
        [f"{xs[0].pair} -> {', '.join(xs[0].gateways)}"] + [_l2_line(x) for x in xs]), "#ead1dc")
        for key, xs in groups.items()])
    for c in cables:
        roles = "/".join(sorted({r for r in (c.a.role, c.b.role) if r}))
        page.edge(c.a.device, c.b.device, f"{roles}\nA {_end_text(v, c.a.device, c.a.interface)}\n"
                  f"B {_end_text(v, c.b.device, c.b.interface)}")
    for a, b in gw:
        page.edge(a, b, f"EVPN gateway (type-5)\nLo0 {_first(v.addr(a, LOOPBACK0))} - {_first(v.addr(b, LOOPBACK0))}",
                  style="dashed", color="#b45f06", penwidth="2")
    for a in atts:
        for m in v.pairs[a.pair]:
            page.edge(m, f"att:{a.name}", f"VLAN {a.vlan}")
        for p in a.peers:
            page.edge(f"att:{a.name}", p, a.vrf)
    for key, xs in groups.items():
        for m in v.pairs[xs[0].pair]:
            page.edge(m, key, "trunk")
        for g in xs[0].gateways:
            page.edge(key, g, "gateway")
    return page.text()


def check_services(fabric: Fabric, v: Views, site: str, part: str, dot: str) -> list[str]:
    cables, _gw, atts, groups, _d, nodes, edges = _services(fabric, v, site, part)
    unit = f"{site}-services-{part}"
    errs = check_page(unit, dot, nodes, edges)
    want = [x for c in cables for e in (c.a, c.b) for x in [e.interface, *v.addr(e.device, e.interface)]]
    want += [x for a in atts for x in (*a.prefixes, *a.peer_addresses)]
    if part == "firewalls":
        want += [x.name for x in _vrfs_of(v, site)]
    errs += [f"{unit}: {t!r} not drawn" for t in want if t not in dot]
    errs += [f"{unit}: {t!r} {dot.count(t)} times (want 1)" for xs in groups.values() for t in map(_l2_line, xs)
             if dot.count(t) != 1]
    return errs


# ---------------------------------------------------------------- management

def _mgmt(fabric: Fabric, v: Views, site: str):
    """{pod: [(device, interface, address)]} for every management interface address of the site's devices."""
    rows: dict = {}
    for (dev, intf), addrs in sorted(v.addresses.items()):
        d = fabric.devices.get(dev)
        if d is None or d.site != site or v.intf_role.get((dev, intf)) != ROLE_MGMT:
            continue
        rows.setdefault(d.pod or "-", []).extend((dev, intf, a) for a in addrs)
    return rows


def _mgmt_line(v: Views, dev: str, intf: str, a: str) -> str:
    target = v.design.get("monitoring_platform")
    mon = v.platform.get(dev) == target and target is not None
    return f"{dev}  {intf}  {a}" + ("  [gNMI]" if mon else "")


def natural(row) -> list:
    """Sort key: device names with their numbers compared as numbers (L2 before L10)."""
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", " ".join(map(str, row)))]


def _subnet(a: str) -> str:
    return str(ipaddress.ip_interface(a).network)


def management_dot(fabric: Fabric, v: Views, site: str) -> str:
    rows = _mgmt(fabric, v, site)
    d = v.design
    vrf = f"vrf:{site}"
    total = sum(len(r) for r in rows.values())
    page = Page(f"{site}-management", f"{site}: management\n{total} management addresses in {len(rows)} pods, "
                f"VRF {d.get('mgmt_vrf') or '-'}; [gNMI] = monitoring target (platform "
                f"{d.get('monitoring_platform') or '-'}, port {d.get('gnmi_port') or '-'})", rankdir="LR")
    servers = [f"{k.replace('_', ' ')}: {', '.join(map(str, d.get(k) or [])) or '-'}"
               for k in ("ntp_servers", "syslog_servers", "tacacs_servers", "name_servers")]
    page.cluster("management VRF", [node(vrf, "\n".join(
        [f"VRF {d.get('mgmt_vrf') or '-'}",
         f"gNMI {d.get('gnmi_transport_name') or '-'} port {d.get('gnmi_port') or '-'}",
         *servers]), "#cfe2f3", shape="note")])
    nets = sorted({_subnet(a) for r in rows.values() for _d, _i, a in r}, key=lambda n: ipaddress.ip_network(n))
    off = d.get("oob_gateway_host_offset")
    page.cluster("management subnets", [node(f"net:{n}", f"{n}\ngateway {_host(n, off)}", "#d9d2e9") for n in nets])
    page.cluster("pods", [node(f"pod:{p}", "\n".join([p] + [_mgmt_line(v, *x) for x in sorted(r, key=natural)]) + "\n",
                               "#eeeeee").replace("\\n", "\\l")      # left-aligned lines
                          for p, r in sorted(rows.items())])
    for p, r in sorted(rows.items()):
        for n in sorted({_subnet(a) for _d, _i, a in r}):
            page.edge(f"pod:{p}", f"net:{n}", f"{sum(1 for x in r if _subnet(x[2]) == n)} addresses")
    for n in nets:
        page.edge(f"net:{n}", vrf, "")
    return page.text()


def check_management(fabric: Fabric, v: Views, site: str, dot: str) -> list[str]:
    rows = _mgmt(fabric, v, site)
    nets = {_subnet(a) for r in rows.values() for _d, _i, a in r}
    nodes = {f"vrf:{site}"} | {f"net:{n}" for n in nets} | {f"pod:{p}" for p in rows}
    edges = Counter([(f"pod:{p}", f"net:{n}") for p, r in rows.items() for n in {_subnet(x[2]) for x in r}] +
                    [(f"net:{n}", f"vrf:{site}") for n in nets])
    return check_page(f"{site}-management", dot, nodes, edges,
                      once=[q(_mgmt_line(v, *x))[1:-1] for r in rows.values() for x in r])


# ---------------------------------------------------------------- all pages

def build_views(fabric: Fabric, v: Views, views=VIEWS, pod: str | None = None) -> dict[str, str]:
    """{"<view>/<unit>.dot": text}; raises ValueError on any finding."""
    if pod is not None and pod not in fabric.pods:
        raise ValueError(f"pod {pod!r} not in the reply")
    pods = [pod] if pod else sorted(fabric.pods)
    units = sorted({fabric.pods[p].site for p in pods if fabric.pods[p].site})
    colour = _colours(d.role for d in fabric.devices.values())
    fab = fabric_cables(fabric)
    files, errs = {}, []
    if any(c.pod not in fabric.pods for c in fab):
        errs.append("fabric cable(s) without a pod in the pod list")
    if "underlay" in views or "overlay" in views:
        for p in pods:
            cs = [c for c in fab if c.pod == p]
            if not cs:
                continue
            if "underlay" in views:
                files[f"underlay/{p}.dot"] = t = underlay_dot(fabric, v, p, cs, colour, p)
                errs += check_underlay(fabric, v, p, cs, t)
            if "overlay" in views:
                files[f"overlay/{p}.dot"] = t = overlay_dot(fabric, v, p, cs, [], colour, p)
                errs += check_overlay(fabric, v, p, cs, [], t)
        for h in sorted({fabric.pods[p].hall for p in pods if fabric.pods[p].hall}):
            cs = hall_fabric_cables(fabric, h)
            if "underlay" in views and cs:
                files[f"underlay/{h}.dot"] = t = underlay_dot(fabric, v, h, cs, colour, None)
                errs += check_underlay(fabric, v, h, cs, t)
            gw = gateway_cables(fabric, hall=h)
            if "overlay" in views and (cs or gw):
                files[f"overlay/{h}.dot"] = t = overlay_dot(fabric, v, h, cs, gw, colour, None)
                errs += check_overlay(fabric, v, h, cs, gw, t)
        if "overlay" in views and not pod:
            drawn = {n for k, t in files.items() if k.startswith("overlay/") for n in dot_nodes_edges(t)[0]}
            lost = sorted(n for (n, i) in v.addresses if i == VTEP_LOOPBACK and n not in drawn)
            errs += [f"VTEP {n} on no overlay page" for n in lost[:10]]
    if "tenancy" in views:
        for s in v.segments:
            if not s.stretched and s.pod not in fabric.pods:
                errs.append(f"segment {s.name}: pod {s.pod!r} not in the pod list")
            if s.stretched and (not s.pods or set(s.pods) - set(fabric.pods)):
                errs.append(f"stretched segment {s.name}: pods {s.pods} missing or not in the pod list")
        for p in pods:
            if pod_segments(v, p):
                files[f"tenancy/{p}.dot"] = t = tenancy_dot(fabric, v, p)
                errs += check_tenancy(fabric, v, p, t)
    if "services" in views:
        for x in [*v.attachments, *v.l2vlans]:
            if x.pod not in fabric.pods:
                errs.append(f"{x.name}: pod {x.pod!r} not in the pod list")
        for s in units:
            for part in SERVICE_PARTS:
                files[f"services/{s}-{part}.dot"] = t = services_dot(fabric, v, s, part, colour)
                errs += check_services(fabric, v, s, part, t)
    if "management" in views:
        for s in units:
            files[f"management/{s}.dot"] = t = management_dot(fabric, v, s)
            errs += check_management(fabric, v, s, t)
    ends = sorted({e.device for c in fab for e in (c.a, c.b) if c.pod in pods})
    errs += [f"{n} has fabric cables but no Loopback0 or ASN in the reply" for n in ends
             if not v.addr(n, LOOPBACK0) or not v.asn.get(n)]
    if pod is None:
        errs += coverage(fabric, v, files, views)
    if errs:
        raise ValueError("; ".join(errs[:20]) + (f" (+{len(errs) - 20} more)" if len(errs) > 20 else ""))
    return files


def coverage(fabric: Fabric, v: Views, files: dict[str, str], views=VIEWS) -> list[str]:
    """Whole-reply checks on the written pages, independent of the filters that chose what each page holds: every
    device, cable, VRF, segment, attachment, VLAN and management address of the reply must be found on the page it
    belongs to, or the run fails."""
    errs: list[str] = []
    pages = {k: (dot_nodes_edges(t)[0], edge_labels(t), t) for k, t in files.items()}

    def in_view(view: str):
        return [x for k, x in pages.items() if k.startswith(view + "/")]
    if {"underlay", "overlay", "services"} <= set(views):
        placed = {n for view in ("underlay", "overlay", "services") for nodes, _l, _t in in_view(view) for n in nodes}
        errs += [f"device {n} is on no underlay, overlay or services page" for n in sorted(fabric.devices)
                 if n not in placed]
    if "underlay" in views:
        for c in fabric_cables(fabric):
            labels = pages.get(f"underlay/{c.pod}.dot", ((), {}, ""))[1]
            if port_pair(v, c) not in "\n".join(labels.get((c.a.device, c.b.device), [])).split("\n"):
                errs.append(f"fabric cable {c.name} not on the underlay page of {c.pod}")
    if "overlay" in views:
        drawn = Counter(e for _n, labels, _t in in_view("overlay") for e, ls in labels.items() for _x in ls)
        gw = {k for _n, labels, _t in in_view("overlay") for k, ls in labels.items()
              if any(x.startswith("EVPN gateway") for x in ls)}
        for a, b in sorted({(c.a.device, c.b.device) for c in fabric_cables(fabric)}):
            if not drawn[(a, b)]:
                errs.append(f"EVPN session {a} - {b} on no overlay page")
        for c in fabric.cables:
            if c.a.role == ROLE_DCI_CIRCUIT and c.b.role == ROLE_DCI_CIRCUIT and (c.a.device, c.b.device) not in gw:
                errs.append(f"EVPN gateway session {c.a.device} - {c.b.device} on no overlay page")
    if "services" in views:
        fab = {id(c) for c in fabric_cables(fabric)}
        for c in fabric.cables:
            if id(c) in fab or ROLE_MGMT in (c.a.role, c.b.role):
                continue
            want = f"A {_end_text(v, c.a.device, c.a.interface)}"
            for site in {fabric.devices[c.a.device].site, fabric.devices[c.b.device].site} - {None}:
                n = sum(want in x and f"B {_end_text(v, c.b.device, c.b.interface)}" in x
                        for k, (_n, labels, _t) in pages.items() if k.startswith(f"services/{site}-")
                        for x in labels.get((c.a.device, c.b.device), []))
                if n != 1:
                    errs.append(f"cable {c.name} not on the services page of {site} once ({n} times)")
        text = "".join(t for _n, _l, t in in_view("services"))
        nodes = Counter(n for nn, _l, _t in in_view("services") for n in nn)
        for a in v.attachments:
            if nodes[f"att:{a.name}"] != 1:
                errs.append(f"attachment {a.name} {nodes[f'att:{a.name}']} times on the services pages (want 1)")
        for x in v.l2vlans:
            if text.count(t := q(_l2_line(x))[1:-1]) != 1:
                errs.append(f"L2 VLAN {x.name} {text.count(t)} times on the services pages (want 1)")
    if "services" in views or "tenancy" in views:
        text = "".join(t for view in ("services", "tenancy") for _n, _l, t in in_view(view))
        errs += [f"VRF {x} is on no services or tenancy page" for x in sorted(v.vrfs)
                 if f"VRF {x}:" not in text and f'"vrf:{x}" [' not in text]
    if "tenancy" in views:
        for s in v.segments:
            for p in (s.pods if s.stretched else (s.pod,)):
                nodes = pages.get(f"tenancy/{p}.dot", ((), {}, ""))[0]
                if f"seg:{s.name}" not in nodes:
                    errs.append(f"segment {s.name} not on the tenancy page of {p}")
    if "management" in views:
        text = "".join(t for _n, _l, t in in_view("management"))
        have = {d for (d, i) in v.addresses if v.intf_role.get((d, i)) == ROLE_MGMT}
        errs += [f"device {n} has no management address in the reply" for n in sorted(fabric.devices)
                 if n not in have]
        for (d, i), addrs in sorted(v.addresses.items()):
            if v.intf_role.get((d, i)) == ROLE_MGMT and d in fabric.devices:
                errs += [f"management address {d} {a} {text.count(t)} times (want 1)" for a in addrs
                         if text.count(t := q(_mgmt_line(v, d, i, a))[1:-1]) != 1]
    return errs
