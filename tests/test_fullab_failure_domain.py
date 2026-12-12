"""Offline tests of the lab pod failure-domain tests.

Plan: every name, VRF, VNI, MAC, address and capture interface comes from the rendered configs (tests/expected-configs
for pod DC1-POD01, tests/fixtures/fullab/configs for DC1-POD02, rendered by the repo's fixture builder) and the lab
topology input fixture. Verdicts: EOS replies are recorded-shape fixtures (tests/fixtures/fullab/*.json; shapes per the
real cEOS 4.36.2F replies in tests/fixtures/checks/real and the ANTA-documented EVPN route shape); pcaps are built here
byte by byte (libpcap, Ethernet, IPv4, UDP, VXLAN RFC 7348). Every assertion passes on the fixture and fails on its
own negative.
"""
from __future__ import annotations

import copy
import json
import shutil
import struct
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from lab.eos_transport import CommandError  # noqa: E402
from lab.fullab import failure_domain as F  # noqa: E402

FX = ROOT / "tests/fixtures/fullab"
LAB = F.load_lab()
TOPO = json.loads((FX / "lab_topology_input.json").read_text())


def fx(name: str) -> dict:
    return json.loads((FX / name).read_text())


@pytest.fixture(scope="module")
def cfgdir(tmp_path_factory):
    d = tmp_path_factory.mktemp("cfg")
    for n in ("L1", "S1", "S2", "S3", "S4"):
        shutil.copy(ROOT / f"tests/expected-configs/DC1-POD01-{n}.cfg", d)
    for p in (FX / "configs").glob("*.cfg"):
        shutil.copy(p, d)
    return d


@pytest.fixture(scope="module")
def plan(cfgdir):
    return F.build_plan(F.load_configs(cfgdir), TOPO, LAB)


# ---------------------------------------------------------------- pcap builder (test side)

def _mac(s):
    return bytes(int(x, 16) for x in s.split(":"))


def _ip(s):
    return bytes(int(x) for x in s.split("."))


def eth(dst, src, payload, et=0x0800):
    return _mac(dst) + _mac(src) + struct.pack("!H", et) + payload


def ipv4(src, dst, ttl, proto, payload):
    return struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(payload), 1, 0, ttl, proto, 0, _ip(src), _ip(dst)) + payload


def icmp(t=8):
    return struct.pack("!BBHHH", t, 0, 0, 7, 1) + b"x" * 16


def vxlan(vni, inner, port=4789):
    vx = struct.pack("!B3s3sB", 0x08, b"\0\0\0", vni.to_bytes(3, "big"), 0)
    return struct.pack("!HHHH", 49152, port, 8 + len(vx) + len(inner), 0) + vx + inner


def pcap(frames):
    out = struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1)
    for f in frames:
        out += struct.pack("<IIII", 0, 0, len(f), len(f)) + f
    return out


HOST_A_MAC, HOST_B_MAC, SPINE_MAC, L1_PHY = "02:42:ac:00:00:0a", "02:42:ac:00:00:0b", "00:1c:73:5f:00:01", "00:1c:73:a1:10:03"
LEAF_B_SYSMAC = "00:1c:73:b1:00:05"  # tests/fixtures/fullab/show_version_DC1-POD02-L1.json systemMacAddress


def frames(plan, *, ttl_a=None, dmac_a=None, vni=None, outer_dst="10.64.191.5", isrc=None, idst=None, ittl=None,
           ttl_b=None, smac_b=None, uplink="Ethernet50/1", n=5):
    a, b = plan["host_a"]["ip"], plan["host_b"]["ip"]
    ttl0 = plan["ttl0"]
    inner = eth(idst or "00:1c:73:b1:00:05", isrc or "00:1c:73:a1:00:05", ipv4(a, b, ittl or ttl0 - 1, 1, icmp()))
    up = eth(SPINE_MAC, L1_PHY, ipv4(plan["leaf_a_vtep"], outer_dst, 64, 17, vxlan(vni or plan["l3vni"], inner)))
    return {
        "host_a": pcap([eth(dmac_a or plan["vrmac_a"], HOST_A_MAC, ipv4(a, b, ttl_a or ttl0, 1, icmp()))] * n
                       + [eth(HOST_A_MAC, plan["vrmac_a"], ipv4(b, a, 61, 1, icmp(0)))]),
        **{f"uplink {i}": pcap([up] * n if i == uplink else []) for i in plan["uplinks"]},
        # EOS never sources a frame from the virtual-router MAC: host B's leaf routes the last hop from its system MAC
        "host_b": pcap([eth(HOST_B_MAC, smac_b or LEAF_B_SYSMAC, ipv4(a, b, ttl_b or ttl0 - 2, 1, icmp()))] * n),
    }


