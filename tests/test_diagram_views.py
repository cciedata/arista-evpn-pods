"""Logical diagram views (diagrams/views.py), offline.

Input: the query-shaped replies of queries/diagrams_*.gql built from the offline scale plan, as tests/test_diagrams.py
does, plus the replies the views read (addresses, VRFs, segments, switch pairs, attachments, L2 VLANs) and the design
node from objects/. Checks: every page check is first shown failing on a broken page, the full scale builds with no
finding, what the pages say agrees with the rendered configs of the lab pod (route targets, anycast gateways, ASNs,
loopbacks), the output is deterministic and equal to the recorded files, and the CLI writes each view under its own
folder.

Regenerate the recorded files after an intended change: python -m tests.test_diagram_views
"""
from __future__ import annotations

import copy
import html
import random
import re
import shutil
import sys
from pathlib import Path

import pytest

from diagrams import build, fetch, model, views
from diagrams.__main__ import main as cli_main
from scripts import scale_plan
from scripts.build_pod_fixture import fid
from tests.test_diagrams import FakeClient, replies_from_plans

ROOT = Path(__file__).resolve().parent.parent
GOLDEN = ROOT / "tests" / "fixtures" / "diagrams"
EXPECTED = ROOT / "tests" / "expected-configs"
POD, SITE = "DC1-POD01", "DC1"
HALL, CENTRAL2 = "DC1-H1", "DC2-CENTRAL"     # the lab pod's hall; the hall of DC2's border pod (owns the DCI circuits)
GOLDEN_KEYS = (f"underlay/{POD}.dot", f"overlay/{POD}.dot", f"tenancy/{POD}.dot", f"underlay/{HALL}.dot",
               f"overlay/{CENTRAL2}.dot", f"services/{SITE}-firewalls.dot", f"services/{SITE}-edge.dot",
               f"services/{SITE}-dci.dot",
               f"management/{SITE}.dot")


def _v(x):
    return {"value": x}


def _rel(name, attr="name"):
    return {"node": None if name is None else {"__typename": "x", attr: _v(name)}}


def _many(names):
    return {"edges": [{"node": {"__typename": "x", "name": _v(n)}} for n in names]}


def view_replies(results, objects) -> tuple[dict, dict]:
    """({kind: edges} as the view queries return them, FabricDesign node) from the plans and objects/."""
    addrs: dict = {}
    for _n, _d, plan, _s in results:
        for i in plan.interfaces:
            for a in (i.address, i.address_v6):
                if a:
                    addrs[a] = {"node": {"id": fid("IpamIPAddress", a), "address": _v(a), "interface": {"node": {
                        "__typename": "InterfaceVirtual" if i.virtual else "InterfacePhysical", "name": _v(i.name),
                        "role": _v(i.role), "device": _rel(i.device)}}}}
        for a in [x for h in plan.attachments for x in (h.peer_address, h.peer_address_v6)] + \
                 [x for h in plan.l2vlans for x in (h.gateway_address, h.gateway_address_v6)]:
            if a:
                addrs[a] = {"node": {"id": fid("IpamIPAddress", a), "address": _v(a), "interface": {"node": None}}}
    vrfs = [{"node": {"id": fid("FabricVRF", o["name"]), "name": _v(o["name"]), "l3_vni": _v(o.get("l3_vni")),
                      "vrf_role": _v(o.get("vrf_role")), "description": _v(o.get("description")),
                      "sites": _many(o.get("sites") or [])}} for o in objects["FabricVRF"]]
    segs, pairs, atts, l2s = {}, {}, [], []
    for _n, _d, plan, _s in results:
        for s in plan.segments:
            segs[s.name] = (s, plan.pod, plan.site, False, ())
        for s in plan.stretched:
            segs[s.name] = (s, None, plan.site, True, s.pods)
        for p in plan.pairs:
            pairs[p.name] = {"node": {"id": fid("FabricEsiPair", p.name), "name": _v(p.name),
                                      "members": _many(p.members)}}
        for h in plan.attachments:
            atts.append({"node": {"id": fid("FabricAttachment", h.name), "name": _v(h.name), "vlan_id": _v(h.vlan_id),
                                  "switch_pair": _rel(h.pair), "vrf": _rel(h.vrf), "prefix": _rel(h.prefix, "prefix"),
                                  "prefix_v6": _rel(h.prefix_v6, "prefix"), "peer_devices": _many(h.peer_devices),
                                  "peer_address": _rel(h.peer_address, "address"),
                                  "peer_address_v6": _rel(h.peer_address_v6, "address"),
                                  "peer_asn": _rel(h.peer_asn, "asn"), "pod": _rel(plan.pod)}})
        for h in plan.l2vlans:
            l2s.append({"node": {"id": fid("FabricL2Vlan", h.name), "name": _v(h.name), "vlan_id": _v(h.vlan_id),
                                 "switch_pair": _rel(h.pair), "prefix": _rel(h.prefix, "prefix"),
                                 "prefix_v6": _rel(h.prefix_v6, "prefix"), "gateway_devices": _many(h.gateway_devices),
                                 "gateway_address": _rel(h.gateway_address, "address"),
                                 "gateway_address_v6": _rel(h.gateway_address_v6, "address"), "pod": _rel(plan.pod)}})
    segments = [{"node": {"id": fid("FabricSegment", name), "name": _v(name), "vlan_id": _v(s.vlan_id),
                          "l2_vni": _v(s.l2_vni), "stretched": _v(st), "vrf": _rel(s.vrf), "pod": _rel(pod),
                          "site": _rel(site), "prefix": _rel(s.prefix, "prefix"), "stretched_pods": _many(spans)}}
                for name, (s, pod, site, st, spans) in segs.items()]
    design = {k: _v(v) for k, v in objects["FabricDesign"][0].items() if not isinstance(v, dict)}
    extra = {"IpamIPAddress": list(addrs.values()), "FabricVRF": vrfs, "FabricSegment": segments,
             "FabricEsiPair": list(pairs.values()), "FabricAttachment": atts, "FabricL2Vlan": l2s}
    return extra, design


