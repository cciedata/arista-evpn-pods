"""Pod plan rules, each with a negative control: the rule is first shown failing on a mutated plan or source.

Rules are checked by validators written here from the decision texts, independent of generators/pod_plan.py.
"""
from __future__ import annotations

import copy
import dataclasses
import ipaddress
import json
import re
import tokenize
from collections import Counter
from pathlib import Path

import pytest

from generators import pod_plan as P
from scripts import build_pod_fixture

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests/fixtures"
PODS = ("DC1-BORDER", "DC1-POD01", "DC2-BORDER", "DC2-POD01")
STANDINS = {"firewall", "isp_router"}       # no model, no loopback
LINK_ROLES = {"fabric", "peering", "upstream", "dci_circuit"}       #


def data(pod: str) -> dict:
    return json.loads((FIX / f"pod_site_{pod}.json").read_text(encoding="utf-8"))


def plan_of(d: dict) -> P.Plan:
    return P.build(P.parse(d))


def inputs(d: dict) -> dict:
    return P.parse(d)


# ---------------------------------------------------------------- validators (from the decision texts)

def check_counts(plan, inp) -> list[str]:
    pt, design = inp["pod"]["pod_type"], inp["design"]
    want = Counter()
    if pt["pod_class"] == "border":
        want["super_spine"] = design["super_spine_planes"] * design["super_spine_boxes_per_plane"]
    if pt.get("pod_spine_count"):
        want["pod_spine"] = pt["pod_spine_count"]
    for role in pt["pair_role_order"]:
        want[role] = 2 * pt[P.PAIR_COUNT_FIELD[role]]
    if pt["pod_class"] == "border":       #
        want["firewall"] = sum(c["units"] for c in design["firewall_clusters"])
        want["isp_router"] = design["isp_routers_per_edge"]
    got = Counter(dv.role for dv in plan.devices)
    return [f"{r}: {got[r]} != {want[r]}" for r in set(want) | set(got) if got[r] != want[r]]


def check_asns(plan, inp) -> list[str]:
    """ASN = first + dc x dc_stride + pod x pod_stride + n; spines n 0; pair switch n = its number; one ASN per pair
    switch (ESI partners never share)."""
    d, pod = inp["design"], inp["pod"]
    base = d["asn_range_first"] + pod["site"]["dc_index"] * d["asn_dc_stride"] + pod["pod_index"] * d["asn_pod_stride"]
    errs = []
    for dv in plan.devices:
        n = 0 if dv.role in ("super_spine", "pod_spine") else dv.n
        if dv.asn != base + n or not d["asn_range_first"] <= dv.asn <= d["asn_range_last"]:
            errs.append(f"{dv.name} ASN {dv.asn} != {base + n}")
    leaf_asns = [dv.asn for dv in plan.devices if dv.pair]
    if len(set(leaf_asns)) != len(leaf_asns):
        errs.append("two pair switches share an ASN")
    for role in ("super_spine", "pod_spine"):
        if len({dv.asn for dv in plan.devices if dv.role == role}) > 1:
            errs.append(f"{role}s do not share one ASN")
    return errs


def check_vnis(plan, inp) -> list[str]:
    d, pod = inp["design"], inp["pod"]
    errs = []
    for s in plan.segments:
        want = pod["site"]["dc_index"] * d["l2_vni_dc_stride"] + pod["pod_index"] * d["l2_vni_pod_stride"] + s.vlan_id
        if s.l2_vni != want or s.l2_vni >= 2 ** 24 or d["stretch_vlan_first"] <= s.vlan_id <= d["stretch_vlan_last"]:
            errs.append(f"{s.name} VNI {s.l2_vni} != {want}")
    if len({s.l2_vni for s in plan.segments}) != len(plan.segments):
        errs.append("VNI used twice")
    return errs


def check_addresses(plan, inp) -> list[str]:
    """/18 at the pod index (central index for the border pod); loopbacks in /24 62, VTEPs in /24 63, segments at
    their template's subnet index; no address or prefix twice."""
    d, pod = inp["design"], inp["pod"]
    block = ipaddress.ip_network(pod["site"]["fabric_block"]["prefix"])
    index = d["central_block_index"] if pod["pod_type"]["pod_class"] == "border" else pod["pod_index"]
    pod18 = list(block.subnets(new_prefix=d["pod_block_prefix_length"]))[index]
    s24 = list(pod18.subnets(new_prefix=d["segment_prefix_length"]))
    errs = [] if plan.allocation_block == str(pod18) else [f"block {plan.allocation_block} != {pod18}"]
    for dv in plan.devices:
        if dv.role in STANDINS:
            if dv.loopback0 or dv.vtep:
                errs.append(f"{dv.name}: a stand-in has no loopback")
            continue
        if ipaddress.ip_interface(dv.loopback0).network.prefixlen != 32 or \
                ipaddress.ip_interface(dv.loopback0).ip not in s24[d["loopback0_subnet_index"]]:
            errs.append(f"{dv.name} loopback0 {dv.loopback0}")
        if dv.vtep and ipaddress.ip_interface(dv.vtep).ip not in s24[d["vtep_subnet_index"]]:
            errs.append(f"{dv.name} VTEP {dv.vtep}")
    templates = {t["name"]: t["subnet_index"] for t in inp["templates"]}
    for s in plan.segments:
        if s.prefix != str(s24[templates[s.template]]):
            errs.append(f"{s.name} prefix {s.prefix}")
    addrs = [a for dv in plan.devices for a in (dv.loopback0, dv.vtep) if a]
    if len(set(addrs)) != len(addrs):
        errs.append("address used twice")
    prefixes = [p.prefix for p in plan.prefixes]
    if len(set(prefixes)) != len(prefixes):
        errs.append("prefix used twice")
    return errs


