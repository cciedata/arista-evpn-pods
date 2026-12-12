"""Stretched segments.

An approved stretched segment (FabricStretchApproval: VLAN, /24 index in the DC stretch /18, VRF, DC, spanned pods) is
planned and written by its DC's border pod run as one FabricSegment (stretched true, site, stretched_pods, no pod). VLAN in stretch_vlan_first..last, L2 VNI = dc_index x l2_vni_dc_stride + stretch_vni_offset +
VLAN, subnet = /24 subnet_index of the /18 at stretch_block_index of the DC block; refused outside the range, across
two DCs, on a border pod, on fewer than two pods, on a duplicate VLAN or /24 in the DC. Leaves of the spanned pods
carry the VLAN; the pod-boundary RT filter permits its RT only on the pod spines of the spanned pods.
Every new check has its negative control.
"""
from __future__ import annotations

import copy
import difflib
import ipaddress
import json
import re
from pathlib import Path

import pytest

from generators import pod_plan as P
from scripts import build_pod_fixture
from tests import render_harness as H

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures"
LAB_APPROVAL = "DC1-PROD-3000"           # the lab set's one approved stretched segment (objects/)


def pod_data(pod: str) -> dict:
    return json.loads((FIX / f"pod_site_{pod}.json").read_text(encoding="utf-8"))


def cfg_fixture(device: str) -> dict:
    return json.loads((FIX / f"config_{device}.json").read_text(encoding="utf-8"))


def design(d: dict) -> dict:
    return P.parse(d)["design"]


def approvals(d: dict) -> list[dict]:
    return d["FabricStretchApproval"]["edges"]


def approval(name, vlan, index, pods, site="DC1", vrf="PROD", sites=None, classes=None) -> dict:
    """One FabricStretchApproval edge in the pod_site query shape (TEST DATA ONLY)."""
    sites = sites or {p: p.split("-")[0] for p in pods}
    classes = classes or {}
    return {"node": {
        "id": f"FabricStretchApproval:{name}", "name": {"value": name}, "vlan_id": {"value": vlan},
        "subnet_index": {"value": index}, "vrf": {"node": {"id": f"FabricVRF:{vrf}", "name": {"value": vrf}}},
        "site": {"node": {"name": {"value": site}}},
        "pods": {"edges": [{"node": {"id": f"FabricPod:{p}", "name": {"value": p},
                                     "site": {"node": {"name": {"value": sites[p]}}},
                                     "pod_type": {"node": {"pod_class": {"value": classes.get(p, "lab")}}}}}
                           for p in pods]}}}


def plan_with(rows: list[dict], pod: str = "DC1-BORDER") -> P.Plan:
    d = pod_data(pod)
    d["FabricStretchApproval"]["edges"] = rows
    return P.build(P.parse(d))


# ---------------------------------------------------------------- plan: the lab segment
def test_lab_set_holds_one_stretched_approval():
    rows = build_pod_fixture.load_objects(ROOT / "objects").get("FabricStretchApproval", [])
    assert [(r["name"], r["site"], sorted(r["pods"])) for r in rows] == [
        (LAB_APPROVAL, "DC1", ["DC1-POD01", "DC1-POD02"])]
    assert pod_data("DC1-BORDER") == build_pod_fixture.build("DC1-BORDER")     # fixture follows objects/


def test_border_run_plans_the_lab_stretched_segment():
    d = pod_data("DC1-BORDER")
    x = design(d)
    plan = P.build(P.parse(d))
    [s] = plan.stretched
    dc = P.parse(d)["pod"]["site"]["dc_index"]
    block = ipaddress.ip_network(P.parse(d)["pod"]["site"]["fabric_block"]["prefix"])
    s18 = list(block.subnets(new_prefix=x["pod_block_prefix_length"]))[x["stretch_block_index"]]
    s24 = list(s18.subnets(new_prefix=x["segment_prefix_length"]))[0]
    assert (s.name, s.vlan_id, s.vrf, s.pods) == (LAB_APPROVAL, x["stretch_vlan_first"], "PROD",
                                                  ("DC1-POD01", "DC1-POD02"))
    assert s.l2_vni == dc * x["l2_vni_dc_stride"] + x["stretch_vni_offset"] + s.vlan_id == 1_903_000
    assert s.prefix == str(s24) == "10.95.192.0/24"
    assert {(p.prefix, p.member_type) for p in plan.prefixes} >= {(str(s18), "prefix"), (str(s24), "address")}


