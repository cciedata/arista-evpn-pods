"""Pod plan: pure functions that turn the pod_site query result into the planned objects of one pod.

No SDK and no design values: every count, port, model, prefix length, index and ASN/VNI stride comes from the
query result (FabricDesign, Site, Hall, FabricPodType, FabricPod, DcimDeviceType, FabricSegmentTemplate,
FabricStretchApproval).
The code holds only schema names (role dropdown values, attribute names) and the naming/description scheme.

A border pod (pod_class border) plans the DC's central part with it: the super-spines, their racks and ports, the
firewall and ISP stand-ins with their links and attachments, the border-edge links, (in the owning DC) the DCI links
and the DC's approved stretched segments.
A server or lab pod plans its pod spines, leaf pairs, racks, links up to the super-spines and its segment set.
A missing or out-of-range value raises PlanError; nothing is filled in.
"""
from __future__ import annotations

import ipaddress
import json
import string
from dataclasses import asdict, dataclass, field


class PlanError(ValueError):
    """A value is missing from Infrahub or breaks a scheme."""


# Schema names: device role dropdown values and the pod type attribute that holds each pair role's count and model.
ROLE_SUPER_SPINE = "super_spine"
ROLE_POD_SPINE = "pod_spine"
ROLE_BORDER_LEAF, ROLE_EDGE, ROLE_DCI, ROLE_DMZ = "border_leaf", "edge", "dci", "dmz"
ROLE_FIREWALL, ROLE_ISP = "firewall", "isp_router"        # stand-ins: no model, no loopback
PAIR_COUNT_FIELD = {"leaf": "leaf_pair_count", "border_leaf": "border_pair_count",
                    "service_leaf": "service_pair_count", "dci": "dci_pair_count", "edge": "edge_pair_count",
                    "dmz": "dmz_pair_count"}
PAIR_MODEL_FIELD = {"leaf": "leaf_model", "border_leaf": "border_model", "service_leaf": "border_model",
                    "dci": "border_model", "edge": "border_model", "dmz": "border_model"}
POD_CLASS_BORDER = "border"
UPLINK_SPINE_TO_PLANE = "spine_to_plane"
UPLINK_DIRECT = "direct_to_all_super_spines"

# Naming scheme: <prefix>-<short><k>; a switch pair has two members (FabricSwitchPair).
SHORT = {"super_spine": "SS", "pod_spine": "S", "leaf": "L", "border_leaf": "BL", "service_leaf": "SL",
         "dci": "DCI", "edge": "EDGE", "dmz": "DMZ", "isp_router": "ISP"}
PAIR_MEMBERS = ("a", "b")
VRF_ROLE_TRANSIT = "transit"                                       # FabricVRF.vrf_role choice
VTEP_ROLES = {"leaf", "border_leaf", "service_leaf", "dci"}            #
RACK_NETWORK, RACK_SERVER, RACK_CENTRAL = "network", "server", "central"

# Interface naming scheme
LOOPBACK0, LOOPBACK1 = "Loopback0", "Loopback1"
LOOPBACK0_DESCRIPTION = "Router ID, BGP peering"
LOOPBACK1_DESCRIPTION = "VTEP source (Vxlan1)"
MGMT_DESCRIPTION = "OOB management"
IF_ROLE_FABRIC, IF_ROLE_ACCESS, IF_ROLE_MGMT = "fabric", "access", "management"
IF_ROLE_PEERING, IF_ROLE_UPSTREAM, IF_ROLE_DCI = "peering", "upstream", "dci_circuit"      #
SVI_PREFIX = "Vlan"
IF_USED, IF_FREE = "provisioning", "free"


@dataclass(frozen=True)
class DeviceType:
    name: str
    height: int
    management_interface: str
    ports: tuple[str, ...]


@dataclass(frozen=True)
class Rack:
    name: str
    hall: str
    rack_role: str
    pod: str


@dataclass(frozen=True)
class Device:
    name: str
    role: str
    model: str | None          # None: a stand-in (firewall unit, ISP router)
    rack: str
    position: int | None
    asn: int
    loopback0: str | None
    vtep: str | None
    pod: str
    pair: str | None
    n: int
    oob: str
    mgmt_interface: str


@dataclass(frozen=True)
class Interface:
    device: str
    name: str
    virtual: bool
    role: str | None
    status: str
    description: str
    address: str | None = None
    address_v6: str | None = None         #


@dataclass(frozen=True)
class Link:
    a_device: str
    a_interface: str
    b_device: str
    b_interface: str


@dataclass(frozen=True)
class Attachment:
    """One firewall cluster VRF attachment on its attach pair."""
    name: str
    pair: str
    vrf: str
    vlan_id: int
    prefix: str
    peer_devices: tuple[str, ...]
    peer_address: str
    peer_asn: int
    prefix_v6: str | None = None           # IPv6 VRFs only
    peer_address_v6: str | None = None


@dataclass(frozen=True)
class L2Vlan:
    """An L2-only VLAN on a switch pair with its gateway on a firewall cluster."""
    name: str
    pair: str
    vlan_id: int
    prefix: str
    gateway_devices: tuple[str, ...]
    gateway_address: str
    prefix_v6: str | None = None           #
    gateway_address_v6: str | None = None


@dataclass(frozen=True)
class Prefix:
    prefix: str
    description: str
    member_type: str
    role: str | None = None


@dataclass(frozen=True)
class Pair:
    name: str
    role: str
    members: tuple[str, ...]


@dataclass(frozen=True)
class Segment:
    name: str
    template: str
    vlan_id: int
    l2_vni: int
    prefix: str
    vrf: str


@dataclass(frozen=True)
class StretchedSegment:
    """One approved cross-pod segment of a DC: named after its approval."""
    name: str
    vlan_id: int
    l2_vni: int
    prefix: str
    vrf: str
    pods: tuple[str, ...]


@dataclass(frozen=True)
class Asn:
    asn: int
    description: str


@dataclass
class Plan:
    pod: str
    site: str
    allocation_block: str
    prefixes: list[Prefix] = field(default_factory=list)
    racks: list[Rack] = field(default_factory=list)
    devices: list[Device] = field(default_factory=list)
    interfaces: list[Interface] = field(default_factory=list)
    links: list[Link] = field(default_factory=list)
    pairs: list[Pair] = field(default_factory=list)
    asns: list[Asn] = field(default_factory=list)
    segments: list[Segment] = field(default_factory=list)
    released: list[tuple[str, str]] = field(default_factory=list)   # super-spine pod ports no planned pod owns
    attachments: list[Attachment] = field(default_factory=list)
    l2vlans: list[L2Vlan] = field(default_factory=list)
    far_sites: dict[str, str] = field(default_factory=dict)          # far-end device of another DC -> its site
    stretched: list[StretchedSegment] = field(default_factory=list)  # border run: the DC's stretched segments


def cable_name(link: Link) -> str:
    """Cable human-friendly id from both ends (DcimCable name pattern)."""
    return f"{link.a_device} {link.a_interface} <-> {link.b_device} {link.b_interface}"


# ---------------------------------------------------------------- query result -> plain values

def _node(rel):
    return rel.get("node") if isinstance(rel, dict) else None


def _flat(node: dict | None) -> dict:
    """{attr: {"value": v}} -> {attr: v}; relationships {"node": {...}} -> flattened dicts."""
    out = {}
    for key, val in (node or {}).items():
        if isinstance(val, dict) and "value" in val:
            out[key] = val["value"]
        elif isinstance(val, dict) and "node" in val:
            out[key] = _flat(val["node"]) if val["node"] is not None else None
        elif isinstance(val, dict) and "edges" in val:
            out[key] = [_flat(e["node"]) for e in val["edges"]]
        else:
            out[key] = val
    return out