def check_ports(plan, inp) -> list[str]:
    keys = [(i.device, i.name) for i in plan.interfaces]
    errs = [f"{k} twice" for k, c in Counter(keys).items() if c > 1]
    ends = [(lk.a_device, lk.a_interface) for lk in plan.links] + [(lk.b_device, lk.b_interface) for lk in plan.links]
    errs += [f"{k} on two links" for k, c in Counter(ends).items() if c > 1]
    by_key = {(i.device, i.name): i for i in plan.interfaces}
    errs += [f"{k} link end without a link interface" for k in ends if by_key.get(k, None) is None
             or by_key[k].role not in LINK_ROLES]
    return errs


def check_super_spine_ports(plan, inp) -> list[str]:
    """Server pod p uses super-spine ports 4(p-1)+1..4p; border pod switches 57-62 in order."""
    pod = inp["pod"]
    errs = []
    used: dict[str, list[str]] = {}
    for lk in plan.links:
        if lk.b_device.split("-")[1].startswith("SS"):
            used.setdefault(lk.b_device, []).append(lk.b_interface)
    if pod["pod_type"]["pod_class"] == "border":
        want = [f"Ethernet{x}/1" for x in range(57, 63)]
    else:
        p = pod["pod_index"]
        want = [f"Ethernet{x}/1" for x in range(4 * (p - 1) + 1, 4 * p + 1)]
    if len(used) != 8:
        errs.append(f"{len(used)} super-spines reached, not 8")
    for ss, ports in used.items():
        if ports != want:
            errs.append(f"{ss}: {ports} != {want}")
    return errs


def check_oob(plan, inp) -> list[str]:
    """Management1 inside the DC OOB block, in the pod's OOB subnet, unique, on the Management1 interface."""
    d, pod = inp["design"], inp["pod"]
    oob = ipaddress.ip_network(pod["site"]["oob_block"]["prefix"])
    index = d["central_block_index"] if pod["pod_type"]["pod_class"] == "border" else pod["pod_index"]
    sub = list(oob.subnets(new_prefix=d["oob_subnet_prefix_length"]))[index]
    errs = [f"{dv.name} OOB {dv.oob}" for dv in plan.devices
            if ipaddress.ip_interface(dv.oob).ip not in sub or ipaddress.ip_interface(dv.oob).network != sub]
    if len({dv.oob for dv in plan.devices}) != len(plan.devices):
        errs.append("OOB address used twice")
    mgmt = {(i.device, i.name): i.address for i in plan.interfaces}
    errs += [f"{dv.name} Management1 address" for dv in plan.devices
             if mgmt.get((dv.name, dv.mgmt_interface)) != dv.oob]
    return errs


RULES = [check_counts, check_asns, check_vnis, check_addresses, check_ports, check_super_spine_ports,
         check_oob]


def _replace(seq, idx, **kw):
    seq[idx] = dataclasses.replace(seq[idx], **kw)


MUTATIONS = {
    "check_counts": lambda p: p.devices.pop(),
    "check_asns": lambda p: _replace(p.devices, -1, asn=p.devices[-2].asn),
    "check_vnis": lambda p: _replace(p.segments, 0, l2_vni=p.segments[1].l2_vni),
    "check_addresses": lambda p: _replace(p.devices, -1, loopback0=p.devices[0].loopback0),
    "check_ports": lambda p: p.interfaces.append(p.interfaces[0]),
    "check_super_spine_ports": lambda p: _replace(
        p.links, max(i for i, lk in enumerate(p.links) if "-SS" in lk.b_device), b_interface="Ethernet64/1"),
    "check_oob": lambda p: _replace(p.devices, -1, oob=p.devices[0].oob),
}


@pytest.mark.parametrize("pod", PODS)
@pytest.mark.parametrize("rule", RULES, ids=lambda r: r.__name__)
def test_rule_passes_and_fails_on_mutation(pod, rule):
    d = data(pod)
    plan, inp = plan_of(d), inputs(d)
    if rule is check_vnis and not plan.segments:
        assert pod.endswith("BORDER")
        return
    bad = copy.deepcopy(plan)
    MUTATIONS[rule.__name__](bad)
    assert rule(bad, inp), f"{rule.__name__} did not catch the mutation"     # negative control first
    assert rule(plan, inp) == []