@pytest.mark.parametrize("pod", ["DC1-POD01", "DC2-BORDER", "DC2-POD01"])
def test_other_runs_plan_no_stretched_segment(pod):
    """One writer: only the DC1 border run plans DC1's stretched segments."""
    assert P.build(P.parse(pod_data(pod))).stretched == []


def test_non_stretched_plan_unchanged():
    """The border plan with the approval equals the plan without it plus the stretch prefixes and segment only."""
    with_ = json.loads(P.to_json(plan_with(approvals(pod_data("DC1-BORDER")))))
    without = json.loads(P.to_json(plan_with([])))
    assert without["stretched"] == [] and len(with_["stretched"]) == 1
    extra = [p for p in with_["prefixes"] if p not in without["prefixes"]]
    assert sorted(p["prefix"] for p in extra) == ["10.95.192.0/18", "10.95.192.0/24"]
    with_["prefixes"] = [p for p in with_["prefixes"] if p not in extra]
    with_["stretched"] = []
    assert with_ == without
    for pod in ("DC1-POD01", "DC1-POD02"):      # pod runs: the same plan with or without the approval
        d = build_pod_fixture.build(pod)
        e = copy.deepcopy(d)
        e["FabricStretchApproval"]["edges"] = []
        assert P.to_json(P.build(P.parse(d))) == P.to_json(P.build(P.parse(e)))


# ---------------------------------------------------------------- plan: refusals (each with its control)
OK = ("DC1-POD01", "DC1-POD02")


def test_refusal_control_passes():
    assert len(plan_with([approval("T-3001", 3001, 1, OK)]).stretched) == 1
    assert len(plan_with([approval("T-3199", 3199, 63, OK)]).stretched) == 1      # last VLAN, last /24


@pytest.mark.parametrize("row,why", [
    (approval("T-2999", 2999, 1, OK), "outside the stretch range"),
    (approval("T-3200", 3200, 1, OK), "outside the stretch range"),
    (approval("T-X", 3001, 1, ("DC1-POD01", "DC2-POD01")), "two DCs"),
    (approval("T-X", 3001, 1, OK, site="DC1", sites={"DC1-POD01": "DC1", "DC1-POD02": "DC2"}), "two DCs"),
    (approval("T-X", 3001, 1, ("DC1-POD01",)), "at least two pods"),
    (approval("T-X", 3001, 1, ("DC1-POD01", "DC1-POD01")), "at least two pods"),
    (approval("T-X", 3001, 1, ("DC1-POD01", "DC1-BORDER"), classes={"DC1-BORDER": "border"}), "border pod"),
    (approval("T-X", 3001, 64, OK), "outside the block"),
    (approval("T-X", 3001, -1, OK), "outside the block"),
])
def test_refusals(row, why):
    with pytest.raises(P.PlanError, match=why):
        plan_with([row])


def test_refuses_duplicates_in_a_dc():
    with pytest.raises(P.PlanError, match="VLAN 3001 twice"):
        plan_with([approval("T-A", 3001, 1, OK), approval("T-B", 3001, 2, OK)])
    with pytest.raises(P.PlanError, match="/24 index 1 twice"):
        plan_with([approval("T-A", 3001, 1, OK), approval("T-B", 3002, 1, OK)])
    assert len(plan_with([approval("T-A", 3001, 1, OK), approval("T-B", 3002, 2, OK)]).stretched) == 2


def test_other_dc_approval_ignored_by_this_dc_and_refused_by_its_own():
    row = approval("T-DC2", 3001, 1, ("DC2-POD01", "DC1-POD01"), site="DC2")
    assert plan_with([row]).stretched == []                  # DC1 border: not its approval
    with pytest.raises(P.PlanError, match="two DCs"):
        plan_with([row], pod="DC2-BORDER")


