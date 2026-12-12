"""Offline tests of the lab bring-up builder (lab/fullab/bringup.py).

Inputs: the Infrahub renders in tests/expected-configs and tests/fixtures/fullab/configs, the device types of
objects/01-device-types.yml (the Infrahub object file: port_groups), and Infrahub-shaped GraphQL replies built here from
those renders (devices with pod / pod class / model / groups; one cable per rendered '<peer> <interface>' description).
The topology input built from them is fed to lab/clab_topology.py and to the plan steps of the three lab scripts.
Every assertion passes on the fixture and fails on its own negative.
"""
from __future__ import annotations

import copy
import json
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from lab import clab_topology as CT  # noqa: E402
from lab.fullab import border_checks as B  # noqa: E402
from lab.fullab import bringup as U  # noqa: E402
from lab.fullab import failure_domain as F  # noqa: E402
from lab.fullab import isp_edge as E  # noqa: E402

CFG = {**F.load_configs(ROOT / "tests/expected-configs"), **F.load_configs(ROOT / "tests/fixtures/fullab/configs")}
CFG = {d: t for d, t in CFG.items() if re.fullmatch(r"DC\d-(POD\d\d-[LS]\d|SS\d[AB]|BORDER-[A-Z]+\d)", d)}
TYPES = {t["name"]: t for t in yaml.safe_load((ROOT / "objects/01-device-types.yml").read_text())["spec"]["data"]}
IHY = yaml.safe_load((ROOT / ".infrahub.yml").read_text())
USER, HASH = "probe", "$6$abcdefgh$" + "A" * 86


def _model(d):
    if "-SS" in d:
        return "DCS-7060DX5-64S"
    if "-BORDER-" in d:
        return "DCS-7280CR3A-24D12"
    return "DCS-7050SX3-48YC8" if re.search(r"-L\d$", d) else "DCS-7050CX4M-48D8"


def _role(d):
    if "-SS" in d:
        return "super_spine"
    m = re.search(r"-BORDER-([A-Z]+)\d$", d)
    if m:
        return {"BL": "border_leaf", "SL": "service_leaf", "DCI": "dci", "EDGE": "edge", "DMZ": "dmz"}[m.group(1)]
    return "leaf" if re.search(r"-L\d$", d) else "pod_spine"


GROUP = {"leaf": "leaf-config-targets", "pod_spine": "pod-spine-config-targets", "super_spine": "super-spine-config-targets",
         "border_leaf": "border-leaf-config-targets", "service_leaf": "service-leaf-config-targets",
         "dci": "dci-config-targets", "edge": "edge-config-targets", "dmz": "dmz-config-targets"}
PODS = {"DC1-POD01": (1, "lab"), "DC1-POD02": (2, "lab"), "DC1-POD03": (3, "server"), "DC1-BORDER": (0, "border"),
        "DC2-BORDER": (0, "border")}


def gql_device(name, role, site, pod, model, groups=()):
    rel = (lambda v: {"node": {"name": {"value": v}}} if v else {"node": None})
    p = {"node": None}
    if pod:
        idx, cls = PODS[pod]
        p = {"node": {"name": {"value": pod}, "pod_index": {"value": idx},
                      "pod_type": {"node": {"pod_class": {"value": cls}}}}}
    return {"node": {"name": {"value": name}, "role": {"value": role}, "site": rel(site), "hall": rel(f"{site}-H"),
                     "pod": p, "device_type": rel(model),
                     "member_of_groups": {"edges": [{"node": {"name": {"value": g}}} for g in groups]}}}