def test_lab_pod_counts_and_segments():
    plan = plan_of(data("DC1-POD01"))
    assert Counter(dv.role for dv in plan.devices) == {"pod_spine": 4, "leaf": 8}
    assert len(plan.segments) == 43 and len(plan.pairs) == 4 and len(plan.links) == 8 * 4 + 4 * 2 * 4
    assert plan.segments[0].l2_vni == 1 * 1_000_000 + 1 * 10_000 + 1010


def test_border_pod_builds_the_central_part():
    plan = plan_of(data("DC1-BORDER"))
    roles = Counter(dv.role for dv in plan.devices)
    # + 5 clusters x 2 firewall units, 2 ISP routers
    assert roles["super_spine"] == 8 and sum(roles.values()) == 18 + 10 + 2
    assert {r.rack_role for r in plan.racks} == {"central", "network"} and len(plan.racks) == 7
    # super-spines 6 x 8, firewall units 10 x 2, DMZ cluster units 2 x 2, border-edge 2 x 2 x 2, ISP-edge 2 x 2 x 2;
    # DC1 owns no DCI link
    assert plan.segments == [] and len(plan.links) == 6 * 8 + 20 + 4 + 8 + 8
    assert {dv.asn for dv in plan.devices if dv.role == "super_spine"} == {4_201_000_000}


def _pod_index(d: dict, index: int) -> dict:
    d = copy.deepcopy(d)
    d["FabricPod"]["edges"][0]["node"]["pod_index"]["value"] = index
    return d


def test_super_spine_room_ends_at_pod_14():
    d = data("DC1-POD01")
    plan = plan_of(_pod_index(d, 14))
    assert check_super_spine_ports(plan, inputs(_pod_index(d, 14))) == []
    with pytest.raises(P.PlanError, match="no super-spine ports"):
        plan_of(_pod_index(d, 15))


def test_reserved_block_index_refused():
    d = data("DC1-POD01")
    with pytest.raises(P.PlanError, match="reserved"):
        plan_of(_pod_index(d, 127))


def test_missing_value_fails():
    d = data("DC1-POD01")
    plan_of(d)
    d["FabricDesign"]["edges"][0]["node"]["asn_pod_stride"]["value"] = None
    with pytest.raises(P.PlanError, match="asn_pod_stride is missing"):
        plan_of(d)


@pytest.mark.parametrize("pod", PODS)
def test_determinism(pod):
    d = data(pod)
    shuffled = copy.deepcopy(d)
    shuffled["FabricSegmentTemplate"]["edges"].reverse()
    first = P.to_json(plan_of(d))
    assert first == P.to_json(plan_of(copy.deepcopy(d))) == P.to_json(plan_of(shuffled))
    changed = _pod_index(d, 2) if not pod.endswith("BORDER") else d
    if not pod.endswith("BORDER"):
        assert P.to_json(plan_of(changed)) != first     # negative control: the comparison sees a change


@pytest.mark.parametrize("pod", PODS)
def test_fixtures_match_objects(pod):
    assert build_pod_fixture.build(pod) == data(pod)


# ---------------------------------------------------------------- no literal design values in generators/*.py

IPV4 = re.compile(r"\b\d{1,3}(\.\d{1,3}){3}\b")
ASN_LIKE = re.compile(r"\b\d{5,}\b")
MODEL = re.compile(r"DCS-|\b7[0-9]{3}[A-Z]")


def literal_scan(path: Path) -> list[str]:
    findings = []
    with path.open(encoding="utf-8") as f:
        for tok in tokenize.generate_tokens(f.readline):
            if tok.type == tokenize.NUMBER and tok.string not in ("0", "1"):
                findings.append(f"{path.name}:{tok.start[0]} number {tok.string}")
            elif tok.type == tokenize.STRING or tok.type == getattr(tokenize, "FSTRING_MIDDLE", -1):
                for rx in (IPV4, ASN_LIKE, MODEL):
                    if rx.search(tok.string):
                        findings.append(f"{path.name}:{tok.start[0]} string {tok.string[:40]}")
    return findings


def test_literal_scan_negative_control(tmp_path):
    src = (ROOT / "generators/pod_plan.py").read_text(encoding="utf-8")
    for bad in ("X = 42\n", 'X = "10.64.0.0/11"\n', 'X = "DCS-7050SX3-48YC8"\n', 'X = f"AS{4201000000}"\n',
                'X = "4201000000"\n'):
        mutated = tmp_path / "pod_plan.py"
        mutated.write_text(src + bad, encoding="utf-8")
        assert literal_scan(mutated), f"scan missed {bad!r}"


def test_generators_hold_no_literal_design_values():
    files = sorted((ROOT / "generators").glob("*.py"))
    assert files
    assert [f for p in files for f in literal_scan(p)] == []