def test_missing_approval_query_part_fails():
    d = pod_data("DC1-BORDER")
    del d["FabricStretchApproval"]
    with pytest.raises(P.PlanError, match="FabricStretchApproval"):
        P.build(P.parse(d))


# ---------------------------------------------------------------- generator shell: written once, by the border run
def test_shell_writes_stretched_segment_and_reruns_clean():
    from tests import test_pod_site_shell as S
    c = S.FakeClient()
    for pod in S.PODS:
        c.run(S.Gen, pod)
    segs = {k: v for k, v in c.of_kind("FabricSegment").items() if v.get("stretched")}
    assert list(segs) == [(LAB_APPROVAL,)]
    s = segs[(LAB_APPROVAL,)]
    assert (s["vlan_id"], s["l2_vni"], s.get("pod"), s["site"]) == (3000, 1_903_000, None, "LocationSite:DC1")
    assert sorted(s["stretched_pods"]) == ["FabricPod:DC1-POD01", "FabricPod:DC1-POD02"]
    assert s["stretch_approval"] == f"FabricStretchApproval:{LAB_APPROVAL}"
    assert c.nodes[s["prefix"]]["data"]["prefix"] == "10.95.192.0/24"
    plain = [v for v in c.of_kind("FabricSegment").values() if not v.get("stretched")]
    assert plain and all(v["stretched"] is False and v["pod"] for v in plain)
    changes, deleted = c.changes, len(c.deleted)
    for pod in S.PODS:
        c.run(S.Gen, pod)
    assert (c.changes, len(c.deleted)) == (changes, deleted)


# ---------------------------------------------------------------- leaf render
def render(fx: dict) -> str:
    return H.render(fx["transform"], fx["data"])


def leaf_stretched(fx: dict) -> list:
    return fx["data"]["DcimDevice"]["edges"][0]["node"]["pod"]["node"]["stretched_segments"]["edges"]


def test_leaf_carries_the_stretched_vlan():
    text = render(cfg_fixture("DC1-POD01-L1"))
    assert re.search(r"^vlan 3000\n   name DC1-PROD-3000$", text, re.M)
    assert re.search(r"^interface Vlan3000\n   description DC1-PROD-3000\n   no shutdown\n   mtu \d+\n   vrf PROD\n"
                     r"   ip address virtual 10\.95\.192\.1/24$", text, re.M)
    assert "   vxlan vlan 3000 vni 1903000\n" in text
    assert re.search(r"^   vlan 3000\n      rd \S+:3000\n      route-target both 3000:1903000$", text, re.M)
    assert all(l.endswith(",3000") for l in re.findall(r"^   switchport trunk allowed vlan (\S+)$", text, re.M))


def test_leaf_non_stretched_render_unchanged():
    """Without the stretched segment the render loses only its lines: no other line moves or changes."""
    fx = cfg_fixture("DC1-POD01-L1")
    full = render(fx).splitlines()
    leaf_stretched(fx).clear()
    plain = render(fx).splitlines()
    assert "3000" not in "\n".join(plain)
    for op, a1, a2, b1, b2 in difflib.SequenceMatcher(a=plain, b=full, autojunk=False).get_opcodes():
        if op == "equal" or op == "insert":
            continue
        assert op == "replace" and all("switchport trunk allowed vlan" in l for l in plain[a1:a2] + full[b1:b2]), \
            (op, plain[a1:a2], full[b1:b2])


@pytest.mark.parametrize("mutate,ok", [
    (lambda s: None, True),                                                     # control
    (lambda s: s.update(stretched={"value": False}), False),
    (lambda s: s["l2_vni"].update(value=s["l2_vni"]["value"] + 1), False),
    (lambda s: s.update(vlan_id={"value": 2999}), False),
    (lambda s: s["site"]["node"]["dc_index"].update(value=2), False),
])
def test_leaf_rechecks_stretched_segment(mutate, ok):
    fx = cfg_fixture("DC1-POD01-L1")
    [edge] = leaf_stretched(fx)
    mutate(edge["node"])
    try:
        render(fx)
        rendered = True
    except Exception:          # noqa: BLE001 - a stopped render is any exception from the strict helpers
        rendered = False
    assert rendered is ok