def t1_phase(**kw):
    p = {"ping": {"sent": 5, "received": 5}, "host_b_mac": HOST_B_MAC,
         "warm": {"host_b_route_on": ["DC1-POD02-L2", "DC1-POD02-L3"], "missing": []},
         "show_version": {d: fx(f"show_version_{d}.json") for d in ("DC1-POD01-L1", "DC1-POD02-L1", "DC1-POD02-L3")},
         "type5_paths": F.evpn_paths(fx("evpn_type5.json"))}
    p.update(kw)
    return p


def t2_phase(routes=None, rtc=None):
    return {"plain": {"summary": fx("evpn_summary.json"), "routes": routes or fx("evpn_all.json")},
            "rtc": rtc if rtc is not None else {"error": "CommandError: eAPI error 1002: invalid command"}}


def t3_phase(**kw):
    p = {n: fx(f"routes_{n}.json") for n in ("leaf_a_before", "leaf_a_after", "control_before", "control_after")}
    p["pre_clean"] = {"cleared_on": "DC1-POD02-L1", "left_on_control": []}
    p.update(kw)
    return p


def rows_of(rows):
    return {n: (r, d) for n, r, d in rows}


def result(rows, prefix):
    hits = [(r, d) for n, (r, d) in rows_of(rows).items() if n.startswith(prefix)]
    assert len(hits) == 1, f"one row named {prefix!r} expected, got {hits}"
    return hits[0][0]


# ---------------------------------------------------------------- plan

def test_plan_values_come_from_the_rendered_configs(plan, cfgdir):
    a = (cfgdir / "DC1-POD01-L1.cfg").read_text()
    b = (cfgdir / "DC1-POD02-L1.cfg").read_text()
    assert f"   vxlan vrf {plan['vrf']} vni {plan['l3vni']}" in a and f"   vxlan vrf {plan['vrf']} vni {plan['l3vni']}" in b
    assert f"   vxlan udp-port {plan['udp_port']}" in a
    assert F.mac(next(ln.split()[-1] for ln in a.splitlines() if ln.startswith("ip virtual-router mac-address"))) == plan["vrmac_a"]
    assert f"   ip address virtual {plan['host_a']['gw']}/{plan['host_a']['prefixlen']}" in a
    assert f"   ip address virtual {plan['host_b']['gw']}/{plan['host_b']['prefixlen']}" in b
    assert f"   ip address {plan['leaf_a_vtep']}/32" in a
    for rt in plan["vrf_rts"]:
        assert f"      route-target import evpn {rt}" in a
    assert plan["pod_a"] == "DC1-POD01" and plan["pod_b"] == "DC1-POD02"
    assert plan["host_a"]["lacp"] and plan["host_a"]["dev"] == f"{LAB['host_bond']}.{plan['host_a']['vlan']}"
    assert plan["control_leaf"] == "DC1-POD02-L3" and plan["spines_a"] == [f"DC1-POD01-S{i}" for i in (1, 2, 3, 4)]
    assert plan["targets"]["DC1-POD01-L1"] == "192.0.2.11" and plan["container_prefix"] == "clab-fullabpods-"


def test_plan_uplinks_map_to_clab_interfaces(plan):
    ifs = TOPO["models"]["LEAF-MODEL"]["interfaces"]
    assert plan["uplinks"] == {i: f"eth{ifs.index(i) + 1}" for i in ("Ethernet49/1", "Ethernet50/1", "Ethernet51/1", "Ethernet52/1")}


def test_plan_host_addresses_inside_the_subnet_and_not_the_gateway(plan):
    for h in (plan["host_a"], plan["host_b"]):
        assert h["ip"] != h["gw"] and h["ip"].rsplit(".", 1)[0] == h["gw"].rsplit(".", 1)[0]
    assert len(plan["host_b"]["added"]) == LAB["added_hosts"] and plan["host_b"]["ip"] not in plan["host_b"]["added"]


