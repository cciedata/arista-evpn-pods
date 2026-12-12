"""Border/service pod beyond the super-spines: firewall stand-ins and their VRF attachments, border-edge and edge-ISP
links, and the DCI links between the DCs. Both DCs generate from the same code; every rule is shown failing once on
a broken copy before its pass counts.

Rules (from the anchors, independent of generators/pod_plan.py):
  - counts: one firewall cluster attachment per (cluster, VRF) on the attach pair, 2 ISP routers per
    edge, 1.6 Tb/s per ISP router, 2 x 4 x 400G DCI per DC over 2 paths, one edge pair per DC;
  - one writer: across all runs, every port, cable, prefix and address is planned by exactly one run; the inter-DC
    DCI objects only by the higher dc_index run;
  - no reuse across DCs: addresses, ASNs inside the private range, VLANs per attach pair;
  - a rerun of all four pods changes and deletes nothing (fake SDK with tracking, tests/test_pod_site_shell.py).
"""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import ipaddress
import json
import types
from collections import Counter
from pathlib import Path

import pytest

from generators import pod_plan as P
from tests.test_pod_site_shell import FakeClient, Gen

ROOT = Path(__file__).resolve().parent.parent
RUN_ORDER = ("DC1-BORDER", "DC2-BORDER", "DC1-POD01", "DC2-POD01")     # border runs first
BORDERS = ("DC1-BORDER", "DC2-BORDER")


def data(pod: str) -> dict:
    return json.loads((ROOT / f"tests/fixtures/pod_site_{pod}.json").read_text(encoding="utf-8"))


def plans(source=data) -> dict[str, P.Plan]:
    return {pod: P.build(P.parse(source(pod))) for pod in RUN_ORDER}


def design() -> dict:
    return P.parse(data("DC1-BORDER"))["design"]


def speed(model: dict, port: str) -> int:
    return next(g["speed_gbps"] for g in model["port_groups"] if port in g["interfaces"])


# ---------------------------------------------------------------- validators

def check_counts(ps: dict[str, P.Plan]) -> list[str]:
    d = design()
    model = P.parse(data("DC1-BORDER"))["pod"]["pod_type"]["border_model"]
    errs = []
    for pod in BORDERS:
        plan = ps[pod]
        roles = Counter(dv.role for dv in plan.devices)
        if roles["edge"] != 2 or roles["isp_router"] != d["isp_routers_per_edge"] or roles["isp_router"] != 2:
            errs.append(f"{pod}: edge {roles['edge']}, ISP routers {roles['isp_router']}")
        want = sum(len(c["vrfs"]) for c in d["firewall_clusters"])
        if len(plan.attachments) != want:
            errs.append(f"{pod}: {len(plan.attachments)} firewall attachments, want {want}")
        by_key = {(i.device, i.name): i for i in plan.interfaces}
        for isp in (dv.name for dv in plan.devices if dv.role == "isp_router"):
            gbps = sum(speed(model, lk.b_interface) for lk in plan.links if lk.a_device == isp)
            if gbps != 1600:
                errs.append(f"{isp}: {gbps} Gb/s, want 1.6 Tb/s")
        for lk in plan.links:
            upstream = by_key[(lk.b_device, lk.b_interface)].role == "upstream"
            if upstream and not lk.b_device.endswith(("EDGE1", "EDGE2")):
                errs.append(f"{lk}: ISP link not on the edge pair")
    dci = [lk for lk in ps["DC2-BORDER"].links if "-DCI" in lk.a_device and "-DCI" in lk.b_device]
    paths = {(lk.a_device, lk.b_device) for lk in dci}
    gbps = sum(speed(model, lk.b_interface) for lk in dci)
    if gbps != 3200 or len(paths) != 2 or len({a for a, _b in paths}) != 2:
        errs.append(f"DCI {gbps} Gb/s over {sorted(paths)}")
    return errs


def check_one_writer(ps: dict[str, P.Plan]) -> list[str]:
    errs = []
    for what, keys in (("port", lambda p: [(i.device, i.name) for i in p.interfaces]),
                       ("cable", lambda p: [P.cable_name(lk) for lk in p.links]),
                       ("prefix", lambda p: [x.prefix for x in p.prefixes]),
                       ("address", lambda p: [i.address for i in p.interfaces if i.address]
                        + [i.address_v6 for i in p.interfaces if i.address_v6]
                        + [a.peer_address for a in p.attachments]
                        + [a.peer_address_v6 for a in p.attachments if a.peer_address_v6]
                        + [v.gateway_address_v6 for v in p.l2vlans if v.gateway_address_v6])):
        seen = Counter(k for p in ps.values() for k in keys(p))
        errs += [f"{what} {k} planned {n} times" for k, n in seen.items() if n > 1]
    for lk in ps["DC1-BORDER"].links:
        if lk.a_device.startswith("DC2") or lk.b_device.startswith("DC2"):
            errs.append(f"DC1 run plans {lk}")
    return errs