def device_replies(results, objects) -> list:
    """The device reply with the ASN and platform the views read (a stand-in has no platform)."""
    devices, _c, _p = replies_from_plans(results)
    plat = objects["DcimPlatform"][0]["name"]
    by = {dv.name: dv for _n, _d, plan, _s in results for dv in plan.devices}
    for e in devices:
        dv = by[e["node"]["name"]["value"]]
        e["node"]["asn"] = {"node": {"__typename": "FabricAutonomousSystem", "asn": _v(dv.asn)}}
        e["node"]["platform"] = _rel(plat if dv.model else None)
    return devices


def offline_reply(results=None, objects=None) -> tuple[tuple[list, list, list], dict, dict]:
    """((devices, cables, pods), extra, design) of the full scale planned offline, as the diagram queries return it:
    with each switch's device type and port map and the server-facing ports."""
    results = results or scale_plan.plan_all(ROOT / "objects", ROOT / "objects-scale")
    objects = objects or scale_plan.load_objects(ROOT / "objects", ROOT / "objects-scale")
    _d, cables, pods = replies_from_plans(results)
    devices = device_replies(results, objects)
    extra, design = view_replies(results, objects)
    types = {t["name"]: t for t in objects["DcimDeviceType"]}
    model_of = {dv.name: dv.model for _n, _d, plan, _s in results for dv in plan.devices}
    for e in devices:
        t = types.get(model_of[e["node"]["name"]["value"]])
        e["node"]["device_type"] = {"node": None} if t is None else {"node": {
            "__typename": "DcimDeviceType", "name": {"value": t["name"]}, "port_groups": {"value": t["port_groups"]},
            "port_map_verified": {"value": t["port_map_verified"]}}}
    extra["InterfacePhysical"] = [
        {"node": {"id": f"InterfacePhysical:{i.device}:{i.name}", "name": {"value": i.name},
                  "description": {"value": i.description}, "storm_control_multicast_pps": {"value": None},
                  "device": {"node": {"__typename": "x", "name": {"value": i.device}}}}}
        for _n, _d, plan, _s in results for i in plan.interfaces if i.role == "access"]
    return (devices, cables, pods), extra, design