def test_plan_vrf_option_is_checked(cfgdir):
    cf = F.load_configs(cfgdir)
    assert F.build_plan(cf, TOPO, LAB, vrf="PROD")["l3vni"] == 50001
    with pytest.raises(ValueError, match="not usable"):
        F.build_plan(cf, TOPO, LAB, vrf="NOPE")


def test_plan_refuses_a_host_with_two_leaf_links(cfgdir):
    t = copy.deepcopy(TOPO)
    t["links"].append({"a": {"node": "DC1-POD01-L1", "interface": "Ethernet2"}, "b": {"node": "DC1-POD01-H1", "interface": "eth2"}})
    with pytest.raises(ValueError, match="want one link"):
        F.build_plan(F.load_configs(cfgdir), t, LAB)


def test_plan_refuses_an_offset_outside_the_subnet(cfgdir):
    lab = dict(LAB, host_offset=300)
    with pytest.raises(ValueError, match="not a free host"):
        F.build_plan(F.load_configs(cfgdir), TOPO, lab)


def test_plan_stretched_rts_come_from_the_spine_extcommunity_list(cfgdir, tmp_path):
    for p in cfgdir.glob("*.cfg"):
        shutil.copy(p, tmp_path)
    shutil.copy(ROOT / "tests/expected-configs/DC1-POD01-S1-STRETCHED.cfg", tmp_path / "DC1-POD01-S1.cfg")
    p = F.build_plan(F.load_configs(tmp_path), TOPO, LAB)
    text = (tmp_path / "DC1-POD01-S1.cfg").read_text()
    assert p["stretched_rts"] and all(f" permit rt {rt}" in text for rt in p["stretched_rts"])


# ---------------------------------------------------------------- T1

def t1(plan, pk=None, **kw):
    return F.t1_rows(plan, t1_phase(**kw), pk or frames(plan))


def test_t1_all_pass_on_the_fixture(plan):
    rows = t1(plan)
    bad = [r for r in rows if r[1] == "FAIL"]
    assert not bad, bad
    assert result(rows, "T1 path") == "RECORD"


T1_NEG = [
    ("T1 ping", {"ping": {"sent": 5, "received": 4}}, {}),
    ("T1 host A sends", {}, {"ttl_a": 63}),
    ("T1 host A sends", {}, {"dmac_a": "00:1c:73:a1:00:05"}),
    ("T1 echo requests seen", {}, {"uplink": "none"}),
    ("T1 VXLAN VNI", {}, {"vni": 50001}),
    ("T1 outer src", {}, {"outer_dst": "10.64.191.9"}),
    ("T1 inner src MAC", {}, {"isrc": "00:1c:73:a1:00:06"}),
    ("T1 inner dst MAC", {}, {"idst": "00:1c:73:b1:00:07"}),
    ("T1 inner TTL", {}, {"ittl": 62}),
    ("T1 host B receives", {}, {"ttl_b": 61}),
    ("T1 host B frame", {}, {"smac_b": "02:00:00:00:00:aa"}),
    ("T1 host B frame", {}, {"smac_b": "00:1c:73:b1:00:07"}),
    ("T1 host B /32", {"warm": {"host_b_route_on": ["DC1-POD02-L2"], "missing": ["DC1-POD02-L3"]}}, {}),
    ("T1 host B /32", {"warm": {}}, {}),
    ("T1 host B frame", {"host_b_mac": "02:42:ac:00:00:0c"}, {}),
]


@pytest.mark.parametrize("name,phase,frame", T1_NEG, ids=[f"{n}-{i}" for i, (n, _, _) in enumerate(T1_NEG)])
def test_t1_negative(plan, name, phase, frame):
    assert result(F.t1_rows(plan, t1_phase(**phase), frames(plan, **frame)), name) == "FAIL"


def test_t1_router_mac_community_negative(plan):
    t5 = fx("evpn_type5.json")
    for r in t5["evpnRoutes"].values():
        for p in r["evpnRoutePaths"]:
            p["routeDetail"]["extCommunities"] = [s if not s.startswith("EvpnRouterMac:") else "EvpnRouterMac:00:1c:73:ee:ee:ee"
                                                  for s in p["routeDetail"]["extCommunities"]]
    rows = F.t1_rows(plan, t1_phase(type5_paths=F.evpn_paths(t5)), frames(plan))
    assert result(rows, "T1 EvpnRouterMac") == "FAIL"
    assert result(t1(plan), "T1 EvpnRouterMac") == "PASS"