def check_no_reuse(ps: dict[str, P.Plan]) -> list[str]:
    d = design()
    errs = []
    owners: dict[int, str] = {}
    for pod, plan in ps.items():
        for a in {x.asn for x in plan.asns}:
            if a in owners:
                errs.append(f"ASN {a} in {owners[a]} and {pod}")
            owners[a] = pod
            if not d["asn_range_first"] <= a <= d["asn_range_last"]:
                errs.append(f"ASN {a} outside the range")
    for pod in BORDERS:
        plan, inp = ps[pod], P.parse(data(pod))
        block = ipaddress.ip_network(inp["pod"]["site"]["fabric_block"]["prefix"])
        central = ipaddress.ip_network(plan.allocation_block)
        for i in plan.interfaces:
            if i.address and i.role != "management" and ipaddress.ip_interface(i.address).ip not in central:
                errs.append(f"{pod} {i.device} {i.name} {i.address} outside {central}")
        if not central.subnet_of(block):
            errs.append(f"{central} outside {block}")
        vlans = Counter((a.pair, a.vlan_id) for a in plan.attachments)
        errs += [f"VLAN {k} twice" for k, n in vlans.items() if n > 1]
    return errs


def check_ipv6(ps: dict[str, P.Plan], source=None) -> list[str]:
    """IPv6 up to the DMZ only, from the design values (no VRF name in the check): both ends of
    every edge-ISP link, and of every border leaf-edge link when edge_link_vrf is an IPv6 VRF, carry the two
    addresses of one /127 (RFC 6164); no other link carries IPv6; attachments of IPv6 VRFs and DMZ VLANs of an IPv6
    DMZ VRF are /64s; every IPv6 value is inside its own DC's IPv6 aggregate."""
    source = source or data
    errs = []
    for pod in BORDERS:
        plan, inp = ps[pod], P.parse(source(pod))
        d = inp["design"]
        v6_vrfs = d["ipv6_vrfs"]
        aggs = [ipaddress.ip_network(a) for a in inp["pod"]["site"]["internet_aggregates"]]
        agg = next((a for a in aggs if a.version == 6), None)
        role = {dv.name: dv.role for dv in plan.devices}
        by_key = {(i.device, i.name): i for i in plan.interfaces}
        for lk in plan.links:
            a, b = by_key[(lk.a_device, lk.a_interface)], by_key[(lk.b_device, lk.b_interface)]
            ends = {role.get(lk.a_device), role.get(lk.b_device)}
            want = bool(v6_vrfs) and (ends == {"isp_router", "edge"} or
                                      (ends == {"edge", "border_leaf"} and d["edge_link_vrf"] in v6_vrfs))
            if not want:
                errs += [f"{e.device} {e.name}: IPv6 on a link without IPv6" for e in (a, b) if e.address_v6]
                continue
            if not (a.address_v6 and b.address_v6):
                errs.append(f"{P.cable_name(lk)}: an end without IPv6")
                continue
            ia, ib = ipaddress.ip_interface(a.address_v6), ipaddress.ip_interface(b.address_v6)
            if ia.network != ib.network or ia.ip == ib.ip or ia.network.prefixlen != ia.max_prefixlen - 1:
                errs.append(f"{P.cable_name(lk)}: {ia} / {ib} not the two ends of one /127")
        values = [i.address_v6 for i in plan.interfaces if i.address_v6]
        for att in plan.attachments:
            if bool(att.prefix_v6) != (att.vrf in v6_vrfs):
                errs.append(f"{att.name}: IPv6 {att.prefix_v6}")
            values += [x for x in (att.prefix_v6, att.peer_address_v6) if x]
        dmz_v6 = d["dmz_firewall_vrf"] in v6_vrfs
        for v in plan.l2vlans:
            if dmz_v6 != bool(v.prefix_v6) or (v.prefix_v6 and ipaddress.ip_network(v.prefix_v6).prefixlen != 64):
                errs.append(f"{v.name}: IPv6 {v.prefix_v6}")
            values += [x for x in (v.prefix_v6, v.gateway_address_v6) if x]
        errs += [f"{pod}: {x} outside {agg}" for x in values
                 if agg is None or ipaddress.ip_interface(x).network.network_address not in agg]
    return errs