@pytest.fixture(scope="module")
def setup():
    results = scale_plan.plan_all(ROOT / "objects", ROOT / "objects-scale")
    objects = scale_plan.load_objects(ROOT / "objects", ROOT / "objects-scale")
    (devices, cables, pods), extra, design = offline_reply(results, objects)
    fabric = model.parse(devices, cables, pods)
    v = views.parse_views(devices, extra, design)
    return {"results": results, "replies": (devices, cables, pods), "extra": extra, "design": design,
            "fabric": fabric, "views": v, "files": views.build_views(fabric, v)}


# ---------------------------------------------------------------- coverage

def test_every_view_builds_at_full_scale(setup):
    files, fabric, results = setup["files"], setup["fabric"], setup["results"]
    sites = views.sites(fabric)
    assert sorted(k for k in files if k.startswith("services/")) == sorted(f"services/{s}-{p}.dot" for s in sites
                                                                            for p in views.SERVICE_PARTS)
    assert sorted(k for k in files if k.startswith("management/")) == [f"management/{s}.dot" for s in sites]
    for h in fabric.halls():
        assert f"underlay/{h}.dot" in files and f"overlay/{h}.dot" in files
    assert fabric.pods[POD].hall == HALL and fabric.pods["DC2-BORDER"].hall == CENTRAL2
    server = [n for n, _d, plan, _s in results if plan.segments]
    assert server and all(f"tenancy/{p}.dot" in files for p in server)
    # every fabric cable is one eBGP session on its pod's underlay page
    fab = views.fabric_cables(fabric)
    edges = sum(sum(len(x) for x in views.edge_labels(files[f"underlay/{p}.dot"]).values())
                for p in fabric.pods if f"underlay/{p}.dot" in files)
    assert fab and edges == len(views._by_pair(fab))
    # every management address once
    mgmt = [i for _n, _d, plan, _s in results for i in plan.interfaces if i.role == "management" and i.address]
    text = "".join(files[f"management/{s}.dot"] for s in sites)
    assert all(text.count(f"  {i.address}") >= 1 for i in mgmt)


def _drop_line(text: str, pred) -> str:
    line = next(x for x in text.splitlines() if pred(x))
    return text.replace(line + "\n", "", 1)


def _twice(text: str, pred) -> str:
    line = next(x for x in text.splitlines() if pred(x))
    return text.replace(line, line + "\n" + line, 1)


def test_underlay_check(setup):
    fab, v, files = setup["fabric"], setup["views"], setup["files"]
    cs = [c for c in views.fabric_cables(fab) if c.pod == POD]
    good = files[f"underlay/{POD}.dot"]
    assert views.check_underlay(fab, v, POD, cs, good) == []
    is_node = lambda x: x.startswith('    "') and " -> " not in x  # noqa: E731
    is_edge = lambda x: " -> " in x and "invis" not in x  # noqa: E731
    assert views.check_underlay(fab, v, POD, cs, _drop_line(good, is_node)), "negative: missing device"
    assert views.check_underlay(fab, v, POD, cs, _twice(good, is_node)), "negative: device twice"
    assert views.check_underlay(fab, v, POD, cs, _drop_line(good, is_edge)), "negative: missing session"
    c = cs[0]
    line = next(x for x in good.splitlines() if x.startswith(f'  "{c.a.device}" -> "{c.b.device}"'))
    assert views.check_underlay(fab, v, POD, cs, good.replace(line, line.replace(c.b.interface, "x"))), \
        "negative: an interface not drawn"
    asn = str(v.asn[c.a.device])
    assert views.check_underlay(fab, v, POD, cs, good.replace(f"AS {asn}", "AS 1")), "negative: wrong ASN"