def need(obj: dict, key: str, where: str):
    value = (obj or {}).get(key)
    if value is None or value == [] or value == "":
        raise PlanError(f"{where}.{key} is missing in Infrahub")
    return value


def parse(data: dict, pod_name: str | None = None) -> dict:
    """Plain inputs from the pod_site query result (GraphQL shape: edges/node/value)."""
    pods = [_flat(e["node"]) for e in need(need(data, "FabricPod", "query"), "edges", "FabricPod")]
    if pod_name is not None:
        pods = [p for p in pods if p.get("name") == pod_name]
    if len(pods) != 1:
        raise PlanError(f"query must return exactly one FabricPod, got {len(pods)}")
    designs = [_flat(e["node"]) for e in need(need(data, "FabricDesign", "query"), "edges", "FabricDesign")]
    if len(designs) != 1:
        raise PlanError(f"query must return exactly one FabricDesign, got {len(designs)}")
    templates = [_flat(e["node"]) for e in need(data, "FabricSegmentTemplate", "query").get("edges", [])]
    vrfs = [_flat(e["node"]) for e in (data.get("FabricVRF") or {}).get("edges", [])]
    sites = [_flat(e["node"]) for e in (data.get("LocationSite") or {}).get("edges", [])]
    stretch = [_flat(e["node"]) for e in need(data, "FabricStretchApproval", "query").get("edges", [])]
    return {"pod": pods[0], "design": designs[0], "templates": templates, "vrfs": vrfs, "sites": sites,
            "stretch_approvals": stretch}


def device_type(dt: dict | None, where: str) -> DeviceType:
    dt = dt or {}
    ports = []
    for group in need(dt, "port_groups", where):
        ports.extend(need(group, "interfaces", f"{where}.port_groups"))
    if len(set(ports)) != len(ports):
        raise PlanError(f"{where}: a port appears twice in port_groups")
    if len(ports) != need(dt, "front_panel_port_count", where):
        raise PlanError(f"{where}: port_groups hold {len(ports)} ports, front_panel_port_count differs")
    return DeviceType(need(dt, "name", where), need(dt, "height", where),
                      need(dt, "management_interface", where), tuple(ports))


# ---------------------------------------------------------------- schemes

class Ctx:
    """Values shared by every scheme of one plan run."""

    def __init__(self, inp: dict):
        self.design = d = inp["design"]
        self.pod = pod = inp["pod"]
        self.site = need(pod, "site", "FabricPod")
        self.hall = need(pod, "hall", "FabricPod")
        self.ptype = need(pod, "pod_type", "FabricPod")
        self.templates = inp["templates"]
        self.vrf_rows = inp.get("vrfs") or []
        self.vrfs = {need(v, "name", "FabricVRF") for v in self.vrf_rows}
        self.sites = inp.get("sites") or []
        self.stretch_approvals = inp.get("stretch_approvals") or []
        self.pod_name = need(pod, "name", "FabricPod")
        self.pod_index = need(pod, "pod_index", self.pod_name)
        self.dc_index = need(self.site, "dc_index", "LocationSite")
        self.is_border = need(self.ptype, "pod_class", "FabricPodType") == POD_CLASS_BORDER
        block = ipaddress.ip_network(need(need(self.site, "fabric_block", "LocationSite"), "prefix", "fabric_block"))
        if block.prefixlen != need(d, "dc_block_prefix_length", "FabricDesign"):
            raise PlanError(f"{block}: prefix length differs from FabricDesign.dc_block_prefix_length")
        self.block = block
        central = need(d, "central_block_index", "FabricDesign")
        index = central if self.is_border else self.pod_index
        if not self.is_border and self.pod_index in (central, need(d, "stretch_block_index", "FabricDesign")):
            raise PlanError(f"{self.pod_name}: pod_index {self.pod_index} is a reserved /18 index")
        self.pod_block = self.subnet(block, need(d, "pod_block_prefix_length", "FabricDesign"), index)
        seg_len = need(d, "segment_prefix_length", "FabricDesign")
        self.lo_net = self.subnet(self.pod_block, seg_len, need(d, "loopback0_subnet_index", "FabricDesign"))
        self.vtep_net = self.subnet(self.pod_block, seg_len, need(d, "vtep_subnet_index", "FabricDesign"))
        # OOB: the pod's subnet of the DC OOB block at the same index as its /18
        oob = ipaddress.ip_network(need(need(self.site, "oob_block", "LocationSite"), "prefix", "oob_block"))
        if oob.prefixlen != need(d, "oob_block_prefix_length", "FabricDesign"):
            raise PlanError(f"{oob}: prefix length differs from FabricDesign.oob_block_prefix_length")
        self.oob_net = self.subnet(oob, need(d, "oob_subnet_prefix_length", "FabricDesign"), index)
        self.oob_offset = need(d, "oob_host_offset", "FabricDesign")
        # pods of the DC that take super-spine ports; one links_per_super_spine for all of them
        self.plane_pods = {}
        for p in need(self.site, "pods", "LocationSite"):
            ptype = need(p, "pod_type", f"FabricPod {p.get('name')}")
            if need(ptype, "uplink_pattern", "FabricPodType") == UPLINK_SPINE_TO_PLANE:
                self.plane_pods[need(p, "name", "FabricPod")] = (need(p, "pod_index", p["name"]),
                                                                  need(ptype, "links_per_super_spine", p["name"]))
        if len({links for _i, links in self.plane_pods.values()}) > 1:
            raise PlanError(f"{need(self.site, 'name', 'LocationSite')}: pod types differ in links_per_super_spine "
                            f"{sorted(self.plane_pods.values())}; super-spine slices need one value")

    def oob_host(self, slot: int) -> str:
        """ Management1 = OOB subnet network + oob_host_offset + slot, with the subnet length."""
        host = self.oob_offset + slot
        if not 0 < host < self.oob_net.num_addresses - 1:
            raise PlanError(f"{self.oob_net}: no OOB host {host}")
        return f"{self.oob_net.network_address + host}/{self.oob_net.prefixlen}"

    @staticmethod
    def subnet(net, new_prefix: int, index: int):
        """The index-th subnet of net at new_prefix, by arithmetic (no enumeration)."""
        if new_prefix < net.prefixlen or index < 0:
            raise PlanError(f"{net}: no /{new_prefix} number {index}")
        count = 1 << (new_prefix - net.prefixlen)
        if index >= count:
            raise PlanError(f"{net}: /{new_prefix} index {index} outside the block ({count} subnets)")
        size = 1 << (net.max_prefixlen - new_prefix)
        return ipaddress.ip_network((int(net.network_address) + index * size, new_prefix))

    def asn(self, pod_index: int, n: int) -> int:
        """ first + dc x dc_stride + pod x pod_stride + n."""
        d = self.design
        pod_stride = need(d, "asn_pod_stride", "FabricDesign")
        dc_stride = need(d, "asn_dc_stride", "FabricDesign")
        if not 0 <= n < pod_stride or pod_index * pod_stride + n >= dc_stride:
            raise PlanError(f"ASN offset n={n} or pod {pod_index} outside its stride")
        value = need(d, "asn_range_first", "FabricDesign") + self.dc_index * dc_stride + pod_index * pod_stride + n
        if value > need(d, "asn_range_last", "FabricDesign"):
            raise PlanError(f"ASN {value} above asn_range_last")
        return value

    @staticmethod
    def iface(net, host: int) -> str:
        """Host number host of net with the subnet length (attachment and link addresses). A point-to-point subnet
        (RFC 3021) uses both addresses; any longer subnet refuses its network and broadcast address."""
        p2p = net.prefixlen >= net.max_prefixlen - 1
        if not (0 <= host < net.num_addresses if p2p else 0 < host < net.num_addresses - 1):
            raise PlanError(f"{net}: no host {host}")
        return f"{net.network_address + host}/{net.prefixlen}"

    def host(self, net, slot: int) -> str:
        """ host address = network + slot (slot 1.. in plan device order) as a host route."""
        if not 0 < slot < net.num_addresses - 1:
            raise PlanError(f"{net}: no host slot {slot}")
        return f"{net.network_address + slot}/{net.max_prefixlen}"