RULES = [check_counts, check_one_writer, check_no_reuse, check_ipv6]


def _break_counts(ps):
    p = ps["DC1-BORDER"]
    p.devices[:] = [dv for dv in p.devices if dv.name != "DC1-BORDER-ISP2"]


def _break_writer(ps):
    p = ps["DC1-BORDER"]
    p.interfaces.append(P.Interface("DC1-BORDER-DCI1", "Ethernet33/1", False, None, "free", ""))


def _break_reuse(ps):
    p = ps["DC2-BORDER"]
    p.asns.append(P.Asn(ps["DC1-BORDER"].asns[-1].asn, "copy"))


def _break_ipv6(ps):
    p = ps["DC2-BORDER"]
    p.attachments[0] = dataclasses.replace(p.attachments[0], prefix_v6="2001:db8:2:100::/64")     # a tenant VRF


def _set_v6(plan, pred, value):
    i = next(i for i, x in enumerate(plan.interfaces) if pred(x))
    plan.interfaces[i] = dataclasses.replace(plan.interfaces[i], address_v6=value(plan.interfaces[i]))


V6_MUTATIONS = {
    "fabric link": lambda ps: _set_v6(ps["DC2-BORDER"], lambda x: x.role == "fabric", lambda x: "2001:db8:2:9::/127"),
    "DCI link": lambda ps: _set_v6(ps["DC2-BORDER"], lambda x: x.role == "dci_circuit",
                                   lambda x: "2001:db8:2:9::/127"),
    "other DC": lambda ps: _set_v6(ps["DC2-BORDER"], lambda x: x.role == "upstream" and x.address_v6,
                                   lambda x: x.address_v6.replace("2001:db8:2:", "2001:db8:1:")),
    "broken pair": lambda ps: _set_v6(ps["DC2-BORDER"], lambda x: x.role == "upstream" and x.address_v6,
                                      lambda x: x.address_v6.replace("/127", "/126")),
    "same address": lambda ps: _set_v6(ps["DC1-BORDER"], lambda x: x.device.endswith("EDGE1") and x.role == "upstream",
                                       lambda x: x.address_v6.replace("::1/127", "::/127")),
    "end missing": lambda ps: _set_v6(ps["DC1-BORDER"], lambda x: x.role == "peering" and x.address_v6,
                                      lambda x: None),
}


@pytest.mark.parametrize("name", V6_MUTATIONS)
def test_check_ipv6_mutations(name):
    ps = plans()
    bad = copy.deepcopy(ps)
    V6_MUTATIONS[name](bad)
    assert check_ipv6(bad), f"check_ipv6 missed: {name}"


def _variant(mutate):
    def source(pod):
        d = data(pod)
        mutate(d["FabricDesign"]["edges"][0]["node"])
        return d
    return source


@pytest.mark.parametrize("name, mutate, links_v6", [
    ("edge_link_vrf outside ipv6_vrfs", lambda n: n["edge_link_vrf"].update(value="PROD"), 8),
    ("no IPv6 VRF", lambda n: n["ipv6_vrfs"].update(value=[]), 0)])
def test_check_ipv6_design_variants(name, mutate, links_v6):
    """Only the edge-ISP links keep IPv6 when edge_link_vrf has none; nothing has IPv6 without an IPv6 VRF, and the
    DMZ VLANs are then not flagged."""
    source = _variant(mutate)
    ps = plans(source)
    assert check_ipv6(ps, source) == []
    plan = ps["DC1-BORDER"]
    by_key = {(i.device, i.name): i for i in plan.interfaces}
    assert sum(1 for lk in plan.links if by_key[(lk.a_device, lk.a_interface)].address_v6) == links_v6
    assert all(v.prefix_v6 is None for v in plan.l2vlans) == (links_v6 == 0)
    assert check_ipv6(plans(), source), "negative control: the default plan has IPv6 the variant does not want"


def test_isp_ipv6_stable_when_border_edge_links_change():
    """ISP links have their own /64: fewer border-edge links move no ISP address."""
    def isp_v6(plan):
        return {(i.device, i.name): i.address_v6 for i in plan.interfaces if i.role == "upstream"}
    before = isp_v6(plans()["DC1-BORDER"])
    after = isp_v6(plans(_variant(lambda n: n["border_edge_links"].update(value=1)))["DC1-BORDER"])
    assert before == after and all(before.values())