def test_overlay_check(setup):
    fab, v, files = setup["fabric"], setup["views"], setup["files"]
    cs = views.hall_fabric_cables(fab, CENTRAL2)
    gw = views.gateway_cables(fab, hall=CENTRAL2)
    good = files[f"overlay/{CENTRAL2}.dot"]
    assert gw, "the DCI circuits are in the reply"
    assert views.check_overlay(fab, v, CENTRAL2, cs, gw, good) == []
    gw_line = lambda x: " -> " in x and "EVPN gateway" in x  # noqa: E731
    assert views.check_overlay(fab, v, CENTRAL2, cs, gw, _drop_line(good, gw_line)), \
        "negative: a missing DCI gateway session"
    assert views.check_overlay(fab, v, CENTRAL2, cs, gw, good.replace("EVPN gateway (type-5)", "EVPN", 1)), \
        "negative: a gateway session drawn as a plain EVPN session"
    pod = files[f"overlay/{POD}.dot"]
    pcs = [c for c in views.fabric_cables(fab) if c.pod == POD]
    vtep = next(a for (d, i), a in v.addresses.items() if i == views.VTEP_LOOPBACK and d.startswith(POD))[0]
    assert views.check_overlay(fab, v, POD, pcs, [], pod.replace(f"VTEP Lo1 {vtep}", "VTEP Lo1 -")), \
        "negative: a VTEP address not drawn"
    lost = copy.deepcopy(v)
    lost.addresses[("NO-SUCH-DEVICE", views.VTEP_LOOPBACK)] = ["10.0.0.1/32"]
    with pytest.raises(ValueError, match="on no overlay page"):
        views.build_views(fab, lost, ("overlay",))


def test_tenancy_check(setup):
    fab, v, files = setup["fabric"], setup["views"], setup["files"]
    good = files[f"tenancy/{POD}.dot"]
    assert views.check_tenancy(fab, v, POD, good) == []
    seg = views.pod_segments(v, POD)[0]
    assert views.check_tenancy(fab, v, POD, _drop_line(good, lambda x: f'"seg:{seg.name}" [' in x)), \
        "negative: missing segment"
    assert views.check_tenancy(fab, v, POD, good.replace(views.l2_rt(seg), "RT 0:0")), "negative: wrong RT"
    stretched = [s for s in v.segments if s.stretched]
    assert stretched and all(f"seg:{s.name}" in files[f"tenancy/{p}.dot"] for s in stretched for p in s.pods)
    st = stretched[0]
    assert views.check_tenancy(fab, v, st.pods[0], files[f"tenancy/{st.pods[0]}.dot"].replace(
        ", ".join(st.pods), "-")), "negative: stretched pods not drawn"
    bad = copy.deepcopy(v)
    bad.segments.append(views.Segment("X", 1, 1, seg.vrf, "NO-SUCH-POD", None, None, False, ()))
    with pytest.raises(ValueError, match="not in the pod list"):
        views.build_views(fab, bad, ("tenancy",))


def test_services_check(setup):
    fab, v, files = setup["fabric"], setup["views"], setup["files"]
    good = files[f"services/{SITE}-firewalls.dot"]
    edge = files[f"services/{SITE}-edge.dot"]
    assert views.check_services(fab, v, SITE, "firewalls", good) == []
    assert views.check_services(fab, v, SITE, "edge", edge) == []
    att = v.attachments[0]
    assert views.check_services(fab, v, SITE, "firewalls", _drop_line(good, lambda x: f'"att:{att.name}" [' in x)), \
        "negative: missing attachment"
    vlan = views._l2_line(v.l2vlans[0])
    assert views.check_services(fab, v, SITE, "firewalls", good.replace(vlan, "-")), "negative: L2 VLAN not drawn"
    c = next(c for c in views.service_cables(fab, SITE) if v.addr(c.a.device, c.a.interface))
    assert views.check_services(fab, v, SITE, "edge", edge.replace(v.addr(c.a.device, c.a.interface)[0], "-")), \
        "negative: address not drawn"
    assert views.check_services(fab, v, SITE, "edge", _drop_line(edge, lambda x: f'"{c.a.device}" -> "{c.b.device}"'
                                                                 in x)), "negative: missing link"
    # every attachment and L2 VLAN on exactly one services page, every non-fabric border cable on one page
    pages = [files[f"services/{s}-{p}.dot"] for s in views.sites(fab) for p in views.SERVICE_PARTS]
    for a in v.attachments:
        assert sum(build.dot_nodes_edges(t)[0].count(f"att:{a.name}") for t in pages) == 1
    for x in v.l2vlans:
        assert sum(t.count(views._l2_line(x)) for t in pages) == 1
    dci = files[f"services/{SITE}-dci.dot"]
    assert views.check_services(fab, v, SITE, "dci", dci) == []
    assert "EVPN gateway" in dci and "DC2-BORDER-DCI1" in dci and "EVPN gateway" not in edge