def gql_cables():
    known = set(CFG) | {"DC1-BORDER-ISP1", "DC1-BORDER-ISP2", "DC1-BORDER-FW1", "DC1-POD03-L1"}
    seen, edges = set(), []
    for d, t in sorted(CFG.items()):
        for ifc, desc in re.findall(r"(?m)^interface (Ethernet\S+)\n   description (\S+ \S+)", t):
            peer, pif = desc.split()
            if peer not in known:
                continue
            key = tuple(sorted([(d, ifc), (peer, pif)]))
            if key in seen:
                continue
            seen.add(key)
            edges.append({"node": {"connected_endpoints": {"edges": [
                {"node": {"name": {"value": i}, "device": {"node": {"name": {"value": n}}}}} for n, i in key]}}})
    # a cable from the lab into a server pod device (left out of the lab)
    edges.append({"node": {"connected_endpoints": {"edges": [
        {"node": {"name": {"value": "Ethernet56/1"}, "device": {"node": {"name": {"value": "DC1-POD01-L8"}}}}},
        {"node": {"name": {"value": "Ethernet1/1"}, "device": {"node": {"name": {"value": "DC1-POD03-L1"}}}}}]}}})
    return edges


def gql_devices():
    out = []
    for d in sorted(CFG):
        site = d[:3]
        pod = None if "-SS" in d else re.match(r"(DC\d-(?:POD\d\d|BORDER))", d).group(1)
        out.append(gql_device(d, _role(d), site, pod, _model(d), [GROUP[_role(d)], "all-devices"]))
    out += [gql_device("DC1-BORDER-ISP1", "isp_router", "DC1", "DC1-BORDER", None),
            gql_device("DC1-BORDER-ISP2", "isp_router", "DC1", "DC1-BORDER", None),
            gql_device("DC1-BORDER-FW1", "firewall", "DC1", "DC1-BORDER", None),
            gql_device("DC1-POD03-L1", "leaf", "DC1", "DC1-POD03", "DCS-7050SX3-48YC8", [GROUP["leaf"]])]
    return out


def gql_ifaces():
    rows = [("DC1-POD01-L1", "Ethernet2"), ("DC1-POD01-L1", "Ethernet1"), ("DC1-POD02-L1", "Ethernet1"),
            ("DC1-POD03-L1", "Ethernet1"), ("DC1-POD01-L8", "Ethernet56/1")]
    return [{"node": {"name": {"value": i}, "role": {"value": "access"}, "device": {"node": {"name": {"value": d}}}}}
            for d, i in rows]


def inventory():
    types = {"DcimDeviceType": {"edges": [{"node": {"name": {"value": n}, "port_groups": {"value": t["port_groups"]}}}
                                          for n, t in TYPES.items()]}}
    return {"branch": "main", "devices": U.parse_devices(gql_devices()), "models": U.parse_types(types),
            "cables": U.parse_cable_pairs(gql_cables()), "interfaces": U.parse_ifaces(gql_ifaces())}


def lab(expected=None):
    L = U.load_lab()
    L = copy.deepcopy(L)
    L["select"]["expected_ceos"] = expected if expected is not None else len(CFG)
    return L


INV = inventory()
DOC = U.build_input(INV, lab(), CFG)


# ---------------------------------------------------------------- Infrahub replies

def test_parse_devices_fields():
    d = {x["name"]: x for x in INV["devices"]}
    assert d["DC1-POD01-L1"] == {"name": "DC1-POD01-L1", "role": "leaf", "site": "DC1", "hall": "DC1-H", "pod": "DC1-POD01",
                                 "pod_index": 1, "pod_class": "lab", "model": "DCS-7050SX3-48YC8",
                                 "groups": ["all-devices", "leaf-config-targets"]}
    assert d["DC1-SS1A"]["pod"] is None and d["DC1-BORDER-ISP1"]["model"] is None


def test_parse_devices_without_name_fails():
    bad = gql_device("X", "leaf", "DC1", None, None)
    bad["node"]["name"] = {"value": None}
    with pytest.raises(ValueError, match="without a name"):
        U.parse_devices([bad])


def test_parse_cable_needs_two_ends():
    e = gql_cables()[0]
    e["node"]["connected_endpoints"]["edges"].pop()
    with pytest.raises(ValueError, match="two connected_endpoints"):
        U.parse_cable_pairs([e])