def test_t1_router_mac_community_absent_is_recorded(plan):
    assert result(t1(plan, type5_paths=[]), "T1 EvpnRouterMac") == "RECORD"


def test_t1_tunnel_to_another_pod_b_leaf_expects_one_more_hop(plan):
    pk = frames(plan, outer_dst="10.64.191.7", idst="00:1c:73:b1:00:07", ttl_b=plan["ttl0"] - 3)
    rows = F.t1_rows(plan, t1_phase(), pk)
    assert not [r for r in rows if r[1] == "FAIL"], rows
    assert "DC1-POD02-L3" in rows_of(rows)["T1 path"][1] and "re-routes" in rows_of(rows)["T1 path"][1]
    pk = frames(plan, outer_dst="10.64.191.7", idst="00:1c:73:b1:00:07", ttl_b=plan["ttl0"] - 2)
    assert result(F.t1_rows(plan, t1_phase(), pk), "T1 host B receives") == "FAIL"


def test_pcap_decoder_reads_vlan_tags_and_vxlan(plan):
    inner = eth("00:00:00:00:00:02", "00:00:00:00:00:01", ipv4("10.0.0.1", "10.0.0.2", 9, 1, icmp()))
    tagged = eth("00:00:00:00:00:03", "00:00:00:00:00:04", struct.pack("!HH", 100, 0x0800)
                 + ipv4("1.1.1.1", "2.2.2.2", 5, 17, vxlan(77, inner)), et=0x8100)
    (lt, f), = F.read_pcap(pcap([tagged]))
    d = F.decode(f, lt, 4789)
    assert d["vlans"] == [100] and d["vxlan"]["vni"] == 77 and d["vxlan"]["inner"]["ip"]["ttl"] == 9
    assert F.decode(f, lt, 4790).get("vxlan") is None
    with pytest.raises(ValueError, match="not a pcap"):
        F.read_pcap(b"\0" * 24)


# ---------------------------------------------------------------- T2

def test_t2_pass_on_the_fixture(plan):
    rows = F.t2_rows(plan, t2_phase())
    assert not [r for r in rows if r[1] == "FAIL"], rows
    rec = rows_of(rows)["T2 plain: received / importable / not importable"][1]
    assert rec.startswith("18 / 18 / 0"), rec
    assert result(rows, "T2 route-target constraint") == "RECORD"


def test_t2_negative_nothing_received(plan):
    r = fx("evpn_all.json")
    r["evpnRoutes"] = {k: v for k, v in r["evpnRoutes"].items() if "10.64.126.5:" in k}
    assert result(F.t2_rows(plan, t2_phase(r)), "T2 pod A leaf receives") == "FAIL"


def _leak(rt):
    r = fx("evpn_all.json")
    r["evpnRoutes"]["RD: 10.64.190.5:1500 mac-ip 001c.7300.0b01 10.64.168.10"] = {
        "routeKeyDetail": {"rd": "10.64.190.5:1500", "nlriType": "mac-ip"},
        "evpnRoutePaths": [{"nextHop": "10.64.191.5", "routeDetail": {"extCommunities": [f"Route-Target-AS:{rt}", "Route-Target-AS:50022:50022"]}}]}
    return r


def test_t2_negative_pod_b_type2_leak(plan):
    assert result(F.t2_rows(plan, t2_phase(_leak("1500:1021500"))), "T2 no DC1-POD02 type-2") == "FAIL"


def test_t2_stretched_type2_is_allowed(plan):
    p = dict(plan, stretched_rts=["1500:1021500"])
    assert result(F.t2_rows(p, t2_phase(_leak("1500:1021500"))), "T2 no DC1-POD02 type-2") == "PASS"


def test_t2_negative_no_pod_b_type5(plan):
    r = fx("evpn_all.json")
    r["evpnRoutes"] = {k: v for k, v in r["evpnRoutes"].items() if "10.64.190." not in k}
    assert result(F.t2_rows(plan, t2_phase(r)), "T2 DC1-POD02 type-5") == "FAIL"