def test_management_check(setup):
    fab, v, files = setup["fabric"], setup["views"], setup["files"]
    good = files[f"management/{SITE}.dot"]
    assert views.check_management(fab, v, SITE, good) == []
    dev, intf = next(k for k, r in v.intf_role.items() if r == "management" and fab.devices[k[0]].site == SITE)
    a = v.addr(dev, intf)[0]
    assert views.check_management(fab, v, SITE, good.replace(f"  {a}", "  -", 1)), "negative: missing address"
    assert "[gNMI]" in good and v.design["mgmt_vrf"] in good


# ---------------------------------------------------------------- agreement with the rendered configs

def test_pages_agree_with_the_rendered_configs(setup):
    """Route targets, anycast gateways, ASN and loopbacks drawn for the lab pod are what its configs carry."""
    files, v = setup["files"], setup["views"]
    ten = html.unescape(files[f"tenancy/{POD}.dot"])
    ovl = files[f"overlay/{POD}.dot"]
    checked = 0
    for cfg in sorted(EXPECTED.glob(f"{POD}-L[0-9].cfg")):
        text = cfg.read_text(encoding="utf-8")
        dev = cfg.stem
        rts = set(re.findall(r"route-target both (\S+)", text))
        l3 = set(re.findall(r"route-target import evpn (\S+)", text))
        gws = set(re.findall(r"ip address virtual (\S+)", text))
        assert rts and l3 and gws
        assert all(f"RT {x}" in ten for x in rts | l3), dev
        assert all(f"gateway {x}" in ten for x in gws), dev
        drawn_rts = set(re.findall(r"RT (\d+:\d+)", ten))
        assert drawn_rts == rts | l3, f"{dev}: drawn route targets differ from the config"
        asn = re.search(r"^router bgp (\d+)", text, re.M).group(1)
        assert str(v.asn[dev]) == asn and f"AS {asn}" in ovl
        assert v.addr(dev, views.LOOPBACK0)[0] in ovl and v.addr(dev, views.VTEP_LOOPBACK)[0] in ovl
        checked += 1
    assert checked >= 2


def test_route_servers_agree_with_the_rendered_configs(setup):
    """A device drawn as an EVPN route server (no VTEP loopback) keeps the next hop in its config; a VTEP does not."""
    text = "".join(t for k, t in setup["files"].items() if k.startswith("overlay/"))
    for dev, server in (("DC1-POD01-S1", True), ("DC1-SS1A", True), ("DC1-POD01-L1", False)):
        cfg = (EXPECTED / f"{dev}.cfg").read_text(encoding="utf-8")
        line = next(x for x in text.splitlines() if x.startswith(f'    "{dev}" ['))
        assert ("next-hop-unchanged" in cfg) == server == ("route server" in line), dev


# ---------------------------------------------------------------- coverage of the whole reply (holes found in review)

def _mutated(setup):
    return copy.deepcopy(setup["fabric"]), copy.deepcopy(setup["views"])


def test_peering_cable_on_a_server_pod_is_drawn(setup, monkeypatch):
    fab, v = _mutated(setup)
    i = next(n for n, c in enumerate(fab.cables) if c.pod == POD and views.fabric_cables(fab).count(c))
    c = fab.cables[i]
    fab.cables[i] = model.Cable(c.id, c.name, c.description, c.pod, model.End(c.a.device, c.a.interface, "peering"),
                                model.End(c.b.device, c.b.interface, "peering"))
    files = views.build_views(fab, v)
    assert any(f"A {c.a.interface}" in t for k, t in files.items() if k.startswith(f"services/{SITE}-"))
    orig = views.service_cables
    border_only = lambda f, s: [x for x in orig(f, s) if f.pods[x.pod].pod_class == "border"]  # noqa: E731
    monkeypatch.setattr(views, "service_cables", border_only)
    with pytest.raises(ValueError, match="not on the services page"):
        views.build_views(fab, v)                    # negative: a filter that drops it is caught by the run