def test_aggregates_written_by_the_border_run_only():
    """Both internet aggregates (IPv4 and IPv6) are IpamPrefixes of their DC's border run, and of no other run."""
    ps = plans()
    for pod, plan in ps.items():
        aggs = P.parse(data(pod))["pod"]["site"]["internet_aggregates"]
        got = {x.prefix for x in plan.prefixes} & set(aggs)
        assert got == (set(aggs) if pod.endswith("BORDER") else set()), pod


MUTATIONS = {"check_counts": _break_counts, "check_one_writer": _break_writer, "check_no_reuse": _break_reuse,
             "check_ipv6": _break_ipv6}


@pytest.mark.parametrize("rule", RULES, ids=lambda r: r.__name__)
def test_rule_passes_and_fails_on_mutation(rule):
    ps = plans()
    bad = copy.deepcopy(ps)
    MUTATIONS[rule.__name__](bad)
    assert rule(bad), f"{rule.__name__} did not catch the mutation"
    assert rule(ps) == []


def test_dc1_run_leaves_its_dci_circuit_ports_to_dc2():
    d = design()
    dc1 = {(i.device, i.name): i for i in plans()["DC1-BORDER"].interfaces}
    dc2 = {(i.device, i.name): i for i in plans()["DC2-BORDER"].interfaces}
    for m in (1, 2):
        for port in d["dci_circuit_ports"]:
            assert (f"DC1-BORDER-DCI{m}", port) not in dc1
            far = dc2[(f"DC1-BORDER-DCI{m}", port)]
            assert far.role == "dci_circuit" and far.description == f"DC2-BORDER-DCI{m} {port}"
    assert ipaddress.ip_interface(far.address).ip in ipaddress.ip_network("10.96.0.0/18")   # DC2 owns the /31s


def test_attachment_addresses():
    plan = plans()["DC1-BORDER"]
    a = plan.attachments[0]
    svis = {(i.device, i.name): i.address for i in plan.interfaces if i.name == f"Vlan{a.vlan_id}"}
    assert svis == {("DC1-BORDER-SL1", "Vlan3800"): "10.64.61.1/29", ("DC1-BORDER-SL2", "Vlan3800"): "10.64.61.2/29"}
    assert (a.vrf, a.peer_address, a.peer_devices) == ("PROD", "10.64.61.3/29", ("DC1-BORDER-FW1A", "DC1-BORDER-FW1B"))


# ---------------------------------------------------------------- refusals (PlanError on broken inputs)

def _design(d):
    return d["FabricDesign"]["edges"][0]["node"]


def _bad_vrf(d):
    _design(d)["firewall_clusters"]["value"][0]["vrfs"].append("NOPE")


def _bad_vlan(d):
    _design(d)["firewall_attachment_vlan_base"]["value"] = _design(d)["stretch_vlan_first"]["value"]


def _bad_index(d):
    _design(d)["dci_link_subnet_index"]["value"] = _design(d)["loopback0_subnet_index"]["value"]


def _bad_p2p(d):
    _design(d)["p2p_link_prefix_length"]["value"] -= 1


def _bad_peer(d):
    for s in d["LocationSite"]["edges"]:
        for p in s["node"]["pods"]["edges"]:
            if p["node"]["pod_type"]["node"]["pod_class"]["value"] == "border":
                p["node"]["pod_type"]["node"]["dci_pair_count"]["value"] = 2


def _no_peer(d):
    d["LocationSite"]["edges"] = [s for s in d["LocationSite"]["edges"] if s["node"]["name"]["value"] == "DC2"]


def _missing(d):
    _design(d)["isp_routers_per_edge"]["value"] = None


def _same_hosts(d):
    _design(d)["firewall_attachment_peer_host"]["value"] = _design(d)["firewall_attachment_switch_hosts"]["value"][0]


def _vlan_max(d):
    _design(d)["firewall_attachment_vlan_base"]["value"] = _design(d)["vlan_id_max"]["value"] - 1


def _too_many_units(d):
    _design(d)["firewall_cluster_ports"]["value"] = 27
    _design(d)["firewall_clusters"]["value"][0]["units"] = 27


def _far_model(d):
    for s in d["LocationSite"]["edges"]:
        if s["node"]["name"]["value"] == "DC1":
            for p in s["node"]["pods"]["edges"]:
                model = p["node"]["pod_type"]["node"]["border_model"]["node"]
                if model:
                    groups = model["port_groups"]["value"]
                    groups[-1]["interfaces"] = groups[-1]["interfaces"][:-1]
                    model["front_panel_port_count"]["value"] -= 1