# ---------------------------------------------------------------- pod spine boundary filter: only spanned pods
def spine_rts(text: str) -> list[str]:
    return re.findall(r"^ip extcommunity-list \S+ permit rt (\S+)$", text, re.M)


def test_spine_of_spanned_pod_permits_the_rt():
    for n in range(1, 5):
        assert spine_rts(render(cfg_fixture(f"DC1-POD01-S{n}"))) == ["3000:1903000"]


def test_spine_of_pod_not_spanned_has_no_rt():
    fx = cfg_fixture("DC1-POD01-S1")
    for e in fx["data"]["FabricSegment"]["edges"]:
        for x in e["node"]["stretched_pods"]["edges"]:      # spans two other pods of the DC
            if x["node"]["name"]["value"] == "DC1-POD01":
                x["node"]["name"]["value"] = "DC1-POD03"
    text = render(fx)
    assert spine_rts(text) == [] and "ext_community_list" not in text
    # negative control: a template copy that ignores the spanned pods still permits the RT
    src = (ROOT / "templates" / "pod_spine_config.j2").read_text(encoding="utf-8")
    old = ' and pb_pod in pods_of(s).split("|")'
    assert src.count(old) == 1
    broken = H.environment().from_string(src.replace(old, ""))
    assert spine_rts(broken.render(data=fx["data"])) == ["3000:1903000"]


def test_spine_refuses_stretched_segment_on_fewer_than_two_pods():
    fx = cfg_fixture("DC1-POD01-S1")
    render(fx)                                                       # control
    fx["data"]["FabricSegment"]["edges"][0]["node"]["stretched_pods"]["edges"][1:] = []
    with pytest.raises(Exception):
        render(fx)


# ---------------------------------------------------------------- no L2 out of the spanned pods
# Pods reach each other only through the super-spines (pod spine s -> plane s), so the super-spines carry the stretched
# type-2/type-3 routes between the spanned pods' pod spines; toward the border pod (border, service and DCI leaves) they
# deny every route with a stretched RT, and every DCI denies them explicitly in and out.
BORDER_PEERS = ("-BORDER-BL", "-BORDER-SL", "-BORDER-DCI")


def rcf_functions(text: str) -> dict[str, list[str]]:
    """{function name: body lines} of the router general control-functions code block."""
    out = {}
    for m in re.finditer(r"^         function (\w+)\(\) \{\n(.*?)^         \}$", text, re.M | re.S):
        out[m.group(1)] = [ln.strip() for ln in m.group(2).splitlines() if ln.strip()]
    return out


def ext_lists(text: str) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for name, rt in re.findall(r"^ip extcommunity-list (\S+) permit rt (\S+)$", text, re.M):
        out.setdefault(name, set()).add(rt)
    return out


def rcf_accepts(text: str, fn: str, route_type: str, rts: set[str]) -> bool:
    """Evaluate the RCF forms the templates use for one EVPN route (type 'ip-prefix', 'mac-ip', 'imet')."""
    lists, body, i = ext_lists(text), rcf_functions(text)[fn], 0
    while i < len(body):
        ln = body[i]
        m = re.fullmatch(r"if (.+) \{", ln)
        if m:
            cond = m.group(1)
            if cond == "evpn.route_type is EVPN_IP_PREFIX":
                hit = route_type == "ip-prefix"
            else:
                c = re.fullmatch(r"ext_community match ext_community_list (\S+)", cond)
                assert c, cond
                hit = bool(lists.get(c.group(1), set()) & rts)
            assert re.fullmatch(r"return (true|false);", body[i + 1]) and body[i + 2] == "}", body[i:i + 3]
            if hit:
                return body[i + 1] == "return true;"
            i += 3
            continue
        if ln == "return evpn.route_type is EVPN_IP_PREFIX;":
            return route_type == "ip-prefix"
        assert ln in ("return true;", "return false;"), ln
        return ln == "return true;"
    raise AssertionError(f"{fn}: no final return")