def test_t2_plain_reply_without_route_detail_is_unreadable_not_zero(plan):
    # seen in the lab: `show bgp evpn` (no detail) on cEOS 4.36.2F has no routeDetail, so no RT was read and T2 counted 0 type-5
    r = fx("evpn_all.json")
    for v in r["evpnRoutes"].values():
        for p in v["evpnRoutePaths"]:
            p.pop("routeDetail", None)
    with pytest.raises(ValueError, match="without routeDetail"):
        F.t2_rows(plan, t2_phase(r))
    assert F.EVPN_ROUTES == "show bgp evpn detail"


def test_t2_rtc_counts_are_recorded(plan):
    r = fx("evpn_all.json")
    r["evpnRoutes"]["RD: 10.64.190.5:9 ip-prefix 10.99.0.0/24"] = {
        "routeKeyDetail": {"rd": "10.64.190.5:9", "nlriType": "ip-prefix"},
        "evpnRoutePaths": [{"nextHop": "10.64.191.5", "routeDetail": {"extCommunities": ["Route-Target-AS:9:9"]}}]}
    rows = rows_of(F.t2_rows(plan, t2_phase(r, {"routes": fx("evpn_all.json")})))
    assert rows["T2 plain: received / importable / not importable"][1].startswith("19 / 18 / 1")
    assert rows["T2 rt-membership: received / importable / not importable"] == (
        "RECORD", "18 / 18 / 0 (plain 19 / 18 / 1); expectation: not importable falls to 0")


# ---------------------------------------------------------------- T3

def test_t3_with_no_added_host_fails_never_passes_vacuously(plan, cfgdir):
    empty = {**plan, "host_b": {**plan["host_b"], "added": []}}
    rows = rows_of(F.t3_rows(empty, t3_phase()))
    assert rows["T3 control DC1-POD02-L3: added host /32s absent before"][0] == "FAIL"
    assert rows["T3 control DC1-POD02-L3: added host /32s learned over EVPN after"][0] == "FAIL"
    assert {r for r, _ in rows.values()} == {"FAIL"}                                     # every T3 row
    for bad in (0, -1):
        with pytest.raises(ValueError, match="added_hosts"):
            F.build_plan(F.load_configs(cfgdir), TOPO, {**LAB, "added_hosts": bad})


def test_t3_pass_on_the_fixture(plan):
    rows = F.t3_rows(plan, t3_phase())
    assert all(r == "PASS" for _, r, _ in rows), rows


def _add(doc, prefixes, vrf="CITRIX"):
    d = copy.deepcopy(doc)
    for p in prefixes:
        d["vrfs"][vrf]["routes"][p] = {"routeType": "eBGP", "vias": [{"vtepAddr": "10.64.191.5"}]}
    return d


def test_t3_negative_control_had_them_before(plan):
    ph = t3_phase(control_before=_add(fx("routes_control_before.json"), [f"{plan['host_b']['added'][0]}/32"]))
    assert result(F.t3_rows(plan, ph), "T3 control DC1-POD02-L3: added host /32s absent before") == "FAIL"


def test_t3_negative_control_did_not_learn(plan):
    d = fx("routes_control_after.json")
    del d["vrfs"]["CITRIX"]["routes"][f"{plan['host_b']['added'][-1]}/32"]
    assert result(F.t3_rows(plan, t3_phase(control_after=d)), "T3 control DC1-POD02-L3: added host /32s learned") == "FAIL"


def test_t3_negative_pod_a_leaf_changed(plan):
    ph = t3_phase(leaf_a_after=_add(fx("routes_leaf_a_after.json"), ["10.64.104.30/32"]))
    rows = F.t3_rows(plan, ph)
    assert result(rows, "T3 DC1-POD01-L1: VRF CITRIX /32 set unchanged") == "FAIL"
    assert result(rows, "T3 DC1-POD01-L1: no DC1-POD02 host") == "PASS"