def _vrf_twice(d):
    c = _design(d)["firewall_clusters"]["value"]
    c.append({"name": "FW9", "index": 9, "units": 2, "vrfs": [c[0]["vrfs"][0]]})


def _index_twice(d):
    c = _design(d)["firewall_clusters"]["value"]
    c.append({"name": "FW9", "index": c[0]["index"], "units": 2, "vrfs": []})


def _no_block(d):
    _design(d)["firewall_clusters"]["value"][0]["index"] = 7


def _isp_slot(d):
    _design(d)["isp_oob_slot_first"]["value"] = 1


def _dmz_vrf(d):
    _design(d)["dmz_firewall_vrf"]["value"] = "NOPE"


def _dmz_vlan(d):
    _design(d)["dmz_vlan_base"]["value"] = _design(d)["firewall_attachment_vlan_base"]["value"]


def _dmz_index(d):
    _design(d)["dmz_subnet_index_first"]["value"] = _design(d)["external_link_subnet_index"]["value"] - 1


def _dmz_count(d):
    _design(d)["dmz_vlan_count"]["value"] = 0


def _dmz_mgmt(d):
    _design(d)["dmz_unit_ports"]["value"] = [_design(d)["standin_mgmt_interface"]["value"], "eth4"]


def _fw_mgmt(d):
    _design(d)["firewall_unit_ports"]["value"] = ["eth1", _design(d)["standin_mgmt_interface"]["value"]]


def _dmz_tail(d):
    """Only the last of the 8 DMZ /24s hits the DCI /24 (52..59): the whole range is checked."""
    _design(d)["dmz_subnet_index_first"]["value"] = (_design(d)["dci_link_subnet_index"]["value"]
                                                     - _design(d)["dmz_vlan_count"]["value"] + 1)


def _v6_tenant(d):
    _design(d)["ipv6_vrfs"]["value"] = ["TRANSIT", "PROD"]


def _v6_two(d):
    _site(d)["internet_aggregates"]["value"].append("2001:db8:9::/48")


def _v6_none(d):
    _site(d)["internet_aggregates"]["value"] = [a for a in _site(d)["internet_aggregates"]["value"] if ":" not in a]


def _v6_p2p(d):
    _design(d)["p2p_link_v6_prefix_length"]["value"] = 64


def _v6_clash(d):
    _design(d)["v6_dmz_subnet_index_first"]["value"] = _design(d)["v6_link_subnet_index"]["value"]


def _v6_missing(d):
    _design(d)["ipv6_vrfs"]["value"] = None


def _site(d):
    return d["FabricPod"]["edges"][0]["node"]["site"]["node"]


def _dmz_ports(d):
    _design(d)["dmz_unit_ports"]["value"] = _design(d)["firewall_unit_ports"]["value"]


@pytest.mark.parametrize("mutate, match", [
    (_bad_vrf, "not in Infrahub"), (_bad_vlan, "stretch range"), (_bad_index, "indexes clash"),
    (_bad_p2p, "point-to-point"), (_bad_peer, "DCI switches"), (_no_peer, "exactly one border pod"),
    (_missing, "isp_routers_per_edge is missing"), (_same_hosts, "must all differ"), (_vlan_max, "outside 1"),
    (_too_many_units, "unit letters"), (_far_model, "dci_circuit_ports on DC1"), (_vrf_twice, "two firewall clusters"),
    (_index_twice, "indexes repeat"), (_no_block, "no port block"), (_isp_slot, "OOB slot"),
    (_dmz_vrf, "no firewall cluster holds it"), (_dmz_vlan, "DMZ VLAN"), (_dmz_index, "indexes clash"),
    (_dmz_ports, "already face"), (_dmz_count, "at least one VLAN"), (_dmz_tail, "indexes clash"),
    (_v6_tenant, "tenant VRFs stay IPv4"), (_v6_two, "exactly one IPv6"), (_v6_none, "exactly one IPv6"),
    (_v6_p2p, "RFC 6164"), (_v6_clash, "IPv6 /64 indexes clash"), (_v6_missing, "ipv6_vrfs is missing"),
    (_dmz_mgmt, "management port"),
    (_fw_mgmt, "management port")],
    ids=lambda x: getattr(x, "__name__", ""))
def test_refusals(mutate, match):
    d = data("DC2-BORDER")
    P.build(P.parse(d))
    mutate(d)
    with pytest.raises(P.PlanError, match=match):
        P.build(P.parse(d))