def rcf_on(text: str, ip: str, direction: str) -> str | None:
    m = re.search(rf"^      neighbor {re.escape(ip)} rcf {direction} (\w+)\(\)$", text, re.M)
    return m.group(1) if m else None


def overlay_peers(fx: dict) -> dict[str, str]:
    """{EVPN peer Loopback0: device name} from the fixture's cable peers."""
    me = fx["data"]["DcimDevice"]["edges"][0]["node"]["name"]["value"]
    out = {}
    for i in fx["data"]["DcimDevice"]["edges"][0]["node"]["interfaces"]["edges"]:
        for e in ((i["node"].get("connector") or {}).get("node") or {}).get("connected_endpoints", {}).get("edges", []):
            dn = e["node"]["device"]["node"]
            if dn["name"]["value"] != me:
                lo = dn["loopback0"]["edges"][0]["node"]["ip_addresses"]["edges"][0]["node"]["address"]["value"]
                out[lo.split("/")[0]] = dn["name"]["value"]
    return out


STRETCHED_RT = {"3000:1903000"}
POD_RT = {"1010:1011010"}


@pytest.mark.parametrize("ss", ["DC1-SS1A", "DC1-SS4B"])
def test_super_spine_denies_stretched_toward_border_pod_only(ss):
    fx = cfg_fixture(ss)
    text = render(fx)
    peers = overlay_peers(fx)
    border = {ip for ip, n in peers.items() if any(r in n for r in BORDER_PEERS)}
    assert border and set(peers) - border
    for ip, name in peers.items():
        fn = rcf_on(text, ip, "out")
        if ip in border:
            assert fn and fn == rcf_on(text, ip, "in"), name
            for rtype in ("mac-ip", "imet"):
                assert not rcf_accepts(text, fn, rtype, STRETCHED_RT), (name, rtype)
            assert rcf_accepts(text, fn, "mac-ip", POD_RT) and rcf_accepts(text, fn, "ip-prefix", {"50001:50001"})
        else:                                   # pod spines: the spanned pods' routes pass the super-spine
            assert fn is None and rcf_on(text, ip, "in") is None, name


def test_super_spine_boundary_absent_without_stretched_segment():
    """No stretched segment: no list, no function, no rcf line, as before stretched segments."""
    fx = cfg_fixture("DC1-SS1A")
    fx["data"]["FabricSegment"]["edges"] = []
    text = render(fx)
    assert not ext_lists(text) and not rcf_functions(text) and " rcf " not in text
    full = render(cfg_fixture("DC1-SS1A"))
    assert ext_lists(full)                       # negative control: with the segment the list renders


@pytest.mark.parametrize("dci", ["DC1-BORDER-DCI1", "DC2-BORDER-DCI1"])
def test_dci_refuses_stretched_routes_explicitly(dci):
    text = render(cfg_fixture(dci))
    [fn] = set(re.findall(r"^      neighbor \S+ rcf (?:in|out) (\w+)\(\)$", text, re.M))
    for rtype in ("mac-ip", "imet", "ip-prefix"):       # explicit: even a type-5 carrying a stretched RT is refused
        assert not rcf_accepts(text, fn, rtype, STRETCHED_RT), rtype
    assert rcf_accepts(text, fn, "ip-prefix", {"50001:50001"})
    assert not rcf_accepts(text, fn, "mac-ip", POD_RT)
    body = rcf_functions(text)[fn]
    assert body[0].startswith("if ext_community match ext_community_list ")      # the deny comes first


def test_dci_stretched_deny_negative_control():
    """Without the explicit clause a type-5 route carrying a stretched RT would pass: the test above sees it."""
    text = render(cfg_fixture("DC1-BORDER-DCI1"))
    [fn] = set(re.findall(r"^      neighbor \S+ rcf (?:in|out) (\w+)\(\)$", text, re.M))
    stripped = re.sub(r"^            if ext_community match ext_community_list \S+ \{\n               return false;\n"
                      r"            \}\n", "", text, count=1, flags=re.M)
    assert stripped != text and rcf_accepts(stripped, fn, "ip-prefix", STRETCHED_RT)