def test_t3_negative_pod_b_host_route_on_pod_a_leaf(plan):
    hb = [f"{plan['host_b']['ip']}/32"]
    ph = t3_phase(leaf_a_before=_add(fx("routes_leaf_a_before.json"), hb), leaf_a_after=_add(fx("routes_leaf_a_after.json"), hb))
    rows = F.t3_rows(plan, ph)
    assert result(rows, "T3 DC1-POD01-L1: no DC1-POD02 host") == "FAIL"
    assert result(rows, "T3 DC1-POD01-L1: VRF CITRIX /32 set unchanged") == "PASS"


# ---------------------------------------------------------------- verdict, run dir, CLI

def write_run(out: Path, plan: dict, ph: dict | None = None, pk: dict | None = None):
    out.mkdir(parents=True, exist_ok=True)
    (out / "plan.json").write_text(json.dumps(plan))
    pk = pk if pk is not None else frames(plan)
    t1p = t1_phase(pcaps={})
    for k, data in pk.items():
        rel = f"pcap/{k.replace(' ', '_').replace('/', '_')}.pcap"
        (out / rel).parent.mkdir(exist_ok=True)
        (out / rel).write_bytes(data)
        t1p["pcaps"][k] = rel
    (out / "phases.json").write_text(json.dumps(ph or {"T1": t1p, "T2": t2_phase(), "T3": t3_phase()}))