# ---------------------------------------------------------------- generator shell, both DCs

class TwoWriters(Gen):
    """Broken: the DC1 run also writes its DCI circuit ports (free), which the DC2 run writes as DCI links."""

    async def generate(self, d):
        await super().generate(d)
        plan = P.build(P.parse(d))
        if plan.pod != "DC1-BORDER":
            return
        device = await self.client.get(kind="DcimDevice", name__value="DC1-BORDER-DCI1")
        for port in P.parse(d)["design"]["dci_circuit_ports"]:
            await self.upsert("InterfacePhysical", {"name": port, "device": device.id, "description": "",
                                                    "status": "free", "role": None})


def rerun_problems(cls) -> list[str]:
    c = FakeClient()
    for pod in RUN_ORDER:
        c.run(cls, pod)
    first = c.changes
    for pod in RUN_ORDER:
        c.run(cls, pod)
    problems = [f"deleted {n['kind']} {n['data'].get('name')}" for _i, n in c.deleted]
    if c.changes != first:
        problems.append(f"{c.changes - first} changes on the rerun")
    return problems


def test_rerun_both_dcs_changes_nothing():
    assert rerun_problems(TwoWriters), "negative control: two writers were not seen"
    assert rerun_problems(Gen) == []


def test_objects_written_both_dcs():
    c = FakeClient()
    for pod in RUN_ORDER:
        c.run(Gen, pod)
    ps = plans()
    cables = c.of_kind("DcimCable")
    assert len(cables) == sum(len(p.links) for p in ps.values())
    dci = [k for k, v in cables.items() if v["pod"] == "FabricPod:DC2-BORDER" and "DC1-BORDER-DCI" in k[0]]
    assert len(dci) == 8
    atts = c.of_kind("FabricAttachment")
    assert len(atts) == 2 * 5
    a = atts[("DC2-BORDER-ESI-SL1-SL2 TRANSIT",)]
    assert c.nodes[a["peer_address"]]["data"]["address"] == "10.96.61.35/29"
    assert c.nodes[a["peer_asn"]]["data"]["asn"] == 4_202_000_504 and a["vrf"] == "FabricVRF:TRANSIT"
    vlans = c.of_kind("FabricL2Vlan")
    assert len(vlans) == 2 * 8      # 8 DMZ VLANs per DC
    v = vlans[("DC1-BORDER-ESI-DMZ1-DMZ2 3900",)]
    assert c.nodes[v["gateway_address"]]["data"]["address"] == "10.64.48.1/24"
    assert [c.nodes[i]["data"]["name"] for i in v["gateway_devices"]] == ["DC1-BORDER-FW5A", "DC1-BORDER-FW5B"]
    devices = c.of_kind("DcimDevice")
    fw = devices[("DC1-BORDER-FW1A",)]
    assert fw["role"] == "firewall" and "device_type" not in fw and "position" not in fw


class LateFarLookup(Gen):
    """Broken: far-end devices are not resolved before the first write (the old order)."""

    async def far_devices(self, plan):
        return {}


def test_dc2_border_before_dc1_stops_before_any_write():
    c = FakeClient()
    with pytest.raises((ValueError, KeyError)):
        c.run(LateFarLookup, "DC2-BORDER")
    assert c.changes > 0, "negative control: the late lookup wrote nothing"
    c = FakeClient()
    nodes = dict(c.nodes)
    with pytest.raises(ValueError, match="run the border pod of DC1 first"):
        c.run(Gen, "DC2-BORDER")
    assert c.changes == 0 and c.nodes == nodes


# ---------------------------------------------------------------- regrouping the firewall clusters

def _clusters(d, clusters):
    _design(d)["firewall_clusters"]["value"] = clusters
    _design(d)["generator_removal_allowed_pods"]["value"] = ["DC1-BORDER"]     # an intended regroup
    return d


REGROUPED = [{"name": "FW0", "index": 1, "units": 2, "vrfs": ["REPLICATION"]},          # new cluster listed first
             {"name": "FW1", "index": 0, "units": 2, "vrfs": ["TRANSIT", "PROD", "CITRIX"]}]   # DEV dropped, reordered


def vlan_moves(old: P.Plan, new: P.Plan) -> list[str]:
    """A VRF on both plans keeps its VLAN and subnet."""
    before = {a.vrf: (a.vlan_id, a.prefix) for a in old.attachments}
    return [f"{a.vrf} {before[a.vrf]} -> {(a.vlan_id, a.prefix)}" for a in new.attachments
            if a.vrf in before and before[a.vrf] != (a.vlan_id, a.prefix)]