def test_parse_types_port_order():
    assert INV["models"]["DCS-7050SX3-48YC8"]["interfaces"][:2] == ["Ethernet1", "Ethernet2"]
    assert INV["models"]["DCS-7050SX3-48YC8"]["interfaces"][48] == "Ethernet49/1"


# ---------------------------------------------------------------- selection

def test_select_classes_roles_standins():
    s = U.select(INV, lab())
    assert s["ceos"] == sorted(CFG)
    assert "DC1-POD03-L1" not in s["ceos"]                     # server pod class
    assert s["standins"] == {"DC1-BORDER-ISP1": "isp", "DC1-BORDER-ISP2": "isp"}
    assert s["left_out"] == ["DC1-BORDER-FW1"]


def test_select_count_must_match():
    with pytest.raises(ValueError, match="expected 72"):
        U.select_checked(INV, lab(72))


def test_select_super_spines_only_at_lab_sites():
    inv = copy.deepcopy(INV)
    inv["devices"].append({"name": "DCX-SS1A", "role": "super_spine", "site": "DCX", "hall": None, "pod": None,
                           "pod_index": None, "pod_class": None, "model": "DCS-7060DX5-64S", "groups": []})
    assert "DCX-SS1A" not in U.select(inv, lab())["ceos"]


def test_select_model_without_ports_fails():
    inv = copy.deepcopy(INV)
    del inv["models"]["DCS-7060DX5-64S"]
    with pytest.raises(ValueError, match="without port_groups"):
        U.select(inv, lab())


def test_render_targets_one_transform_per_device():
    t = U.render_targets(INV, U.select(INV, lab()), IHY)
    assert t["DC1-POD01-L1"] == "leaf_config" and t["DC1-BORDER-EDGE1"] == "edge_config"
    assert t["DC1-SS1A"] == "super_spine_config" and len(t) == len(CFG)


def test_render_targets_two_groups_fail():
    inv = copy.deepcopy(INV)
    next(d for d in inv["devices"] if d["name"] == "DC1-POD01-L1")["groups"].append("edge-config-targets")
    with pytest.raises(ValueError, match="exactly one config artifact"):
        U.render_targets(inv, U.select(inv, lab()), IHY)


# ---------------------------------------------------------------- test hosts

def test_hosts_first_free_access_port_in_port_order():
    h = U.test_hosts(INV, U.select(INV, lab()), lab())
    assert [(x["name"], x["leaf"], x["leaf_iface"]) for x in h] == [
        ("DC1-POD01-H1", "DC1-POD01-L1", "Ethernet1"), ("DC1-POD02-H1", "DC1-POD02-L1", "Ethernet1")]


def test_hosts_skip_cabled_port_and_need_one():
    inv = copy.deepcopy(INV)
    inv["interfaces"] = [i for i in inv["interfaces"] if i["device"] != "DC1-POD02-L1"]
    with pytest.raises(ValueError, match="DC1-POD02: no leaf"):
        U.test_hosts(inv, U.select(inv, lab()), lab())
    inv = copy.deepcopy(INV)
    inv["cables"].append([["DC1-POD01-L1", "Ethernet1"], ["DC1-POD01-L2", "Ethernet1"]])
    h = U.test_hosts(inv, U.select(inv, lab()), lab())
    assert h[0]["leaf_iface"] == "Ethernet2"


# ---------------------------------------------------------------- topology input

def test_input_meets_contract_and_writes():
    assert CT.validate(DOC) == []
    text, maps = CT.render(DOC)
    assert "clab" not in DOC["lab_name"] and f"name: {DOC['lab_name']}" in text
    assert set(maps) == {f"intf-mapping/{m}.json" for m in DOC["models"]}