def test_verdict_pass_and_cli(plan, tmp_path, capsys):
    write_run(tmp_path, plan)
    assert F.main(["verdict", "--out", str(tmp_path)]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[-1] == "RESULT: PASS" and "RESULT T1: PASS" in out and "RESULT T3: PASS" in out
    assert all(ln.startswith(("SUMMARY: PASS ", "SUMMARY: RECORD ", "RESULT")) for ln in out)


def test_verdict_one_fail_fails_the_result(plan, tmp_path):
    write_run(tmp_path, plan, pk=frames(plan, vni=50001))
    lines, ok = F.judge(tmp_path)
    assert not ok and "RESULT T1: FAIL" in lines and "RESULT T2: PASS" in lines and lines[-1] == "RESULT: FAIL"


def test_verdict_errored_phase_and_record_only_fail():
    lines, ok = F.verdict({"T2": [F.row("x", None, "observed")]})
    assert not ok and lines[-1] == "RESULT: FAIL"


def test_verdict_errored_phase_is_fail(plan, tmp_path):
    write_run(tmp_path, plan, ph={"T3": {"error": "RuntimeError: x"}})
    lines, ok = F.judge(tmp_path)
    assert not ok and "SUMMARY: FAIL T3 run completed: RuntimeError: x" in lines


def test_cli_plan_writes_plan(cfgdir, tmp_path, capsys):
    assert F.main(["plan", "--configs-dir", str(cfgdir), "--topology", str(FX / "lab_topology_input.json"),
                   "--out", str(tmp_path)]) == 0
    assert json.loads((tmp_path / "plan.json").read_text())["vrf"] == "CITRIX"
    assert F.main(["plan", "--configs-dir", str(cfgdir), "--topology", str(FX / "lab_topology_input.json"),
                   "--out", str(tmp_path), "--vrf", "NOPE"]) == 2


# ---------------------------------------------------------------- live helpers with fakes

class FakeEapi:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def run(self, node, cmds, fmt="json"):
        self.calls.append((node, cmds))
        r = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(r, Exception):
            raise r
        return [r]


def _clock():
    t = [0.0]
    return (lambda: t[0]), (lambda s: t.__setitem__(0, t[0] + s))


def test_wait_evpn_ready_polls_bgp_inactive_then_established():
    inactive = CommandError(1000, "could not run command", 1, "show bgp evpn summary")
    t = FakeEapi([inactive, inactive, fx("evpn_summary.json")])
    now, sleep = _clock()
    r = F.wait_evpn_ready(t, "L", ["10.64.126.1", "10.64.126.2"], LAB, now, sleep)
    assert r["ok"] and r["inactive_replies"] == 2 and r["ready_s"] == 2 * LAB["poll_s"]


def test_wait_evpn_ready_negative_peer_never_up():
    s = fx("evpn_summary.json")
    s["vrfs"]["default"]["peers"]["10.64.126.2"]["peerState"] = "Active"
    now, sleep = _clock()
    r = F.wait_evpn_ready(FakeEapi([s]), "L", ["10.64.126.1", "10.64.126.2"], LAB, now, sleep)
    assert not r["ok"] and "10.64.126.2" in r["detail"]


def test_warm_host_b_waits_for_the_host_route_on_every_serving_leaf_but_its_own(plan):
    hb = f"{plan['host_b']['ip']}/32"
    cold = {"vrfs": {plan["vrf"]: {"routes": {}}}}
    warm = {"vrfs": {plan["vrf"]: {"routes": {hb: {"routeType": "eBGP"}}}}}
    n = len(set(plan["vtep_dev"].values()) - {plan["leaf_b"]})
    t = FakeEapi([cold] * n + [warm])
    dk = FakeDocker("", gw="GW-OK")
    r = F.warm_host_b(t, dk, plan, dict(LAB, settle_s=1000, poll_s=0))
    assert r["missing"] == [] and plan["leaf_b"] not in r["host_b_route_on"] and r["gateway_replies"] == 2
    assert [x for x in dk.ran if plan["host_b"]["gw"] in x[1]] and all(x[0] == plan["host_b"]["name"] for x in dk.ran)
    assert all(c == [f"show ip route vrf {plan['vrf']}"] for _, c in t.calls)
    r = F.warm_host_b(FakeEapi([cold]), FakeDocker(""), plan, dict(LAB, settle_s=0, poll_s=0))
    assert r["host_b_route_on"] == [] and len(r["missing"]) == n


def test_warm_host_b_keeps_pinging_until_the_gateway_answers(plan):
    # seen in a lab run: the one warm-up ping ran before host B's LACP bundle was up and was lost; the wait must not end
    # while host B has never reached its gateway, even if the routes look complete
    hb = f"{plan['host_b']['ip']}/32"
    warm = {"vrfs": {plan["vrf"]: {"routes": {hb: {"routeType": "eBGP"}}}}}
    dk = FakeDocker("", gw=["", "", "GW-OK"])
    r = F.warm_host_b(FakeEapi([warm]), dk, plan, dict(LAB, settle_s=1000, poll_s=0))
    assert r["gateway_replies"] == 1 and len([x for x in dk.ran if plan["host_b"]["gw"] in x[1]]) == 3


class FakeDocker:
    def __init__(self, routes, gw=""):
        self.routes, self.ran, self.gw = routes, [], gw

    def sh(self, node, script, timeout=120, check=True):
        self.ran.append((node, script))
        if "GW-OK" in script:
            return (self.gw.pop(0) if len(self.gw) > 1 else self.gw[0]) if isinstance(self.gw, list) else self.gw
        if script.startswith("ip -4 route show default"):
            return self.routes
        if script.startswith("iptables -S"):
            return "-P INPUT DROP\n-P INPUT DROP\n"
        return ""


def test_lab_flags_accept_input_and_delete_only_mgmt_default_routes(plan):
    dk = FakeDocker("default via 192.0.2.1 dev eth0 \ndefault via 10.9.9.9 dev et49_1 proto bgp\n")
    rec = F.lab_flags(dk, dict(plan, ceos=["X"]), LAB)
    cmds = [s for _, s in dk.ran]
    assert "iptables -P INPUT ACCEPT && ip6tables -P INPUT ACCEPT" in cmds
    assert "ip -4 route del default via 192.0.2.1 dev eth0" in cmds
    assert not any("et49_1" in c and "del" in c for c in cmds)
    assert rec["X"]["input_before"].startswith("-P INPUT DROP")
    off = dict(LAB, lab_flags={"ceos_input_accept": False, "ceos_delete_docker_default": False})
    dk2 = FakeDocker("default via 192.0.2.1 dev eth0\n")
    F.lab_flags(dk2, dict(plan, ceos=["X"]), off)
    assert dk2.ran == []


# ---------------------------------------------------------------- ES peer of host B, stale ARP of T3 hosts

@pytest.fixture(scope="module")
def plan_es(cfgdir, tmp_path_factory):
    """The fixture lab plus DC1-POD02-L2 (render of the lab set), the ES peer of host B's leaf DC1-POD02-L1."""
    d = tmp_path_factory.mktemp("cfg_es")
    for p in list(Path(cfgdir).glob("*.cfg")) + [FX / "fd_es/DC1-POD02-L2.cfg"]:
        shutil.copy(p, d)
    topo = copy.deepcopy(TOPO)
    topo["nodes"].append({**next(n for n in topo["nodes"] if n["name"] == "DC1-POD02-L1"), "name": "DC1-POD02-L2",
                          "mgmt_ipv4": "10.200.255.222"})
    return F.build_plan(F.load_configs(d), topo, LAB)


def test_es_peer_of_single_homed_host_b_is_not_waited_for(plan_es, plan):
    assert plan_es["esi_host_b"] == "0000:0000:0201:0002:0001" and plan_es["es_peers_b"] == ["DC1-POD02-L2"]
    assert "DC1-POD02-L2" in plan_es["vtep_dev"].values()                       # it serves host B's subnet
    assert plan["es_peers_b"] == []                                              # L3 does not share the ESI
    hb = f"{plan_es['host_b']['ip']}/32"
    warm = {"vrfs": {plan_es["vrf"]: {"routes": {hb: {"routeType": "eBGP"}}}}}
    t = FakeEapi([warm])
    r = F.warm_host_b(t, FakeDocker("", gw="GW-OK"), plan_es, dict(LAB, settle_s=0, poll_s=0))
    assert "DC1-POD02-L2" not in {n for n, _ in t.calls} and r["missing"] == []
    rows = rows_of(F.t1_rows(plan_es, t1_phase(), {}))
    assert rows["T1 host B's ES peers (local ES down: no /32 by EOS design)"][0] == "RECORD"


def test_warm_host_b_still_fails_a_non_es_peer_without_the_route(plan_es):
    cold = {"vrfs": {plan_es["vrf"]: {"routes": {}}}}
    r = F.warm_host_b(FakeEapi([cold]), FakeDocker("", gw="GW-OK"), plan_es, dict(LAB, settle_s=0, poll_s=0))
    assert r["missing"] == ["DC1-POD02-L3"]


def test_t3_clears_the_added_addresses_arp_and_waits(plan):
    v, added = plan["vrf"], plan["host_b"]["added"]
    stale = {"vrfs": {v: {"routes": {f"{ip}/32": {"routeType": "eBGP"} for ip in added}}}}
    clean = {"vrfs": {v: {"routes": {}}}}
    t = FakeEapi([{}] * len(added) + [stale, clean])
    r = F.clear_added_arp(t, plan, dict(LAB, settle_s=1000, poll_s=0))
    assert r == {"cleared_on": plan["leaf_b"], "left_on_control": []}
    assert [c for n, c in t.calls if n == plan["leaf_b"]] == [[f"clear arp vrf {v} {ip}"] for ip in added]
    r = F.clear_added_arp(FakeEapi([{}] * len(added) + [stale]), plan, dict(LAB, settle_s=0, poll_s=0))
    assert r["left_on_control"] == sorted(f"{ip}/32" for ip in added)


def test_t3_row_fails_when_pre_clean_left_routes_or_did_not_run(plan):
    name = f"T3 {plan['leaf_b']}: ARP of the added addresses cleared before (no state from an earlier run)"
    assert rows_of(F.t3_rows(plan, t3_phase()))[name][0] == "PASS"
    left = t3_phase(pre_clean={"cleared_on": plan["leaf_b"], "left_on_control": ["10.64.168.11/32"]})
    assert rows_of(F.t3_rows(plan, left))[name][0] == "FAIL"
    p = t3_phase()
    del p["pre_clean"]
    assert rows_of(F.t3_rows(plan, p))[name][0] == "FAIL"


def test_host_setup_does_not_flap_an_enslaved_bond_member(plan):
    """Seen in the lab: the setup ran `ip link set eth1 down` on every call (shell `A || B && C` runs C either way), so each FAIL
    row flapped both hosts' LACP members right before the loss meter started."""
    dk = FakeDocker("")
    F.host_setup(dk, plan["host_a"], plan["host_b"]["subnet"], dict(LAB, host_prep=[]))
    script = dk.ran[-1][1]
    i, b = plan["host_a"]["iface"], plan["host_a"]["bond"]
    down = f"ip link set {i} down"
    assert down in script
    guard = script[:script.index(down)]
    assert f"/sys/class/net/{i}/master/uevent" in guard and f"INTERFACE={b}" in guard and guard.rstrip().endswith("{")
    assert f"{{ ip link show {b} >/dev/null 2>&1 || ip link add {b} type bond mode 802.3ad; }}" in script