def test_vlan_moves_negative_control():
    plan = P.build(P.parse(data("DC1-BORDER")))
    bad = copy.deepcopy(plan)
    bad.attachments[0] = dataclasses.replace(bad.attachments[0], vlan_id=bad.attachments[1].vlan_id)
    assert vlan_moves(plan, bad)


def test_fake_client_enforces_attachment_uniqueness():
    c = FakeClient()
    c.run(Gen, "DC1-BORDER")
    a = next(iter(c.of_kind("FabricAttachment").values()))
    with pytest.raises(ValueError, match="uniqueness"):
        asyncio.run(Gen.upsert(types.SimpleNamespace(client=c), "FabricAttachment",
                               {**a, "name": "a second attachment"}))


def test_regrouped_clusters_keep_vlans_and_rerun_cleanly():
    old = P.build(P.parse(data("DC1-BORDER")))
    regrouped = _clusters(data("DC1-BORDER"), REGROUPED)
    new = P.build(P.parse(regrouped))
    assert vlan_moves(old, new) == []
    assert {a.vrf for a in new.attachments} == {"REPLICATION", "TRANSIT", "PROD", "CITRIX"}
    c = FakeClient()
    c.run(Gen, "DC1-BORDER")
    c.run(Gen, "DC1-BORDER", regrouped)             # no uniqueness clash mid-run
    atts = {v["vrf"]: v for v in c.of_kind("FabricAttachment").values()}
    assert sorted(atts) == ["FabricVRF:CITRIX", "FabricVRF:PROD", "FabricVRF:REPLICATION", "FabricVRF:TRANSIT"]
    changes = c.changes
    c.run(Gen, "DC1-BORDER", regrouped)
    assert c.changes == changes and not [n for n in c.deleted if n[1]["kind"] == "FabricAttachment"
                                         and n[1]["data"]["vrf"] != "FabricVRF:DEV"]


def test_adding_a_cluster_renumbers_nothing_else():
    clusters = _design(data("DC1-BORDER"))["firewall_clusters"]["value"]
    fewer = [c for c in clusters if c["vrfs"] != ["DEV"]]
    old = P.build(P.parse(_clusters(data("DC1-BORDER"), fewer)))
    new = P.build(P.parse(_clusters(data("DC1-BORDER"), [clusters[1]] + fewer)))      # DEV cluster back, listed first
    before = {dv.name: (dv.asn, dv.oob) for dv in old.devices}
    after = {dv.name: (dv.asn, dv.oob) for dv in new.devices}
    assert {n: v for n, v in after.items() if n in before and before[n] != v} == {}
    assert set(after) - set(before) == {"DC1-BORDER-FW2A", "DC1-BORDER-FW2B"}
    assert vlan_moves(old, new) == []
    old_links = {P.cable_name(lk) for lk in old.links}
    assert old_links <= {P.cable_name(lk) for lk in new.links}      # no existing cable moves


# ---------------------------------------------------------------- plan-level refusals added in review

def test_iface_hosts():
    net29, net31 = ipaddress.ip_network("10.0.0.8/29"), ipaddress.ip_network("10.0.0.0/31")
    assert P.Ctx.iface(net31, 0) == "10.0.0.0/31" and P.Ctx.iface(net31, 1) == "10.0.0.1/31"
    assert P.Ctx.iface(net29, 1) == "10.0.0.9/29"
    for host in (0, 7, 8):
        with pytest.raises(P.PlanError, match="no host"):
            P.Ctx.iface(net29, host)


# ------------------------------------------------------------ DMZ pair L2-only off a firewall cluster

def check_dmz(plan: P.Plan, d: dict | None = None) -> list[str]:
    """Every DMZ switch has one link to each unit of the cluster holding dmz_firewall_vrf, nothing else; every
    DMZ VLAN is on the DMZ pair with its gateway on those units."""
    d = d or design()
    cluster = next(c for c in d["firewall_clusters"] if d["dmz_firewall_vrf"] in c["vrfs"])
    units = {f"{plan.pod}-{cluster['name']}{chr(65 + u)}" for u in range(cluster["units"])}
    dmz = {dv.name for dv in plan.devices if dv.role == "dmz"}
    errs = []
    peers = Counter((lk.a_device, lk.b_device) for lk in plan.links if lk.b_device in dmz or lk.a_device in dmz)
    want = Counter({(u, s): 1 for u in units for s in dmz})
    if peers != want:
        errs.append(f"DMZ links {dict(peers)} != {dict(want)}")
    pair = {p.name for p in plan.pairs if p.role == "dmz"}
    for v in plan.l2vlans:
        if v.pair not in pair or set(v.gateway_devices) != units or \
                ipaddress.ip_interface(v.gateway_address).network != ipaddress.ip_network(v.prefix):
            errs.append(f"{v.name}: pair, gateway or subnet wrong")
    if len(plan.l2vlans) != d["dmz_vlan_count"]:
        errs.append(f"{len(plan.l2vlans)} DMZ VLANs")
    return errs