def test_input_nodes_addresses_kinds():
    kinds = {}
    for n in DOC["nodes"]:
        kinds[n["kind"]] = kinds.get(n["kind"], 0) + 1
    assert kinds == {"arista_ceos": len(CFG), "linux": 4}
    ips = [n["mgmt_ipv4"] for n in DOC["nodes"]]
    assert len(set(ips)) == len(ips) and DOC["mgmt"]["ipv4_gateway"] not in ips
    assert DOC["kinds"]["arista_ceos"] == {"image": "ceos:4.36.2F", "env": {"CLAB_MGMT_VRF": "MGMT"}}
    isp = next(n for n in DOC["nodes"] if n["name"] == "DC1-BORDER-ISP1")
    assert isp["binds"] == ["isp/frr/DC1-BORDER-ISP1/daemons:/etc/frr/daemons"] and isp["groups"]["role"] == "isp"


def test_input_links_from_cables_only_inside_lab():
    ends = {(e["node"], e["interface"]) for ln in DOC["links"] for e in (ln["a"], ln["b"])}
    assert ("DC1-BORDER-ISP1", "eth1") in ends and ("DC1-POD01-H1", "eth1") in ends
    assert not any(n == "DC1-POD03-L1" for n, _ in ends) and ("DC1-POD01-L8", "Ethernet56/1") not in ends


def test_input_mgmt_vrf_must_agree():
    cfg = dict(CFG)
    cfg["DC1-SS1A"] = cfg["DC1-SS1A"].replace("   vrf MGMT\n   ip address", "   vrf OTHER\n   ip address", 1)
    with pytest.raises(ValueError, match="Management1 VRFs differ"):
        U.build_input(INV, lab(), cfg)


def test_input_pool_too_small_fails():
    L = lab()
    L["mgmt"]["ipv4_subnet"], L["mgmt"]["ipv4_gateway"] = "172.20.20.0/27", "172.20.20.1"   # 21 addresses from offset 10, the lab has more nodes
    with pytest.raises(ValueError, match="management addresses"):
        U.build_input(INV, L, CFG)


def test_fullab_script_plans_accept_the_input():
    fd = F.build_plan(CFG, DOC, F.load_lab())
    assert (fd["leaf_a"], fd["leaf_b"]) == ("DC1-POD01-L1", "DC1-POD02-L1")
    bl = F.load_lab(B.LAB)
    bp = B.build_plan(CFG, DOC, bl)
    assert "DC1-BORDER-EDGE1" in bp["border"] and bp["targets"]["DC1-BORDER-EDGE1"].startswith("172.20.20.")
    s = E.isp_sessions(CFG, DOC, bl)
    assert {x["isp"] for x in s} == {"DC1-BORDER-ISP1", "DC1-BORDER-ISP2"}


def test_fullab_script_plan_fails_without_isp_links():
    doc = copy.deepcopy(DOC)
    doc["links"] = [ln for ln in doc["links"] if "ISP" not in ln["b"]["node"] and "ISP" not in ln["a"]["node"]]
    assert E.isp_sessions(CFG, doc, F.load_lab(B.LAB)) == []


# ---------------------------------------------------------------- lab startup-configs and render diff

def test_lab_configs_two_edits_and_diff_empty():
    lc = U.lab_configs(DOC, CFG, USER, HASH)
    n = next(x for x in DOC["nodes"] if x["name"] == "DC1-POD01-L1")
    t = lc["DC1-POD01-L1"]
    assert f"   ip address {n['mgmt_ipv4']}/24" in t and U.MARKER not in t and f"username {USER} privilege 15" in t
    assert U.render_diff(CFG["DC1-POD01-L1"], t, USER) == []


def test_render_diff_shows_any_other_change():
    t = U.lab_configs(DOC, CFG, USER, HASH)["DC1-POD01-L1"]
    assert U.render_diff(CFG["DC1-POD01-L1"], t + "ip route 0.0.0.0/0 172.20.20.1\n", USER)
    assert U.render_diff(CFG["DC1-POD01-L1"], t.replace("router bgp", "router  bgp", 1), USER)
    assert U.render_diff(CFG["DC1-POD01-L1"], t, "someoneelse")