def super_spines(ctx: Ctx) -> list[tuple[str, int, int]]:
    """(name, plane, box) in super-spine order P1A, P1B, P2A, ...."""
    d = ctx.design
    planes = need(d, "super_spine_planes", "FabricDesign")
    boxes = need(d, "super_spine_boxes_per_plane", "FabricDesign")
    if boxes > len(string.ascii_uppercase):
        raise PlanError("super_spine_boxes_per_plane exceeds the box letters")
    site = need(ctx.site, "name", "LocationSite")
    return [(f"{site}-{SHORT[ROLE_SUPER_SPINE]}{plane + 1}{string.ascii_uppercase[box]}", plane, box)
            for plane in range(planes) for box in range(boxes)]


def super_spine_pod_ports(ctx: Ctx, model: DeviceType) -> tuple[str, ...]:
    """Server pod ports of a super-spine: model ports before the first border port."""
    border_ports = need(ctx.design, "super_spine_border_ports", "FabricDesign")
    if border_ports[0] not in model.ports:
        raise PlanError(f"{model.name}: super_spine_border_ports not on the model")
    return model.ports[:model.ports.index(border_ports[0])]


class _Owned(set):
    pool: tuple[str, ...] = ()


def pod_slot(ctx: Ctx, pod_index: int, links: int, pool) -> range:
    """Indices into the pod port pool for one pod: [(p-1)L, pL)."""
    slot = pod_index - 1
    if slot < 0 or (slot + 1) * links > len(pool):
        raise PlanError(f"pod_index {pod_index} has no super-spine ports ({len(pool)} pod ports)")
    return range(slot * links, (slot + 1) * links)


def owned_pod_ports(ctx: Ctx, model: DeviceType) -> _Owned:
    """Super-spine pod ports that a planned spine_to_plane pod of the DC owns."""
    owned = _Owned()
    owned.pool = super_spine_pod_ports(ctx, model)
    for index, links in ctx.plane_pods.values():
        owned.update(owned.pool[i] for i in pod_slot(ctx, index, links, owned.pool))
    return owned


def _check_ports(ports, model: DeviceType, what: str) -> None:
    missing = [p for p in ports if p not in model.ports]
    if missing:
        raise PlanError(f"{what}: {missing} not on {model.name}")


# ---------------------------------------------------------------- the plan