@pytest.mark.parametrize("pod", BORDERS)
def test_dmz_hangs_off_its_cluster(pod):
    plan = plans()[pod]
    bad = copy.deepcopy(plan)
    i = next(i for i, lk in enumerate(bad.links) if lk.b_device.endswith("DMZ1"))
    bad.links[i] = dataclasses.replace(bad.links[i], a_device=f"{pod}-FW1A")
    assert check_dmz(bad), "negative control: a DMZ link to the wrong cluster was not seen"
    assert check_dmz(plan) == []


def test_fake_client_enforces_l2vlan_uniqueness():
    c = FakeClient()
    c.run(Gen, "DC1-BORDER")
    v = next(iter(c.of_kind("FabricL2Vlan").values()))
    with pytest.raises(ValueError, match="uniqueness"):
        asyncio.run(Gen.upsert(types.SimpleNamespace(client=c), "FabricL2Vlan", {**v, "name": "a second VLAN"}))


def test_fake_client_refuses_a_second_cable_on_an_interface():
    c = FakeClient()
    c.run(Gen, "DC1-BORDER")
    cable = next(iter(c.of_kind("DcimCable").values()))
    with pytest.raises(ValueError, match="already cabled"):
        asyncio.run(Gen.upsert(types.SimpleNamespace(client=c), "DcimCable", {**cable, "name": "a second cable"}))


def test_dmz_cluster_move_recables_in_one_run():
    """TRANSIT (the DMZ cluster) moves FW5 -> FW1 and a new cluster takes an old cluster's port block: the run must
    not put a second cable on a port still cabled from the previous run."""
    c = FakeClient()
    c.run(Gen, "DC1-BORDER")
    regrouped = _clusters(data("DC1-BORDER"), REGROUPED)
    c.run(Gen, "DC1-BORDER", regrouped)
    plan = P.build(P.parse(regrouped))
    assert set(c.of_kind("DcimCable")) == {(P.cable_name(lk),) for lk in plan.links}
    assert check_dmz(plan, P.parse(regrouped)["design"]) == []
    changes = c.changes
    c.run(Gen, "DC1-BORDER", regrouped)
    assert c.changes == changes


def test_ipv6_objects_written():
    """Both cable ends of an ISP link carry an IPv4 and an IPv6 address; TRANSIT attachment and DMZ VLANs carry
    their IPv6 prefix and address."""
    c = FakeClient()
    for pod in RUN_ORDER:
        c.run(Gen, pod)
    ports = c.of_kind("InterfacePhysical")
    for end in (("DC1-BORDER-ISP1", "eth1"), ("DC1-BORDER-EDGE1", "Ethernet29/1")):
        got = sorted(c.nodes[i]["data"]["address"] for i in ports[end]["ip_addresses"])
        assert got == sorted(["10.64.60.16/31", "2001:db8:1:1::/127"] if end[0].endswith("ISP1")
                             else ["10.64.60.17/31", "2001:db8:1:1::1/127"])
    atts = c.of_kind("FabricAttachment")
    t = atts[("DC1-BORDER-ESI-SL1-SL2 TRANSIT",)]
    assert c.nodes[t["peer_address_v6"]]["data"]["address"] == "2001:db8:1:104::3/64"
    assert "prefix_v6" not in atts[("DC1-BORDER-ESI-SL1-SL2 PROD",)]
    svi = c.of_kind("InterfaceVirtual")[("DC1-BORDER-SL1", "Vlan3804")]
    assert sorted(c.nodes[i]["data"]["address"] for i in svi["ip_addresses"]) == ["10.64.61.33/29",
                                                                                  "2001:db8:1:104::1/64"]
    v = c.of_kind("FabricL2Vlan")[("DC2-BORDER-ESI-DMZ1-DMZ2 3907",)]
    assert c.nodes[v["gateway_address_v6"]]["data"]["address"] == "2001:db8:2:207::1/64"