# ---------------------------------------------------------------- fabric sessions

def _rows(present, result="PASS"):
    return [{"id": c["id"], "node": c["node"], "type": c["type"], "result": result} for c in present]


def test_fabric_present_and_absent():
    present, absent = U.fabric_checks(CFG, DOC)
    types = {c["type"] for c in present}
    assert types == {"bgp-underlay", "bgp-overlay"}
    assert any(c["id"].startswith("DC1-POD01-L1:bgp-underlay:") for c in present)
    assert absent and all(a["why"] for a in absent)       # peers of devices not in this fixture lab


def test_fabric_verdict_pass_fail_missing():
    present, _ = U.fabric_checks(CFG, DOC)
    assert U.fabric_verdict(_rows(present), present)[1]
    r = _rows(present)
    r[0]["result"] = "FAIL"
    assert not U.fabric_verdict(r, present)[1]
    assert not U.fabric_verdict(_rows(present)[1:], present)[1]
    assert not U.fabric_verdict([], [])[1]


def test_wait_fabric_polls_until_pass_or_timeout():
    present, _ = U.fabric_checks(CFG, DOC)
    t = [0.0]
    calls = []

    def read(checks):
        calls.append(1)
        return _rows(checks, "PASS" if len(calls) >= 3 else "FAIL")
    w = U.wait_fabric(read, present, 100, 10, now=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s))
    assert w["ok"] and len(w["attempts"]) == 3
    calls.clear()
    t[0] = 0.0
    w = U.wait_fabric(lambda c: _rows(c, "FAIL"), present, 30, 10, now=lambda: t[0],
                      sleep=lambda s: t.__setitem__(0, t[0] + s))
    assert not w["ok"] and w["bad"]


def test_cli_build_and_targets(tmp_path):
    inv = tmp_path / "inv.json"
    inv.write_text(json.dumps(INV))
    cfgd = tmp_path / "r"
    cfgd.mkdir()
    for d, t in CFG.items():
        (cfgd / f"{d}.cfg").write_text(t)
    lf = tmp_path / "lab.yml"
    lf.write_text(yaml.safe_dump(lab()))
    assert U.main(["targets", "--lab", str(lf), "--inventory", str(inv), "--infrahub-yml", str(ROOT / ".infrahub.yml"),
                   "--out", str(tmp_path / "t.tsv")]) == 0
    assert len((tmp_path / "t.tsv").read_text().splitlines()) == len(CFG)
    assert U.main(["build", "--lab", str(lf), "--inventory", str(inv), "--configs-dir", str(cfgd),
                   "--out", str(tmp_path / "labdir")]) == 0
    assert json.loads((tmp_path / "labdir/lab_topology_input.json").read_text()) == DOC
    lf.write_text(yaml.safe_dump(lab(72)))
    assert U.main(["build", "--lab", str(lf), "--inventory", str(inv), "--configs-dir", str(cfgd),
                   "--out", str(tmp_path / "labdir2")]) == 2


def test_counts_derived_from_infrahub():
    c = U.select(INV, lab())["counts"]
    assert c["pods"] == {"lab": ["DC1-POD01", "DC1-POD02"], "border": ["DC1-BORDER", "DC2-BORDER"]}
    assert c["ceos_per_pod"] == {"DC1-BORDER": 5, "DC1-POD01": 12, "DC1-POD02": 2, "DC2-BORDER": 5}
    assert c["site_roles"] == {"DC1:super_spine": 8, "DC2:super_spine": 0} and c["ceos"] == len(CFG)