def build(inp: dict) -> Plan:
    ctx = Ctx(inp)
    d, pt = ctx.design, ctx.ptype
    hall = need(ctx.hall, "name", "LocationHall")
    plan = Plan(pod=ctx.pod_name, site=need(ctx.site, "name", "LocationSite"), allocation_block=str(ctx.pod_block))
    plan.prefixes += [Prefix(str(ctx.pod_block), f"{ctx.pod_name} allocation block", "prefix"),
                      Prefix(str(ctx.lo_net), f"{ctx.pod_name} {LOOPBACK0}", "address"),
                      Prefix(str(ctx.vtep_net), f"{ctx.pod_name} VTEP {LOOPBACK1}", "address"),
                      Prefix(str(ctx.oob_net), f"{ctx.pod_name} OOB", "address", IF_ROLE_MGMT)]
    ss_model = device_type(need(d, "super_spine_model", "FabricDesign"), "FabricDesign.super_spine_model")
    spines = super_spines(ctx)
    used_u: dict[str, int] = {}

    def place(rack: str, model: DeviceType) -> int:
        position = used_u.get(rack, 1)     # stack from U1 in plan order
        used_u[rack] = position + model.height
        return position

    def add_device(name, role, model: DeviceType, rack, asn, pair=None, n=0):
        slot = len(plan.devices) + 1
        vtep = ctx.host(ctx.vtep_net, slot) if role in VTEP_ROLES else None
        dev = Device(name, role, model.name, rack, place(rack, model), asn, ctx.host(ctx.lo_net, slot), vtep,
                     ctx.pod_name, pair, n, ctx.oob_host(slot), model.management_interface)
        plan.devices.append(dev)
        plan.interfaces.append(Interface(name, model.management_interface, False, IF_ROLE_MGMT, IF_USED,
                                         MGMT_DESCRIPTION, dev.oob))
        plan.interfaces.append(Interface(name, LOOPBACK0, True, None, IF_USED, LOOPBACK0_DESCRIPTION, dev.loopback0))
        if vtep:
            plan.interfaces.append(Interface(name, LOOPBACK1, True, None, IF_USED, LOOPBACK1_DESCRIPTION, vtep))
        return dev

    models: dict[str, DeviceType] = {}
    ports_used: dict[tuple[str, str], Interface] = {}

    def use(device: str, port: str, role: str, description: str, address: str | None = None,
            address_v6: str | None = None):
        key = (device, port)
        if key in ports_used:
            raise PlanError(f"{device} {port} used twice")
        ports_used[key] = Interface(device, port, False, role, IF_USED, description, address, address_v6)

    def add_standin(name, role, rack, asn, n, slot):
        """Firewall unit or ISP router stand-in: OOB address only, at a stable slot past the switches."""
        taken = {dv.oob for dv in plan.devices}
        switches = sum(1 for dv in plan.devices if dv.model is not None)
        if slot <= switches or ctx.oob_host(slot) in taken:
            raise PlanError(f"{name}: OOB slot {slot} taken (switches use 1..{switches})")
        mgmt = need(d, "standin_mgmt_interface", "FabricDesign")
        dev = Device(name, role, None, rack, None, asn, None, None, ctx.pod_name, None, n, ctx.oob_host(slot), mgmt)
        plan.devices.append(dev)
        plan.interfaces.append(Interface(name, mgmt, False, IF_ROLE_MGMT, IF_USED, MGMT_DESCRIPTION, dev.oob))
        return dev

    def link(a, a_port, b, b_port, role=IF_ROLE_FABRIC, a_addr=None, b_addr=None, v6=(None, None)):
        plan.links.append(Link(a, a_port, b, b_port))
        use(a, a_port, role, f"{b} {b_port}", a_addr, v6[0])
        use(b, b_port, role, f"{a} {a_port}", b_addr, v6[1])

    # central part: super-spines in the central racks
    if ctx.is_border:
        rack_count = need(d, "super_spine_rack_count", "FabricDesign")
        ss_racks = [Rack(f"{plan.site}-{SHORT[ROLE_SUPER_SPINE]}-R{r + 1}", hall, RACK_CENTRAL, ctx.pod_name)
                    for r in range(rack_count)]
        plan.racks += ss_racks
        ss_asn = ctx.asn(ctx.pod_index, 0)
        plan.asns.append(Asn(ss_asn, f"{plan.site} super-spines"))
        for name, _plane, box in spines:
            add_device(name, ROLE_SUPER_SPINE, ss_model, ss_racks[box % rack_count].name, ss_asn)
            models[name] = ss_model

    # network racks, then server racks
    prefix = ctx.pod_name
    net_racks = [Rack(f"{prefix}-NET{r + 1}", hall, RACK_NETWORK, ctx.pod_name)
                 for r in range(need(pt, "network_rack_count", "FabricPodType"))]
    srv_racks = [Rack(f"{prefix}-R{r + 1}", hall, RACK_SERVER, ctx.pod_name)
                 for r in range(pt.get("server_rack_count") or 0)]
    plan.racks += net_racks + srv_racks

    # pod spines
    spine_count = pt.get("pod_spine_count") or 0
    pod_spines = []
    if spine_count:
        sp_model = device_type(need(pt, "pod_spine_model", "FabricPodType"), "FabricPodType.pod_spine_model")
        sp_asn = ctx.asn(ctx.pod_index, 0)
        plan.asns.append(Asn(sp_asn, f"{ctx.pod_name} pod spines"))
        for s in range(spine_count):
            name = f"{prefix}-{SHORT[ROLE_POD_SPINE]}{s + 1}"
            pod_spines.append(add_device(name, ROLE_POD_SPINE, sp_model, net_racks[s % len(net_racks)].name, sp_asn))
            models[name] = sp_model

    # pairs in pair_role_order; switch n = 1.. drives ASN offset
    pair_racks = srv_racks or net_racks
    role_order = need(pt, "pair_role_order", "FabricPodType")
    total_pairs = sum(need(pt, PAIR_COUNT_FIELD[r], "FabricPodType") for r in role_order)
    if total_pairs % len(pair_racks):
        raise PlanError(f"{ctx.pod_name}: {total_pairs} pairs do not divide over {len(pair_racks)} racks")
    pairs_per_rack = total_pairs // len(pair_racks)
    if srv_racks and pairs_per_rack != need(d, "leaf_pairs_per_rack", "FabricDesign"):
        raise PlanError(f"{ctx.pod_name}: {pairs_per_rack} pairs per server rack, design says otherwise")
    n = 0
    q = 0
    pair_devices: dict[str, list[Device]] = {}
    for role in role_order:
        model_field = PAIR_MODEL_FIELD[role]
        model = device_type(need(pt, model_field, "FabricPodType"), f"FabricPodType.{model_field}")
        pair_devices[role] = []
        for i in range(pt[PAIR_COUNT_FIELD[role]]):
            rack = pair_racks[q // pairs_per_rack].name
            first = i * len(PAIR_MEMBERS)
            names = [f"{prefix}-{SHORT[role]}{first + m + 1}" for m in range(len(PAIR_MEMBERS))]
            pair_name = f"{prefix}-ESI-{'-'.join(x.rsplit('-', 1)[-1] for x in names)}"     #
            for name in names:
                n += 1
                asn = ctx.asn(ctx.pod_index, n)
                plan.asns.append(Asn(asn, name))
                pair_devices[role].append(add_device(name, role, model, rack, asn, pair_name, n))
                models[name] = model
            plan.pairs.append(Pair(pair_name, role, tuple(names)))
            q += 1

    pattern = need(pt, "uplink_pattern", "FabricPodType")
    per_ss = need(pt, "links_per_super_spine", "FabricPodType")
    if pattern == UPLINK_SPINE_TO_PLANE:
        _spine_to_plane(ctx, plan, pod_spines, pair_devices, models, spines, ss_model, per_ss, link, use)
    elif pattern == UPLINK_DIRECT:
        _direct(ctx, plan, pair_devices, models, spines, ss_model, per_ss, link)
    else:
        raise PlanError(f"{ctx.pod_name}: unknown uplink_pattern {pattern}")
    dci_skip = False
    if ctx.is_border:
        ext = _External(ctx, plan, pair_devices, models, link, add_standin)
        ext.firewalls()
        ext.dmz()
        ext.edge()
        dci_skip = not ext.dci()
        plan.stretched, stretch_prefixes = _stretched(ctx)
        plan.prefixes += stretch_prefixes

    # every front-panel port of every planned device; unused ports free. One writer per node:
    # a super-spine's server pod ports (the pod pool) are written only by the pod run that owns the slice, never by
    # the border run. Pool ports no planned pod owns (pod removed, moved or retyped) are only listed for the report.
    # A DCI switch's circuit ports belong to the DCI link owner's run: skipped here when that is
    # the other DC's run. Stand-ins have no model: only their planned ports are written.
    owned = owned_pod_ports(ctx, ss_model)
    not_mine = set(need(d, "dci_circuit_ports", "FabricDesign")) if dci_skip else set()
    for dev in plan.devices:
        for port in models[dev.name].ports if dev.name in models else ():
            planned = ports_used.pop((dev.name, port), None)
            if planned is None and dev.role == ROLE_SUPER_SPINE and port in owned.pool:
                if port not in owned:
                    plan.released.append((dev.name, port))
                continue
            if planned is None and dev.role == ROLE_DCI and port in not_mine:
                continue
            plan.interfaces.append(planned or Interface(dev.name, port, False, None, IF_FREE, ""))
    plan.interfaces += [ports_used[k] for k in sorted(ports_used)]   # far ends on super-spines of the central part

    if not ctx.is_border:
        plan.segments, seg_prefixes = _segments(ctx)
        plan.prefixes += seg_prefixes
    plan.asns.sort(key=lambda a: a.asn)
    return plan


def _spine_to_plane(ctx, plan, pod_spines, pair_devices, models, spines, ss_model, per_ss, link, use):
    d = ctx.design
    leaves = [dv for role in pair_devices for dv in pair_devices[role]]
    up = need(d, "leaf_uplink_ports", "FabricDesign")
    down = need(d, "pod_spine_downlink_ports", "FabricDesign")
    per_spine = need(d, "leaf_uplinks_per_pod_spine", "FabricDesign")
    if len(up) < len(pod_spines) * per_spine or len(down) < len(leaves) * per_spine:
        raise PlanError(f"{ctx.pod_name}: leaf uplink or pod spine downlink ports too few")
    # leaf n uplink block s to pod spine s, pod spine downlink block n to leaf n
    for li, leaf in enumerate(leaves):
        _check_ports(up, models[leaf.name], "leaf_uplink_ports")
        for si, spine in enumerate(pod_spines):
            for j in range(per_spine):
                link(leaf.name, up[si * per_spine + j], spine.name, down[li * per_spine + j])
    # server ports
    server_ports = need(d, "leaf_server_ports", "FabricDesign")
    if len(server_ports) != need(d, "servers_per_rack", "FabricDesign"):
        raise PlanError("leaf_server_ports count differs from servers_per_rack")
    for leaf in leaves:
        _check_ports(server_ports, models[leaf.name], "leaf_server_ports")
        for j, port in enumerate(server_ports):
            use(leaf.name, port, IF_ROLE_ACCESS, f"{leaf.rack} server {j + 1}")         #
    # pod spine s -> plane s; uplinks split over the plane's boxes
    boxes = need(d, "super_spine_boxes_per_plane", "FabricDesign")
    planes = need(d, "super_spine_planes", "FabricDesign")
    if len(pod_spines) != planes:
        raise PlanError(f"{ctx.pod_name}: {len(pod_spines)} pod spines for {planes} planes")
    uplinks = need(d, "pod_spine_uplink_ports", "FabricDesign")
    if len(uplinks) != boxes * per_ss:
        raise PlanError("pod_spine_uplink_ports differ from boxes per plane x links_per_super_spine")
    pool = super_spine_pod_ports(ctx, ss_model)
    other = {links for _i, links in ctx.plane_pods.values()} - {per_ss}
    if other:
        raise PlanError(f"{ctx.pod_name}: links_per_super_spine {per_ss} differs from other pods of the DC {other}")
    slot = pod_slot(ctx, ctx.pod_index, per_ss, pool)
    for si, spine in enumerate(pod_spines):
        _check_ports(uplinks, models[spine.name], "pod_spine_uplink_ports")
        for name, plane, box in spines:
            if plane != si:
                continue
            for j in range(per_ss):
                link(spine.name, uplinks[box * per_ss + j], name, pool[slot[j]])


def _direct(ctx, plan, pair_devices, models, spines, ss_model, per_ss, link):
    """Attached roles to every super-spine."""
    d = ctx.design
    attached = [dv for role in need(ctx.ptype, "super_spine_attached_roles", "FabricPodType")
                for dv in pair_devices.get(role, [])]
    up = need(d, "border_uplink_ports", "FabricDesign")
    ss_ports = need(d, "super_spine_border_ports", "FabricDesign")
    if len(up) < len(spines) * per_ss or len(ss_ports) < len(attached) * per_ss:
        raise PlanError(f"{ctx.pod_name}: border uplink or super-spine border ports too few")
    _check_ports(ss_ports, ss_model, "super_spine_border_ports")
    for ai, dev in enumerate(attached):
        _check_ports(up, models[dev.name], "border_uplink_ports")
        for k, (name, _plane, _box) in enumerate(spines):
            for j in range(per_ss):
                link(dev.name, up[k * per_ss + j], name, ss_ports[ai * per_ss + j])


class _External:
    """Border pod links beyond the super-spines: firewall clusters on
    their attach pair, border leaves to the edge pair, ISP routers to the edge pair, and the DCI links when this DC
    owns them."""

    def __init__(self, ctx, plan, pair_devices, models, link, add_standin):
        self.ctx, self.plan, self.pairs, self.models = ctx, plan, pair_devices, models
        self.link, self.add_standin = link, add_standin
        d = self.d = ctx.design
        seg_len = need(d, "segment_prefix_length", "FabricDesign")
        reserved = {need(d, "loopback0_subnet_index", "FabricDesign"), need(d, "vtep_subnet_index", "FabricDesign")}
        index = {k: need(d, k, "FabricDesign") for k in
                 ("firewall_attachment_subnet_index", "external_link_subnet_index", "dci_link_subnet_index")}
        dmz_first = need(d, "dmz_subnet_index_first", "FabricDesign")
        dmz = set(range(dmz_first, dmz_first + need(d, "dmz_vlan_count", "FabricDesign")))
        if len(set(index.values()) | reserved | dmz) != len(index) + len(reserved) + len(dmz):
            raise PlanError(f"central /24 indexes clash: {index}, DMZ {sorted(dmz)} and loopback indexes "
                            f"{sorted(reserved)}")
        self.nets = {k: ctx.subnet(ctx.pod_block, seg_len, i) for k, i in index.items()}
        self.p2p_len = need(d, "p2p_link_prefix_length", "FabricDesign")
        if self.p2p_len != ctx.pod_block.max_prefixlen - 1:
            raise PlanError("p2p_link_prefix_length: links are numbered point-to-point (RFC 3021)")
        self.p2p_next = {}
        self.clusters = need(d, "firewall_clusters", "FabricDesign")
        self.vlan_max = need(d, "vlan_id_max", "FabricDesign")
        self.cluster_units: dict[str, list[str]] = {}
        self.units: dict[str, tuple[tuple[str, ...], str]] = {}
        self._ipv6()

    def _ipv6(self):
        """IPv6 up to the DMZ only: the DC's one IPv6 internet aggregate (LocationSite) holds a /64
        of /127 links (RFC 6164), one /64 per IPv6 VRF attachment and one /64 per DMZ VLAN, all at indexes from
        FabricDesign. No IPv6 VRF: no IPv6 at all."""
        d, ctx, plan = self.d, self.ctx, self.plan
        # every internet aggregate (IPv4 and IPv6) is an IpamPrefix written by its DC's border run, the one writer;
        # templates only read them
        aggs = [ipaddress.ip_network(p) for p in need(ctx.site, "internet_aggregates", "LocationSite")]
        for agg in aggs:
            plan.prefixes.append(Prefix(str(agg), f"{plan.site} internet aggregate", "prefix"))
        self.v6_vrfs = d.get("ipv6_vrfs")
        if self.v6_vrfs is None:
            raise PlanError("FabricDesign.ipv6_vrfs is missing in Infrahub")
        self.v6_agg = None
        if not self.v6_vrfs:
            return
        roles = {v["name"]: v.get("vrf_role") for v in ctx.vrf_rows}
        bad = [v for v in self.v6_vrfs if roles.get(v) != VRF_ROLE_TRANSIT]
        if bad:
            raise PlanError(f"ipv6_vrfs {bad}: not a transit VRF in Infrahub; tenant VRFs stay IPv4")
        v6 = [a for a in aggs if isinstance(a, ipaddress.IPv6Network)]
        if len(v6) != 1:
            raise PlanError(f"{plan.site}: needs exactly one IPv6 internet aggregate, has {len(v6)}")
        self.v6_agg = v6[0]
        self.v6_len = need(d, "v6_subnet_prefix_length", "FabricDesign")
        self.p2p6_len = need(d, "p2p_link_v6_prefix_length", "FabricDesign")
        if self.p2p6_len != self.v6_agg.max_prefixlen - 1:
            raise PlanError("p2p_link_v6_prefix_length: IPv6 links are /127 (RFC 6164)")
        link = need(d, "v6_link_subnet_index", "FabricDesign")
        isp = need(d, "v6_isp_link_subnet_index", "FabricDesign")     # own /64, stable ISP addresses
        vrf_index = {v["name"]: v.get("attachment_index") for v in ctx.vrf_rows}
        att_first = need(d, "v6_attachment_subnet_index_first", "FabricDesign")
        att = {att_first + need(vrf_index, v, f"FabricVRF {v}.attachment_index") for v in self.v6_vrfs}
        dmz_first = need(d, "v6_dmz_subnet_index_first", "FabricDesign")
        dmz = set(range(dmz_first, dmz_first + need(d, "dmz_vlan_count", "FabricDesign")))
        if len({link, isp} | att | dmz) != len([link, isp, *att, *dmz]):
            raise PlanError(f"IPv6 /64 indexes clash: links {link}, ISP links {isp}, attachments {sorted(att)}, "
                            f"DMZ {sorted(dmz)}")
        self.v6_links = {"border": ctx.subnet(self.v6_agg, self.v6_len, link),
                         "isp": ctx.subnet(self.v6_agg, self.v6_len, isp)}
        plan.prefixes.append(Prefix(str(self.v6_links["border"]), f"{plan.pod} border-edge IPv6 links", "prefix"))
        plan.prefixes.append(Prefix(str(self.v6_links["isp"]), f"{plan.pod} edge-ISP IPv6 links", "prefix"))
        self.p2p6_next = {}

    def p2p6(self, key: str, a_end: str, b_end: str) -> tuple[str, str]:
        """Next /127 of the IPv6 link /64 key (RFC 6164): (A end, B end) = addresses 0 and 1 of the /127; address 0
        is the Subnet-Router anycast address, which RFC 6164 section 5 allows on /127 links."""
        k = self.p2p6_next.get(key, 0)
        self.p2p6_next[key] = k + 1
        net = self.ctx.subnet(self.v6_links[key], self.p2p6_len, k)
        self.plan.prefixes.append(Prefix(str(net), f"{a_end} <-> {b_end} IPv6", "address"))
        return self.ctx.iface(net, 0), self.ctx.iface(net, 1)

    def v6_net(self, vrf: str, key: str, index: int):
        """The /64 of an IPv6 VRF's attachment or DMZ VLAN, or None when the VRF has no IPv6."""
        if self.v6_agg is None or vrf not in self.v6_vrfs:
            return None
        return self.ctx.subnet(self.v6_agg, self.v6_len, need(self.d, key, "FabricDesign") + index)

    def p2p(self, key: str, a_end: str, b_end: str) -> tuple[str, str]:
        """Next point-to-point subnet of the /24 key: (A end, B end) addresses."""
        k = self.p2p_next.get(key, 0)
        self.p2p_next[key] = k + 1
        net = self.ctx.subnet(self.nets[key], self.p2p_len, k)
        self.plan.prefixes.append(Prefix(str(net), f"{a_end} <-> {b_end}", "address"))
        return self.ctx.iface(net, 0), self.ctx.iface(net, 1)

    def one_pair(self, role: str):
        devs = self.pairs.get(role) or []
        if len(devs) != len(PAIR_MEMBERS):
            raise PlanError(f"{self.ctx.pod_name}: {role} needs exactly one pair, has {len(devs)} switches")
        return devs

    def standin_asn(self, n: int, what: str) -> int:
        asn = self.ctx.asn(self.ctx.pod_index, n)       #
        self.plan.asns.append(Asn(asn, f"{self.plan.site} {what}"))
        return asn

    def firewalls(self):
        """Cluster index i: port block i on each attach switch, ASN and OOB slots from i; each unit one link to each
        attach switch. A VRF's VLAN and /29 come from its attachment_index, so a
        regrouped or reordered cluster list moves no VLAN."""
        d, ctx, plan = self.d, self.ctx, self.plan
        role = need(d, "firewall_attach_role", "FabricDesign")
        attach = self.one_pair(role)
        pair = next(p.name for p in plan.pairs if p.role == role)
        sw_ports = need(d, "firewall_switch_ports", "FabricDesign")
        unit_ports = need(d, "firewall_unit_ports", "FabricDesign")
        hosts = need(d, "firewall_attachment_switch_hosts", "FabricDesign")
        peer_host = need(d, "firewall_attachment_peer_host", "FabricDesign")
        if len(unit_ports) != len(attach) or len(hosts) != len(attach):
            raise PlanError("firewall_unit_ports and firewall_attachment_switch_hosts need one entry per attach switch")
        if len({*hosts, peer_host}) != len(hosts) + 1:
            raise PlanError(f"firewall attachment hosts {hosts} and peer host {peer_host} must all differ")
        mgmt = need(d, "standin_mgmt_interface", "FabricDesign")
        if mgmt in unit_ports or len(set(unit_ports)) != len(unit_ports):
            raise PlanError(f"firewall_unit_ports {unit_ports} repeat or use the management port {mgmt} "
                            f"")
        block = need(d, "firewall_cluster_ports", "FabricDesign")
        asn_offset = need(d, "firewall_asn_offset", "FabricDesign")
        oob_first = need(d, "firewall_oob_slot_first", "FabricDesign")
        base = need(d, "firewall_attachment_vlan_base", "FabricDesign")
        plen = need(d, "firewall_attachment_prefix_length", "FabricDesign")
        vrf_index = {v["name"]: v.get("attachment_index") for v in ctx.vrf_rows}
        reserved_vlans = {need(t, "vlan_id", "FabricSegmentTemplate") for t in ctx.templates}
        first, last = need(d, "stretch_vlan_first", "FabricDesign"), need(d, "stretch_vlan_last", "FabricDesign")
        net24 = self.nets["firewall_attachment_subnet_index"]
        plan.prefixes.append(Prefix(str(net24), f"{plan.pod} firewall attachments", "prefix"))
        indexes = [need(c, "index", "firewall_clusters") for c in self.clusters]
        if len(set(indexes)) != len(indexes):
            raise PlanError(f"firewall cluster indexes repeat: {indexes}")
        grouped = [v for c in self.clusters for v in need(c, "vrfs", "firewall_clusters")]
        if len(set(grouped)) != len(grouped):
            raise PlanError("a VRF is in two firewall clusters; one VRF group per cluster")
        for c in sorted(self.clusters, key=lambda c: c["index"]):
            cname, ci, units = need(c, "name", "firewall_clusters"), c["index"], need(c, "units", "firewall_clusters")
            if units > min(block, len(string.ascii_uppercase)):
                raise PlanError(f"firewall cluster {cname}: {units} units, at most {block} ports per cluster block "
                                f"and {len(string.ascii_uppercase)} unit letters")
            ports = sw_ports[ci * block:(ci + 1) * block]
            if ci < 0 or len(ports) != block:
                raise PlanError(f"firewall cluster {cname}: index {ci} has no port block in firewall_switch_ports")
            for sw in attach:
                _check_ports(ports, self.models[sw.name], "firewall_switch_ports")
            asn = self.standin_asn(asn_offset + ci, f"firewall cluster {cname}")
            names = self.cluster_units.setdefault(cname, [])
            for u in range(units):
                name = f"{plan.pod}-{cname}{string.ascii_uppercase[u]}"
                self.add_standin(name, ROLE_FIREWALL, attach[0].rack, asn, asn_offset + ci, oob_first + ci * block + u)
                for m, sw in enumerate(attach):
                    self.link(name, unit_ports[m], sw.name, ports[u], IF_ROLE_PEERING)
                names.append(name)
            for vrf in c["vrfs"]:
                if vrf not in ctx.vrfs:
                    raise PlanError(f"firewall cluster {cname}: VRF {vrf} not in Infrahub")
                slot = vrf_index[vrf]
                if slot is None:
                    raise PlanError(f"FabricVRF {vrf}.attachment_index is missing in Infrahub")
                vlan = base + slot
                if not 0 < vlan <= self.vlan_max or first <= vlan <= last or vlan in reserved_vlans:
                    raise PlanError(f"attachment VLAN {vlan} outside 1..{self.vlan_max}, in the stretch range or a "
                                    f"pod segment VLAN")
                net = ctx.subnet(net24, plen, slot)
                net6 = self.v6_net(vrf, "v6_attachment_subnet_index_first", slot)
                for m, sw in enumerate(attach):
                    plan.interfaces.append(Interface(sw.name, f"{SVI_PREFIX}{vlan}", True, None, IF_USED,
                                                     f"{cname} {vrf}", ctx.iface(net, hosts[m]),
                                                     ctx.iface(net6, hosts[m]) if net6 else None))
                plan.prefixes.append(Prefix(str(net), f"{plan.pod} {vrf} firewall attachment", "address"))
                if net6:
                    plan.prefixes.append(Prefix(str(net6), f"{plan.pod} {vrf} firewall attachment IPv6", "address"))
                # named by pair and VRF (not cluster): a VRF moved to another cluster updates the same node
                #
                plan.attachments.append(Attachment(f"{pair} {vrf}", pair, vrf, vlan, str(net), tuple(names),
                                                   ctx.iface(net, peer_host), asn, str(net6) if net6 else None,
                                                   ctx.iface(net6, peer_host) if net6 else None))
        plan.attachments.sort(key=lambda a: a.vlan_id)
        self.units = {vrf: (tuple(self.cluster_units[c["name"]]), c["name"]) for c in self.clusters
                      for vrf in c["vrfs"]}

    def dmz(self):
        """The DMZ pair hangs L2-only off the cluster holding dmz_firewall_vrf: each unit one 100G link to each DMZ
        switch; DMZ VLAN k with its /24 and the cluster gateway address."""
        d, ctx, plan = self.d, self.ctx, self.plan
        switches = self.one_pair(ROLE_DMZ)
        pair = next(p.name for p in plan.pairs if p.role == ROLE_DMZ)
        vrf = need(d, "dmz_firewall_vrf", "FabricDesign")
        if vrf not in self.units:
            raise PlanError(f"dmz_firewall_vrf {vrf}: no firewall cluster holds it")
        units, cname = self.units[vrf]
        sw_ports = need(d, "dmz_switch_ports", "FabricDesign")
        unit_ports = need(d, "dmz_unit_ports", "FabricDesign")
        if len(unit_ports) != len(switches) or len(sw_ports) < len(units):
            raise PlanError("dmz_unit_ports need one entry per DMZ switch, dmz_switch_ports one per unit")
        used = {*need(d, "firewall_unit_ports", "FabricDesign"), need(d, "standin_mgmt_interface", "FabricDesign")}
        clash = set(unit_ports) & used
        if clash or len(set(unit_ports)) != len(unit_ports):
            raise PlanError(f"dmz_unit_ports {sorted(clash) or unit_ports} already face the firewall attach pair, "
                            f"are the management port or repeat")
        for sw in switches:
            _check_ports(sw_ports[:len(units)], self.models[sw.name], "dmz_switch_ports")
        for u, unit in enumerate(units):
            for m, sw in enumerate(switches):
                self.link(unit, unit_ports[m], sw.name, sw_ports[u], IF_ROLE_PEERING)
        base, count = need(d, "dmz_vlan_base", "FabricDesign"), need(d, "dmz_vlan_count", "FabricDesign")
        if count < 1:
            raise PlanError(f"dmz_vlan_count {count}: the DMZ pair needs at least one VLAN")
        first_index = need(d, "dmz_subnet_index_first", "FabricDesign")
        gw = need(d, "dmz_gateway_host", "FabricDesign")
        seg_len = need(d, "segment_prefix_length", "FabricDesign")
        taken = {need(t, "vlan_id", "FabricSegmentTemplate") for t in ctx.templates}
        taken |= {a.vlan_id for a in plan.attachments}
        first, last = need(d, "stretch_vlan_first", "FabricDesign"), need(d, "stretch_vlan_last", "FabricDesign")
        for k in range(count):
            vlan = base + k
            if not 0 < vlan <= self.vlan_max or first <= vlan <= last or vlan in taken:
                raise PlanError(f"DMZ VLAN {vlan} outside 1..{self.vlan_max}, in the stretch range, a pod segment "
                                f"VLAN or a firewall attachment VLAN")
            net = ctx.subnet(ctx.pod_block, seg_len, first_index + k)
            net6 = self.v6_net(vrf, "v6_dmz_subnet_index_first", k)      # DMZ reachable over IPv6
            plan.prefixes.append(Prefix(str(net), f"{plan.pod} DMZ VLAN {vlan}", "address"))
            if net6:
                plan.prefixes.append(Prefix(str(net6), f"{plan.pod} DMZ VLAN {vlan} IPv6", "address"))
            plan.l2vlans.append(L2Vlan(f"{pair} {vlan}", pair, vlan, str(net), units, ctx.iface(net, gw),
                                       str(net6) if net6 else None, ctx.iface(net6, gw) if net6 else None))

    def edge(self):
        """Border leaves to edge switches (full mesh), ISP routers to edge switches."""
        d, plan = self.d, self.plan
        borders, edges = self.one_pair(ROLE_BORDER_LEAF), self.one_pair(ROLE_EDGE)
        vrf = need(d, "edge_link_vrf", "FabricDesign")
        if vrf not in self.ctx.vrfs:
            raise PlanError(f"edge_link_vrf {vrf} not in Infrahub")
        per = need(d, "border_edge_links", "FabricDesign")
        bports, eports = need(d, "border_edge_ports", "FabricDesign"), need(d, "edge_border_ports", "FabricDesign")
        if len(bports) < len(edges) * per or len(eports) < len(borders) * per:
            raise PlanError("border_edge_ports or edge_border_ports too few")
        plan.prefixes.append(Prefix(str(self.nets["external_link_subnet_index"]), f"{plan.pod} external links",
                                    "prefix"))
        for bi, bl in enumerate(borders):
            _check_ports(bports, self.models[bl.name], "border_edge_ports")
            for ei, ed in enumerate(edges):
                _check_ports(eports, self.models[ed.name], "edge_border_ports")
                for j in range(per):
                    ep, bp = eports[bi * per + j], bports[ei * per + j]
                    a, b = self.p2p("external_link_subnet_index", f"{ed.name} {ep}", f"{bl.name} {bp}")
                    v6 = (None, None)
                    if self.v6_agg and vrf in self.v6_vrfs:
                        v6 = self.p2p6("border", f"{ed.name} {ep}", f"{bl.name} {bp}")
                    self.link(ed.name, ep, bl.name, bp, IF_ROLE_PEERING, a, b, v6)
        isps = need(d, "isp_routers_per_edge", "FabricDesign")
        per = need(d, "isp_links_per_edge_switch", "FabricDesign")
        eports, rports = need(d, "edge_isp_ports", "FabricDesign"), need(d, "isp_router_ports", "FabricDesign")
        if len(eports) < isps * per or len(rports) < len(edges) * per:
            raise PlanError("edge_isp_ports or isp_router_ports too few")
        asn_offset = need(d, "isp_asn_offset", "FabricDesign")         #
        oob_first = need(d, "isp_oob_slot_first", "FabricDesign")
        for i in range(isps):
            name = f"{plan.pod}-{SHORT[ROLE_ISP]}{i + 1}"
            asn = self.standin_asn(asn_offset + i, f"ISP router {i + 1}")
            self.add_standin(name, ROLE_ISP, edges[0].rack, asn, asn_offset + i, oob_first + i)
            for ei, ed in enumerate(edges):
                _check_ports(eports, self.models[ed.name], "edge_isp_ports")
                for j in range(per):
                    rp, ep = rports[ei * per + j], eports[i * per + j]
                    a, b = self.p2p("external_link_subnet_index", f"{name} {rp}", f"{ed.name} {ep}")
                    v6 = self.p2p6("isp", f"{name} {rp}", f"{ed.name} {ep}") if self.v6_agg else (None, None)
                    self.link(name, rp, ed.name, ep, IF_ROLE_UPSTREAM, a, b, v6)

    def dci(self) -> bool:
        """DCI member m to the other DC's member m on every dci_circuit_port. The run of the
        DC with the higher dc_index owns the links, their subnets and both ends' ports. Returns
        whether this run owns them (True also when the pod has no DCI pair)."""
        ctx, plan, d = self.ctx, self.plan, self.d
        mine = self.pairs.get(ROLE_DCI) or []
        if not mine:
            return True
        here = need(ctx.site, "name", "LocationSite")
        peers = []
        for s in ctx.sites:
            for p in s.get("pods") or []:
                pt = p.get("pod_type") or {}
                if need(s, "name", "LocationSite") != here and pt.get("pod_class") == POD_CLASS_BORDER:
                    peers.append((s, p))
        if len(peers) != 1:
            raise PlanError(f"{here}: DCI needs exactly one border pod in one other DC, found {len(peers)}")
        site, pod = peers[0]
        if need(site, "dc_index", "LocationSite") == ctx.dc_index:
            raise PlanError(f"{here} and {site['name']} share a dc_index")
        if need(site, "dc_index", "LocationSite") > ctx.dc_index:
            return False
        count = need(pod["pod_type"], "dci_pair_count", "FabricPodType") * len(PAIR_MEMBERS)
        if count != len(mine):
            raise PlanError(f"{here} has {len(mine)} DCI switches, {site['name']} has {count}")
        ports = need(d, "dci_circuit_ports", "FabricDesign")
        far_model = device_type(need(pod["pod_type"], "border_model", f"FabricPodType of {pod.get('name')}"),
                                f"{site['name']} border_model")
        _check_ports(ports, far_model, f"dci_circuit_ports on {site['name']}")
        plan.prefixes.append(Prefix(str(self.nets["dci_link_subnet_index"]), f"{plan.pod} DCI links", "prefix"))
        for m, dev in enumerate(mine):
            _check_ports(ports, self.models[dev.name], "dci_circuit_ports")
            far = f"{need(pod, 'name', 'FabricPod')}-{SHORT[ROLE_DCI]}{m + 1}"
            plan.far_sites[far] = site["name"]
            for port in ports:
                a, b = self.p2p("dci_link_subnet_index", f"{far} {port}", f"{dev.name} {port}")
                self.link(far, port, dev.name, port, IF_ROLE_DCI, a, b)        # A = the lower dc_index
        return True


def _segments(ctx: Ctx) -> tuple[list[Segment], list[Prefix]]:
    """Per-pod copy of every segment template."""
    d = ctx.design
    dc_stride = need(d, "l2_vni_dc_stride", "FabricDesign")
    pod_stride = need(d, "l2_vni_pod_stride", "FabricDesign")
    pod_max = need(d, "l2_vni_pod_index_max", "FabricDesign")
    first, last = need(d, "stretch_vlan_first", "FabricDesign"), need(d, "stretch_vlan_last", "FabricDesign")
    if not 0 < ctx.pod_index <= pod_max:
        raise PlanError(f"{ctx.pod_name}: pod_index outside the L2 VNI scheme (1..{pod_max})")
    if (pod_max + 1) * pod_stride > need(d, "stretch_vni_offset", "FabricDesign"):
        raise PlanError("pod VNIs would reach the stretch VNI range")
    reserved = {d["loopback0_subnet_index"], d["vtep_subnet_index"]}
    segments, prefixes = [], []
    seg_len = need(d, "segment_prefix_length", "FabricDesign")
    for t in sorted(ctx.templates, key=lambda t: need(t, "subnet_index", "FabricSegmentTemplate")):
        name = need(t, "name", "FabricSegmentTemplate")
        vlan = need(t, "vlan_id", name)
        if vlan >= pod_stride or first <= vlan <= last:
            raise PlanError(f"{name}: VLAN {vlan} outside the pod VNI scheme or inside the stretch range")
        if t["subnet_index"] in reserved:
            raise PlanError(f"{name}: subnet_index {t['subnet_index']} is a loopback /24")
        net = ctx.subnet(ctx.pod_block, seg_len, t["subnet_index"])
        vrf = need(need(t, "vrf", name), "name", f"{name}.vrf")
        segments.append(Segment(f"{ctx.pod_name}-{name}", name, vlan,
                                ctx.dc_index * dc_stride + ctx.pod_index * pod_stride + vlan, str(net), vrf))
        prefixes.append(Prefix(str(net), f"{ctx.pod_name} {name}", "address"))
    return segments, prefixes


def _stretched(ctx: Ctx) -> tuple[list[StretchedSegment], list[Prefix]]:
    """The approved stretched segments of this DC, planned by its border run (the DC's central part, one writer). Each spans at least two server or lab pods of this
    DC; VLAN in the reserved DC-wide range; L2 VNI = dc_index x l2_vni_dc_stride + stretch_vni_offset + VLAN;
    subnet = its /24 of the /18 at stretch_block_index (so at most one /24 per index of that /18). No L2 between DCs."""
    d = ctx.design
    site = need(ctx.site, "name", "LocationSite")
    mine = [a for a in ctx.stretch_approvals
            if need(need(a, "site", "FabricStretchApproval"), "name", "FabricStretchApproval.site") == site]
    if not mine:
        return [], []
    first, last = need(d, "stretch_vlan_first", "FabricDesign"), need(d, "stretch_vlan_last", "FabricDesign")
    dc_stride, offset = need(d, "l2_vni_dc_stride", "FabricDesign"), need(d, "stretch_vni_offset", "FabricDesign")
    if offset + last >= dc_stride:
        raise PlanError("stretched L2 VNIs would reach the next DC")
    seg_len = need(d, "segment_prefix_length", "FabricDesign")
    block = ctx.subnet(ctx.block, need(d, "pod_block_prefix_length", "FabricDesign"),
                       need(d, "stretch_block_index", "FabricDesign"))
    count = 1 << (seg_len - block.prefixlen)
    segments, vlans, indexes = [], {}, {}
    for a in sorted(mine, key=lambda a: need(a, "vlan_id", "FabricStretchApproval")):
        name = need(a, "name", "FabricStretchApproval")
        vlan, index = need(a, "vlan_id", name), a.get("subnet_index")
        if index is None:
            raise PlanError(f"{name}.subnet_index is missing in Infrahub")
        pods = [need(p, "name", f"{name}.pods") for p in need(a, "pods", name)]
        if len(set(pods)) < len(pods) or len(pods) <= 1:
            raise PlanError(f"{name}: a stretched segment spans at least two pods, got {pods}")
        for p in need(a, "pods", name):
            pod_site = need(need(p, "site", p["name"]), "name", f"{p['name']}.site")
            if pod_site != site:
                raise PlanError(f"{name}: pod {p['name']} is in {pod_site}, not {site}; no L2 between two DCs")
            if need(need(p, "pod_type", p["name"]), "pod_class", "FabricPodType") == POD_CLASS_BORDER:
                raise PlanError(f"{name}: pod {p['name']} is a border pod")
        if not first <= vlan <= last:
            raise PlanError(f"{name}: VLAN {vlan} outside the stretch range {first}..{last}")
        if not 0 <= index < count:
            raise PlanError(f"{name}: /24 index {index} outside the block {block} ({count} subnets)")
        if vlan in vlans:
            raise PlanError(f"{name}: VLAN {vlan} twice in {site} (also {vlans[vlan]})")
        if index in indexes:
            raise PlanError(f"{name}: /24 index {index} twice in {site} (also {indexes[index]})")
        vlans[vlan], indexes[index] = name, name
        net = ctx.subnet(block, seg_len, index)
        vrf = need(need(a, "vrf", name), "name", f"{name}.vrf")
        segments.append(StretchedSegment(name, vlan, ctx.dc_index * dc_stride + offset + vlan, str(net), vrf,
                                         tuple(sorted(pods))))
    prefixes = [Prefix(str(block), f"{site} stretched segments", "prefix")]
    prefixes += [Prefix(s.prefix, s.name, "address") for s in sorted(segments, key=lambda s: s.prefix)]
    return segments, prefixes


# ---------------------------------------------------------------- output

def to_json(plan: Plan) -> str:
    """Canonical text of a plan: same input, same bytes."""
    return json.dumps(asdict(plan), sort_keys=True, indent=1) + "\n"


def link_table(plan: Plan) -> list[tuple[str, ...]]:
    """Rows of the non-fabric links: A device, A port, A address, B device, B port, B address, role."""
    by_key = {(i.device, i.name): i for i in plan.interfaces}
    rows = []
    for lk in plan.links:
        a, b = by_key[(lk.a_device, lk.a_interface)], by_key[(lk.b_device, lk.b_interface)]
        if a.role != IF_ROLE_FABRIC:
            rows.append((lk.a_device, lk.a_interface, a.address or "-", lk.b_device, lk.b_interface, b.address or "-",
                         a.role))
    return rows


def l2vlan_table(plan: Plan) -> list[tuple[str, ...]]:
    """Rows of the L2-only VLANs: name, VLAN, subnet, gateway address, gateway units."""
    return [(v.name, str(v.vlan_id), v.prefix, v.gateway_address, " ".join(v.gateway_devices)) for v in plan.l2vlans]


def attachment_table(plan: Plan) -> list[tuple[str, ...]]:
    """Rows of the firewall attachments: name, VLAN, VRF, subnet, cluster address, cluster ASN."""
    return [(h.name, str(h.vlan_id), h.vrf, h.prefix, h.peer_address, str(h.peer_asn)) for h in plan.attachments]


def table(plan: Plan) -> list[tuple[str, ...]]:
    """Rows: device, role, model, rack, U, ASN, loopback, VTEP, uplinks (local -> peer:port)."""
    ups: dict[str, list[str]] = {}
    for lk in plan.links:
        ups.setdefault(lk.a_device, []).append(f"{lk.a_interface}->{lk.b_device}:{lk.b_interface}")
    return [(dv.name, dv.role, dv.model or "-", dv.rack, str(dv.position or "-"), str(dv.asn), dv.loopback0 or "-",
             dv.vtep or "-",
             " ".join(ups.get(dv.name, [])) or "-") for dv in plan.devices]