def test_device_with_no_cables_fails_the_run(setup):
    fab, v = _mutated(setup)
    d = fab.devices[f"{POD}-L1"]
    fab.devices["DC1-POD01-X9"] = model.Device("DC1-POD01-X9", d.role, d.pod, d.hall, d.site, d.rack, d.rack_role)
    v.addresses[("DC1-POD01-X9", "Management1")] = ["10.200.1.250/24"]
    v.intf_role[("DC1-POD01-X9", "Management1")] = "management"
    with pytest.raises(ValueError, match="DC1-POD01-X9 is on no"):
        views.build_views(fab, v)


def test_vrf_no_dc_uses_fails_the_run(setup):
    fab, v = _mutated(setup)
    v.vrfs["ORPHAN"] = views.Vrf("ORPHAN", 59999, "tenant", None, ("DC9",))
    with pytest.raises(ValueError, match="VRF ORPHAN"):
        views.build_views(fab, v)


def test_device_without_management_address_fails_the_run(setup):
    fab, v = _mutated(setup)
    del v.addresses[(f"{POD}-L1", "Management1")]
    with pytest.raises(ValueError, match=f"{POD}-L1 has no management address"):
        views.build_views(fab, v)


def test_fabric_device_without_loopback_fails_the_run(setup):
    fab, v = _mutated(setup)
    del v.addresses[(f"{POD}-L1", views.LOOPBACK0)]
    with pytest.raises(ValueError, match=f"{POD}-L1 .*Loopback0"):
        views.build_views(fab, v)


def test_a_segment_filter_that_drops_stretched_segments_fails_the_run(setup, monkeypatch):
    fab, v = setup["fabric"], setup["views"]
    orig = views.pod_segments
    monkeypatch.setattr(views, "pod_segments", lambda vv, p: [s for s in orig(vv, p) if not s.stretched])
    with pytest.raises(ValueError, match="segment .* not on the tenancy page"):
        views.build_views(fab, v)


def test_an_overlay_filter_that_drops_a_session_fails_the_run(setup, monkeypatch):
    fab, v = setup["fabric"], setup["views"]
    orig = views._ov_sessions
    gone = (f"{POD}-L1", f"{POD}-S1")
    monkeypatch.setattr(views, "_ov_sessions", lambda f, c, g: {k: x for k, x in orig(f, c, g).items() if k != gone})
    with pytest.raises(ValueError, match=f"EVPN session {gone[0]} - {gone[1]} on no overlay page"):
        views.build_views(fab, v)
    monkeypatch.setattr(views, "_ov_sessions", lambda f, c, g: {k: "EVPN" for k in orig(f, c, g)})
    with pytest.raises(ValueError, match="EVPN gateway session .* on no overlay page"):
        views.build_views(fab, v)


def test_services_labels_are_short_and_legible(setup):
    for s in views.sites(setup["fabric"]):
        for part in views.SERVICE_PARTS:
            page = setup["files"][f"services/{s}-{part}.dot"]
            assert "fontsize=8," in page.splitlines()[4]
            for (a, b), labels in views.edge_labels(page).items():
                assert all(a not in x and b not in x for x in labels), (a, b)


def test_dmz_switch_without_bgp_shows_no_asn(setup):
    page = setup["files"][f"services/{SITE}-firewalls.dot"]
    cfg = (EXPECTED / "DC1-BORDER-DMZ1.cfg").read_text(encoding="utf-8")
    line = next(x for x in page.splitlines() if x.startswith('    "DC1-BORDER-DMZ1" ['))
    assert "router bgp" not in cfg and "AS " not in line


# ---------------------------------------------------------------- determinism, fetch and CLI

def test_deterministic(setup):
    devices, cables, pods = (copy.deepcopy(r) for r in setup["replies"])
    extra = copy.deepcopy(setup["extra"])
    rnd = random.Random(11)
    for r in (devices, cables, pods, *extra.values()):
        rnd.shuffle(r)
    again = views.build_views(model.parse(devices, cables, pods), views.parse_views(devices, extra, setup["design"]))
    assert again == setup["files"]
    for rel in GOLDEN_KEYS:
        assert (GOLDEN / rel.replace("/", "__")).read_text(encoding="utf-8") == setup["files"][rel], rel


class ViewClient(FakeClient):
    def __init__(self, setup, **kw):
        super().__init__(setup["replies"], **kw)
        self.data.update(setup["extra"])
        self.design = setup["design"]

    def execute_graphql(self, query, variables, branch_name=None):
        r = super().execute_graphql(query, variables, branch_name)
        if "FabricDesign(" in query and r["FabricDesign"]["edges"]:
            r["FabricDesign"]["edges"][0]["node"] = {**self.design, **r["FabricDesign"]["edges"][0]["node"]}
        return r