def test_versions_go_through_the_given_transport(tmp_path):
    class T:
        def __init__(self, bad):
            self.bad = bad

        def run(self, node, cmds, fmt="json"):
            if node == self.bad:
                raise RuntimeError("no answer")
            return [{"version": "4.36.2F"}]
    res = U.versions(DOC, lab(), tmp_path, T(None))
    assert set(res.values()) == {"4.36.2F"} and len(list((tmp_path / "version").glob("*.json"))) == len(CFG)
    res = U.versions(DOC, lab(), tmp_path, T("DC1-SS1A"))
    assert res["DC1-SS1A"].startswith("ERROR")


def test_fullab_scripts_default_to_docker_transport():
    import argparse  # noqa: F401
    for mod in (B, F, E):
        src = Path(mod.__file__).read_text()
        assert 'default="docker"' in src and "EapiTransport(" not in src


def test_host_prep_installs_tcpdump_on_the_frr_image():
    L = F.load_lab()
    assert U.load_lab()["images"]["linux"].startswith("quay.io/frrouting/frr:")      # Alpine: apk
    assert any("tcpdump" in c and "apk add" in c for c in L["host_prep"])


def test_mgmt_network_from_the_monitoring_subnet():
    mn = {"subnet": "10.200.250.0/24", "reserved": ["10.200.250.1", "10.200.250.11", "10.200.250.12"]}
    doc = U.build_input(INV, lab(), CFG, mn)
    ips = {n["mgmt_ipv4"] for n in doc["nodes"]}
    assert doc["mgmt"]["ipv4_subnet"] == "10.200.250.0/24" and doc["mgmt"]["ipv4_gateway"] == "10.200.250.2"
    assert not ips & set(mn["reserved"]) and doc["mgmt"]["ipv4_gateway"] not in ips and CT.validate(doc) == []
    with pytest.raises(ValueError, match="not all in"):
        U.build_input(INV, lab(), CFG, {"subnet": "10.200.250.0/24", "reserved": ["10.9.9.9"]})


# ---------------------------------------------------------------- staged deploy waves

def test_waves_cover_every_node_once():
    w = U.waves(DOC, lab())
    names = [n["name"] for n in DOC["nodes"]]
    assert sorted(w["1"] + w["2"]) == sorted(names) and not set(w["1"]) & set(w["2"])


def test_wave1_both_border_pods_one_lab_pod_and_their_super_spines():
    w = U.waves(DOC, lab())
    pods = {n["name"]: n["groups"].get("pod") for n in DOC["nodes"]}
    w1 = {pods[n] for n in w["1"] if pods[n]}
    assert {"DC1-BORDER", "DC2-BORDER"} <= w1 and w1 - {"DC1-BORDER", "DC2-BORDER"} == {"DC1-POD01"}
    assert {n for n in w["1"] if "-SS" in n} == {n["name"] for n in DOC["nodes"] if "-SS" in n["name"]}
    assert "DC1-POD01-H1" in w["1"] and "DC1-POD02-H1" in w["2"] and "DC1-BORDER-ISP1" in w["1"]
    assert {pods[n] for n in w["2"]} == {"DC1-POD02"}


def test_wave_sub_topology_keeps_only_inner_links():
    w = U.waves(DOC, lab())
    sub = U.sub_topology(DOC, w["1"])
    inner = set(w["1"])
    assert {n["name"] for n in sub["nodes"]} == inner
    assert sub["links"] and all(ln["a"]["node"] in inner and ln["b"]["node"] in inner for ln in sub["links"])
    assert len(sub["links"]) < len(DOC["links"])
    present, _ = U.fabric_checks(CFG, sub)
    assert present and all(c["node"] in inner for c in present)


def test_waves_need_one_test_host_pod():
    doc = copy.deepcopy(DOC)
    doc["nodes"] = [n for n in doc["nodes"] if n["groups"].get("role") != "test-host"]
    with pytest.raises(ValueError, match="test host"):
        U.waves(doc, lab())


def test_sub_topology_drops_links_that_leave_the_set():
    one = U.sub_topology(DOC, ["DC1-SS1A"])
    assert [n["name"] for n in one["nodes"]] == ["DC1-SS1A"] and one["links"] == []