def test_fetch_views_pages_every_kind(setup):
    c = ViewClient(setup)
    base, extra, design = fetch.fetch_views(c, None, "qdesign")
    assert [len(x) for x in base] == [len(x) for x in setup["replies"]]
    assert {k: len(e) for k, e in extra.items()} == {k: len(e) for k, e in setup["extra"].items()}
    assert design["mgmt_vrf"] == setup["design"]["mgmt_vrf"]
    with pytest.raises(fetch.FetchError, match="count"):
        fetch.fetch_views(ViewClient(setup, count_off=1), None, "qdesign")
    for path in fetch.VIEW_QUERIES.values():
        assert path.exists() and "count" in path.read_text(encoding="utf-8")


def test_cli_views(setup, monkeypatch, tmp_path):
    monkeypatch.setattr(fetch, "sdk_client", lambda: ViewClient(setup))
    assert cli_main(["--design", "qdesign", "--out", str(tmp_path / "bad"), "--view", "tenancy", "--pod", "NO-SUCH",
                     "--no-svg"]) == 1                                       # negative
    assert cli_main(["--design", "qdesign", "--out", str(tmp_path / "all"), "--no-svg"]) == 0
    got = {p.parent.name for p in (tmp_path / "all").rglob("*.dot")}
    assert got >= {"pods", "halls", *views.VIEWS}
    assert (tmp_path / "all" / "physical" / "cables" / f"{POD}.csv").exists()
    if shutil.which("dot") is None:
        pytest.skip("Graphviz dot not installed: SVG render not checked")
    assert cli_main(["--design", "qdesign", "--out", str(tmp_path / "one"), "--view", "tenancy", "--pod", POD]) == 0
    svg = html.unescape((tmp_path / "one" / "tenancy" / f"{POD}.svg").read_text(encoding="utf-8"))
    assert "<svg" in svg and all(f"<title>seg:{s.name}</title>" in svg for s in views.pod_segments(setup["views"], POD))


def test_saved_reply_rebuilds_the_same_files(setup, monkeypatch, tmp_path):
    monkeypatch.setattr(fetch, "sdk_client", lambda: ViewClient(setup))
    reply = tmp_path / "reply.json"
    assert cli_main(["--design", "qdesign", "--out", str(tmp_path / "live"), "--no-svg", "--save-reply",
                     str(reply)]) == 0
    monkeypatch.setattr(fetch, "sdk_client", lambda: pytest.fail("--from-reply must not read Infrahub"))
    assert cli_main(["--design", "qdesign", "--out", str(tmp_path / "off"), "--no-svg", "--from-reply",
                     str(reply)]) == 0
    live = {p.relative_to(tmp_path / "live"): p.read_bytes() for p in (tmp_path / "live").rglob("*") if p.is_file()}
    off = {p.relative_to(tmp_path / "off"): p.read_bytes() for p in (tmp_path / "off").rglob("*") if p.is_file()}
    assert live and live == off
    assert len([p for p in live if p.suffix == ".dot"]) > 100
    reply.write_text("{}", encoding="utf-8")
    assert cli_main(["--design", "qdesign", "--out", str(tmp_path / "bad"), "--no-svg", "--from-reply",
                     str(reply)]) == 1                                       # negative: a broken file is refused


def _regenerate() -> None:
    results = scale_plan.plan_all(ROOT / "objects", ROOT / "objects-scale")
    objects = scale_plan.load_objects(ROOT / "objects", ROOT / "objects-scale")
    _d, cables, pods = replies_from_plans(results)
    devices = device_replies(results, objects)
    extra, design = view_replies(results, objects)
    files = views.build_views(model.parse(devices, cables, pods), views.parse_views(devices, extra, design))
    for rel in GOLDEN_KEYS:
        (GOLDEN / rel.replace("/", "__")).write_text(files[rel], encoding="utf-8")
        print(f"written: {GOLDEN / rel.replace('/', '__')}")


if __name__ == "__main__":
    _regenerate()
    sys.exit(0)
