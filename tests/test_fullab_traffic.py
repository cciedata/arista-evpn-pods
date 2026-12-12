"""Offline tests of the lab traffic rows POD-1..3, XDC-1/2, TEN-1, NS-1, MTU-1 (lab/fullab/traffic.py).

Plan inputs: the Infrahub renders, lab topology input and inventory of the deployed lab (the lab set), cut to the devices the plan reads (tests/fixtures/fullab/traffic). Verdict inputs: pcaps built byte
by byte (the
failure-domain test builders), EVPN replies in the recorded shape of tests/fixtures/fullab, bonding and ping text in the
iputils / Linux formats. Every check passes on its fixture and fails on its own negative.
"""
from __future__ import annotations

import copy
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from lab.clab_topology import validate  # noqa: E402
from lab.fullab import failure_domain as F  # noqa: E402
from lab.fullab import traffic as T  # noqa: E402
from test_fullab_failure_domain import eth, icmp, ipv4, pcap, vxlan  # noqa: E402

FX = ROOT / "tests/fixtures/fullab/traffic"
LAB = T.load_lab()
TOPO = json.loads((FX / "lab_topology_input.json").read_text())
INV = json.loads((FX / "inventory.json").read_text())
CFG = F.load_configs(FX / "configs")
RES = json.loads((FX / "mon-net.json").read_text())["reserved"]
DESIGN = {"failover_max_loss_ms": 1000, "access_lacp_rate": "fast", "vxlan_encap_overhead": 50}   # 07-design.yml values
M1, M2, M3 = "02:42:0a:00:00:01", "02:42:0a:00:00:02", "02:42:0a:00:00:03"


@pytest.fixture(scope="module")
def plan():
    return T.build_plan(CFG, TOPO, INV, LAB, RES)


def statuses(rows):
    return {n: s for n, s, _ in rows}


# ---------------------------------------------------------------- plan

def test_plan_hosts_from_infrahub(plan):
    h = plan["hosts"]
    assert plan["absent"] == {}
    assert (h["h1"]["name"], h["h1"]["links"][0]["leaf"], h["h1"]["vlan"], h["h1"]["vrf"]) == \
        ("DC1-POD01-H1", "DC1-POD01-L1", 1500, "CITRIX")
    assert [(x["leaf"], x["leaf_iface"], x["iface"], x["pc"]) for x in h["h2"]["links"]] == [
        ("DC1-POD01-L3", "Ethernet1", "eth1", "Port-Channel1"), ("DC1-POD01-L4", "Ethernet1", "eth2", "Port-Channel1")]
    assert h["h2"]["esi"] == "0000:0000:0201:0001:0101" and h["h2"]["bond"] == "bond0" and h["h2"]["dev"] == "bond0.1500"
    assert (h["h2"]["vlan"], h["h2"]["l2vni"]) == (1500, h["h1"]["l2vni"])
    assert (h["h3"]["links"][0]["leaf"], h["h3"]["vlan"], h["h3"]["vrf"]) == ("DC1-POD01-L5", 1501, "CITRIX")
    assert (h["h4"]["links"][0]["leaf_iface"], h["h4"]["vrf"]) == ("Ethernet2", "DEV")
    assert (h["remote"]["name"], h["remote"]["links"][0]["leaf"], h["remote"]["vrf"], h["remote"]["site"]) == \
        ("DC2-POD01-H1", "DC2-POD01-L1", "CITRIX", "DC2")
    assert h["h3"]["l3vni"] == h["h1"]["l3vni"] == h["remote"]["l3vni"] != h["h4"]["l3vni"]
    ips = {x["mgmt_ipv4"] for k, x in h.items() if k != "h1"}
    assert len(ips) == 4 and not ips & ({n["mgmt_ipv4"] for n in TOPO["nodes"]} | set(RES))


def test_plan_design_facts_from_renders(plan):
    assert plan["dci_a"] == ["DC1-BORDER-DCI1", "DC1-BORDER-DCI2"]
    assert all(v["vrf_vni"] == plan["hosts"]["h1"]["l3vni"] for v in plan["dci"].values())
    assert plan["fabric_mtu"] - DESIGN["vxlan_encap_overhead"] == plan["svi_mtu"]
    assert plan["vrmac"]["DC1-POD01-L1"] == F.mac(next(ln.split()[-1] for ln in CFG["DC1-POD01-L1"].splitlines()
                                                         if ln.startswith("ip virtual-router mac-address")))
    assert plan["stretched_rts"] == [] and plan["firewalls"] == []


def test_plan_h2_absent_without_free_esi_members():
    inv = copy.deepcopy(INV)
    inv["interfaces"] = [i for i in inv["interfaces"] if i["device"] not in ("DC1-POD01-L4", "DC1-POD01-L6", "DC1-POD01-L8")]
    p = T.build_plan(CFG, TOPO, inv, LAB, RES)
    assert "h2" in p["absent"] and "h2" not in p["hosts"]
    assert T.row_status(T.pod1(p, {}, {})) == "ABSENT" and T.row_status(T.pod3(p, {}, DESIGN)) == "ABSENT"


def test_plan_remote_absent_without_dc2_pod():
    topo = copy.deepcopy(TOPO)
    topo["nodes"] = [n for n in topo["nodes"] if not n["name"].startswith("DC2-POD01-")]
    topo["links"] = [ln for ln in topo["links"] if not any(e["node"].startswith("DC2-POD01-") for e in (ln["a"], ln["b"]))]
    p = T.build_plan(CFG, topo, INV, LAB, RES)
    assert "remote" in p["absent"]
    assert T.row_status(T.xdc1(p, {}, {})) == "ABSENT"


def test_extended_topology_valid_and_base_plan_unchanged(plan):
    doc = T.extended_topology(TOPO, plan, LAB)
    assert validate(doc) == []
    new = [n for n in doc["nodes"] if n["groups"].get("role") == LAB["host_role"]]
    assert sorted(n["name"] for n in new) == ["DC1-POD01-H2", "DC1-POD01-H3", "DC1-POD01-H4", "DC2-POD01-H1"]
    # failure_domain reads only role test-host: its plan is identical on the extended topology
    assert F.build_plan(CFG, doc, F.load_lab()) == F.build_plan(CFG, TOPO, F.load_lab())
    bad = copy.deepcopy(plan)
    bad["hosts"]["h4"]["links"][0]["eos_iface"] = "Ethernet1"     # H4 on H3's leaf port: two hosts on one port
    with pytest.raises(ValueError, match="already used"):
        T.extended_topology(TOPO, bad, LAB)


# ---------------------------------------------------------------- loss meter

def meter_text(seqs, sent, t0=1000.0, iv=0.01):
    lines = [f"[{t0 + s * iv:.6f}] 64 bytes from 10.64.104.10: icmp_seq={s} ttl=64 time=0.5 ms" for s in seqs]
    return "\n".join(lines + [f"{sent} packets transmitted, {len(seqs)} received, x% packet loss, time 3000ms"])


def test_meter_cmd_and_parse():
    assert T.meter_cmd("10.0.0.1", 10, 30) == "ping -D -n -i 0.010 -W 1 -w 30 10.0.0.1"
    m = T.parse_meter(meter_text([s for s in range(1, 1001) if not 300 <= s < 350], 1000), 10)
    assert (m["sent"], m["received"], m["missing"], m["lost_ms"], m["longest_gap_ms"]) == (1000, 950, 50, 500, 500)
    assert T.received_between(m, 1000.0, 1000.0 + 2.995) == 299
    m = T.parse_meter(meter_text(list(range(1, 991)), 1000), 10)     # tail loss counts too
    assert (m["lost_ms"], m["longest_gap_ms"]) == (100, 100)
    with pytest.raises(ValueError, match="no ping statistics"):
        T.parse_meter("ping: socket: Operation not permitted", 10)


def test_bonding_parse_and_ok():
    txt = ("Bonding Mode: IEEE 802.3ad Dynamic link aggregation\n\nSlave Interface: eth1\nMII Status: up\nAggregator ID: 1\n"
           "\nSlave Interface: eth2\nMII Status: up\nAggregator ID: 1\n")
    assert T.bond_ok(T.bonding(txt), ["eth1", "eth2"])[0]
    assert not T.bond_ok(T.bonding(txt.replace("Aggregator ID: 1\n\nSlave", "Aggregator ID: 2\n\nSlave", 1)), ["eth1", "eth2"])[0]
    assert not T.bond_ok(T.bonding(txt.replace("MII Status: up\nAggregator ID: 1\n\n", "MII Status: down\nAggregator ID: 1\n\n", 1)),
                         ["eth1", "eth2"])[0]


# ---------------------------------------------------------------- evidence builders

def up_pcaps(plan, src, dst, vni, outer_dst, n=5):
    inner = eth(M2, M1, ipv4(src, dst, 63, 1, icmp()))
    leaf = plan["hosts"]["h1"]["links"][0]["leaf"]
    lvtep = F.leaf_facts(CFG[leaf])["loopbacks"]["Loopback1"]
    fr = eth(M3, M1, ipv4(lvtep, outer_dst, 64, 17, vxlan(vni, inner)))
    first = sorted(plan["uplinks"])[0]
    return {f"uplink {i}": pcap([fr] * n if i == first else []) for i in plan["uplinks"]}


def evpn(paths, as_path="4201001000 i"):
    """{'evpnRoutes': ...} in the recorded EOS detail shape: [(key, rd, nexthop, [rt...])]."""
    return {"evpnRoutes": {k: {"routeKeyDetail": {"rd": rd}, "evpnRoutePaths": [
        {"nextHop": nh, "asPathEntry": {"asPath": as_path},
         "routeDetail": {"extCommunities": [f"Route-Target-AS:{r}" for r in rts]}}]} for k, rd, nh, rts in paths}}


def pod1_ev(plan, vni=None, rt=None):
    h1, h2 = plan["hosts"]["h1"], plan["hosts"]["h2"]
    rt = rt or plan["rt_vlan"]["DC1-POD01-L1"][str(h1["vlan"])][0]
    t2 = lambda mac: evpn([(f"RD: 10.64.126.7:1500 mac-ip {T.dotted(mac)}", "10.64.126.7:1500", "10.64.127.7", [rt])])
    ph = {"ping": {"sent": 5, "received": 5}, "h1_mac": M1, "h2_mac": M2,
          "type2": {**{f"H1@{x['leaf']}": t2(M1) for x in h2["links"]}, "H2@DC1-POD01-L1": t2(M2)}}
    return ph, up_pcaps(plan, h1["ip"], h2["ip"], vni or h1["l2vni"], "10.64.127.7")


# ---------------------------------------------------------------- rows

def test_pod1(plan):
    ph, pc = pod1_ev(plan)
    assert T.row_status(T.pod1(plan, ph, pc)) == "PASS"
    ph2, pc2 = pod1_ev(plan, vni=plan["hosts"]["h1"]["l3vni"])                  # routed, not bridged
    assert statuses(T.pod1(plan, ph2, pc2))["VXLAN VNI on H1's leaf uplinks = the VLAN's L2 VNI"] == "FAIL"
    ph3, pc3 = pod1_ev(plan, rt="9999:9999")                                     # MAC with another RT
    assert T.row_status(T.pod1(plan, ph3, pc3)) == "FAIL"
    ph4 = {**ph, "ping": {"sent": 5, "received": 0}}
    assert T.row_status(T.pod1(plan, ph4, pc)) == "FAIL"


def pod2_ev(plan, **kw):
    h1, h3 = plan["hosts"]["h1"], plan["hosts"]["h3"]
    ph = {"ping": {"sent": 5, "received": 5, "ttls": [62]}, "gw_mac": "02:00:00:00:00:aa", "h3_default_ttl": 64}
    ph.update(kw)
    return ph, up_pcaps(plan, h1["ip"], h3["ip"], h1["l3vni"], "10.64.127.9")


def test_pod2(plan):
    ph, pc = pod2_ev(plan)
    assert T.row_status(T.pod2(plan, ph, pc)) == "PASS", T.pod2(plan, ph, pc)
    s = statuses(T.pod2(plan, *pod2_ev(plan, gw_mac="00:1c:73:00:00:01")))
    assert s["H1's gateway MAC = rendered virtual-router (anycast) MAC"] == "FAIL"
    s = statuses(T.pod2(plan, *pod2_ev(plan, ping={"sent": 5, "received": 5, "ttls": [63]})))
    assert s["reply TTL at H1 = H3 default TTL - 2 (one routed hop per leaf)"] == "FAIL"
    _, pcl2 = pod1_ev(plan)
    h1, h3 = plan["hosts"]["h1"], plan["hosts"]["h3"]
    assert statuses(T.pod2(plan, ph, up_pcaps(plan, h1["ip"], h3["ip"], h1["l2vni"], "10.64.127.9")))[
        "VXLAN VNI = the VRF's L3 VNI"] == "FAIL"


PC_UP = {"interfaces": {"Port-Channel1": {"lineProtocolStatus": "up"}}}
PC_DOWN = {"interfaces": {"Port-Channel1": {"lineProtocolStatus": "lowerLayerDown"}}}
BOND = ("Bonding Mode: IEEE 802.3ad Dynamic link aggregation\n\n802.3ad info\nLACP active: on\nLACP rate: fast\n"
        "Slave Interface: eth1\nMII Status: up\nAggregator ID: 1\n"
        "Slave Interface: eth2\nMII Status: up\nAggregator ID: 1\n")


def pod3_ev(plan, lost=300, **kw):
    ks = [f"{x['leaf']}|{x['pc']}" for x in plan["hosts"]["h2"]["links"]]
    ph = {"pc_before": {k: PC_UP for k in ks}, "pc_after": {k: PC_UP for k in ks}, "bond_before": BOND, "bond_after": BOND,
          "meter": {"sent": 3000, "received": 3000 - lost // 10, "missing": lost // 10, "lost_ms": lost, "longest_gap_ms": lost},
          "shut": {"iface": "eth1", "leaf": "DC1-POD01-L3", "leaf_iface": "Ethernet1", "eth": "eth1",
                   "method": "host-link-down", "leaf_carrier_after": "0", "host_slave_mii_after": "down"},
          "tx_after_shut": {"eth1": 0, "eth2": 2000}}
    ph["keep"] = keep_ev(plan)        # carrier-keeping member failure
    ph["bond_rate"] = {"bond": "bond0", "want": "fast", "sysfs": "fast"}   # read back after the setup
    ph.update(kw)
    return ph


def keep_ev(plan, lost=2800, **kw):
    ks = [f"{x['leaf']}|{x['pc']}" for x in plan["hosts"]["h2"]["links"]]
    k = {"pc_after": {k: PC_UP for k in ks}, "bond_after": BOND,
         "meter": {"sent": 3000, "received": 3000 - lost // 10, "missing": lost // 10, "lost_ms": lost, "longest_gap_ms": lost},
         "shut": {"iface": "eth1", "leaf": "DC1-POD01-L3", "leaf_iface": "Ethernet1", "eth": "eth1",
                  "method": "eos-shutdown", "host_carrier_after": "1", "leaf_carrier_after": "1"}, "tx_after_shut": {"eth1": 0, "eth2": 2000}}
    k.update(kw)
    return k


def test_pod3(plan):
    assert T.row_status(T.pod3(plan, pod3_ev(plan), DESIGN)) == "PASS"
    # seen in the lab: EOS `shutdown` on cEOS left the host member carrier up (lab artifact): the row must say so, not pass
    eos = pod3_ev(plan, shut={"iface": "eth2", "leaf": "DC1-POD01-L4", "leaf_iface": "Ethernet1", "method": "eos-shutdown",
                              "host_carrier_after": "1"})
    name = "the member failure is a link loss on both ends (host slave down, leaf port lost carrier)"
    assert statuses(T.pod3(plan, eos, DESIGN))[name] == "FAIL"
    # seen in the lab: leaf-side `ip link set eth1 down` in the cEOS container; EOS set it back up (carrier 1): FAIL, not a pass
    leaf = pod3_ev(plan, shut={"iface": "eth2", "leaf": "DC1-POD01-L4", "leaf_iface": "Ethernet1", "eth": "eth1",
                               "method": "kernel-link-down", "host_carrier_after": "1"})
    assert statuses(T.pod3(plan, leaf, DESIGN))[name] == "FAIL"
    up = pod3_ev(plan)
    up["shut"] = {**up["shut"], "leaf_carrier_after": "1"}                    # the down did not reach the leaf end
    assert statuses(T.pod3(plan, up, DESIGN))[name] == "FAIL"
    assert T.MEMBER_DOWN.format(iface="eth2") == "ip link set eth2 down"
    s = statuses(T.pod3(plan, pod3_ev(plan, lost=1010), DESIGN))
    assert s["loss during the member shut <= failover_max_loss_ms (1000 ms)"] == "FAIL"
    s = statuses(T.pod3(plan, pod3_ev(plan), {}))       # missing key = FAIL, no default
    assert s["failover_max_loss_ms in the design JSON"] == "FAIL"
    assert T.row_status(T.pod3(plan, pod3_ev(plan), None)) == "FAIL"
    s = statuses(T.pod3(plan, pod3_ev(plan, tx_after_shut={"eth1": 0, "eth2": 0}), DESIGN))
    assert s["traffic moved to the other member (other leaf)"] == "FAIL"
    ev = pod3_ev(plan)
    ev["pc_after"] = {**ev["pc_after"], "DC1-POD01-L3|Port-Channel1": PC_DOWN}
    assert statuses(T.pod3(plan, ev, DESIGN))["Port-Channel1 up on DC1-POD01-L3 after restore"] == "FAIL"
    assert T.row_status(T.pod3(plan, pod3_ev(plan, bond_after=BOND.replace("Aggregator ID: 1\nSlave", "Aggregator ID: 2\nSlave")),
                               DESIGN)) == "FAIL"


def xdc1_ev(plan, rd_ip="10.96.126.5", nh="10.64.63.13", outer="10.64.63.13", as_path=None, rt="50022:50022"):
    h1, rh = plan["hosts"]["h1"], plan["hosts"]["remote"]
    dci = str(plan["dci"]["DC1-BORDER-DCI1"]["asn"])
    t5 = evpn([(f"RD: {rd_ip}:50022 ip-prefix {rh['subnet']}", f"{rd_ip}:50022", nh, [rt])],
              as_path or f"4201001000 4201000000 {dci} 4202000005 4202000000 4202001000 4202001001 i")
    return {"ping": {"sent": 5, "received": 5}, "type5": t5}, up_pcaps(plan, h1["ip"], rh["ip"], h1["l3vni"], outer)


def test_xdc1(plan):
    assert T.row_status(T.xdc1(plan, *xdc1_ev(plan))) == "PASS", T.xdc1(plan, *xdc1_ev(plan))
    sub = plan["hosts"]["remote"]["subnet"]
    s = statuses(T.xdc1(plan, *xdc1_ev(plan, as_path="4201001000 4201000000 4202000000 4202001000 4202001001 i")))
    assert s[f"type-5 {sub} on H1's leaf passed through a DC1 DCI gateway (DCI ASN in the AS path)"] == "FAIL"
    s = statuses(T.xdc1(plan, *xdc1_ev(plan, rt="9:9")))
    assert s["type-5 carries the VRF CITRIX route-target"] == "FAIL"
    s = statuses(T.xdc1(plan, *xdc1_ev(plan, nh="10.96.127.5")))                # next hop of the DC2 leaf: no gateway
    assert s["type-5 next hop = a DC1 DCI VTEP"] == "FAIL"
    s = statuses(T.xdc1(plan, *xdc1_ev(plan, outer="10.96.127.5")))              # tunnel straight to DC2
    assert s["outer destination = a DC1 DCI VTEP"] == "FAIL"
    p = copy.deepcopy(plan)
    p["dci"]["DC1-BORDER-DCI2"]["vrf_vni"] = 1
    assert T.row_status(T.xdc1(p, *xdc1_ev(p))) == "FAIL"
    q = copy.deepcopy(plan)
    q["dci_a"] = []
    assert T.row_status(T.xdc1(q, *xdc1_ev(q))) == "ABSENT"


LIVE = FX / "live"


def test_xdc1_on_the_live_detail_reply(plan):
    """Live reply: the DC1 leaf's detail reply for the DC2 subnet. 28 paths, DC2 leaf RDs (kept by the gateway), next hop
    DC1-BORDER-DCI2, DCI ASN 4201000006 in every AS path, RT 50022:50022: the gateway works as designed."""
    t5 = json.loads((LIVE / "t5_L1_10.96.104.0_24.json").read_text())
    _, pc = xdc1_ev(plan, outer="10.64.63.14")
    rows = T.xdc1(plan, {"ping": {"sent": 5, "received": 5}, "type5": t5}, pc)
    assert T.row_status(rows) == "PASS", [r for r in rows if r[1] == "FAIL"]


def test_pod1_plain_reply_is_unreadable_not_a_pass_or_rt_fail(plan):
    """Live reply: the plain `show bgp evpn route-type mac-ip <mac>` reply of 4.36.2F has no routeDetail (no RTs)."""
    plain = json.loads((LIVE / "t2_plain_L3.json").read_text())
    ph, pc = pod1_ev(plan)
    ph["type2"] = {k: plain for k in ph["type2"]}
    rows = T.judge_rows("POD-1", plan, ph, pc, None)
    assert T.row_status(rows) == "FAIL" and "routeDetail" in rows[0][2]
    assert T.T2_CMD.endswith(" detail") and T.T2_ALL_CMD.endswith(" detail") and T.T5_CMD.endswith(" detail")


def xdc2_ev(plan, remote_t2=False, cross=0):
    rid_dc1 = F.leaf_facts(CFG["DC1-POD01-L3"])["router_id"]
    rid_dc2 = F.leaf_facts(CFG["DC2-POD01-L1"])["router_id"]
    paths = [(f"RD: {rid_dc1}:1500 mac-ip 0242.0a00.0002", f"{rid_dc1}:1500", "10.64.127.7", ["1500:1011500"])]
    if remote_t2:
        paths.append((f"RD: {rid_dc2}:1500 mac-ip 0242.0a00.0009", f"{rid_dc2}:1500", "10.96.127.5", ["1500:2011500"]))
    return {"type2_all": evpn(paths), "arp_control": {"sent": 5, "received": 5}, "arp_cross": {"sent": 5, "received": cross}}


def test_xdc2(plan):
    rows = T.xdc2(plan, xdc2_ev(plan))
    assert T.row_status(rows) == "PASS" and statuses(rows)["stretched VLANs work across pods"] == "RECORD"
    assert statuses(T.xdc2(plan, xdc2_ev(plan, remote_t2=True)))["no DC2 type-2 route on H1's leaf"] == "FAIL"
    assert T.row_status(T.xdc2(plan, xdc2_ev(plan, cross=3))) == "FAIL"
    ev = xdc2_ev(plan)
    ev["arp_control"] = {"sent": 5, "received": 0}
    assert T.row_status(T.xdc2(plan, ev)) == "FAIL"
    p = copy.deepcopy(plan)
    p["stretched_rts"] = ["3000:1903000"]
    assert T.row_status(T.xdc2(p, xdc2_ev(p))) == "ABSENT"


def ten1_ev(plan, reach=False, route=None):
    v = plan["hosts"]["h1"]["vrf"]
    routes = {route: {"routeType": "eBGP"}} if route else {}
    r = {"sent": 5, "received": 5 if reach else 0}
    return {"ping_14": r, "ping_41": dict(r), "route": {"vrfs": {v: {"routes": routes}}}, "ping_gw": {"sent": 5, "received": 5}}


def test_ten1(plan):
    rows = T.ten1(plan, ten1_ev(plan))
    s = statuses(rows)
    assert T.row_status(rows) == "ABSENT"                                       # firewall path not in the lab
    assert [x for x in s.values() if x == "FAIL"] == [] and list(s.values()).count("PASS") == 4
    assert T.row_status(T.ten1(plan, ten1_ev(plan, reach=True))) == "FAIL"
    h4 = plan["hosts"]["h4"]
    assert T.row_status(T.ten1(plan, ten1_ev(plan, route=h4["subnet"]))) == "FAIL"
    assert T.row_status(T.ten1(plan, {**ten1_ev(plan), "ping_gw": {"sent": 5, "received": 0}})) == "FAIL"
    p = copy.deepcopy(plan)
    p["firewalls"] = ["DC1-BORDER-FW1A"]
    assert T.row_status(T.ten1(p, ten1_ev(p))) == "PASS"


def test_ns1(plan):
    assert T.row_status(T.ns1(plan, {}, DESIGN)) == "ABSENT"
    assert T.row_status(T.ns1(plan, {}, {})) == "FAIL"                          # missing key
    p = copy.deepcopy(plan)
    p["firewalls"] = ["DC1-BORDER-FW1A"]
    assert T.row_status(T.ns1(p, {}, DESIGN)) == "FAIL"                        # never a silent pass


def test_mtu1(plan):
    ok = {"df_ok": {"sent": 5, "received": 5}, "df_over": {"sent": 5, "received": 0, "frag_needed": True}}
    rows = T.mtu1(plan, ok, DESIGN)
    assert T.row_status(rows) == "PASS"
    assert any(n.startswith(f"DF ping IP size {plan['fabric_mtu'] - 50} ") for n, _, _ in rows)
    assert T.row_status(T.mtu1(plan, {**ok, "df_over": {"sent": 5, "received": 5}}, DESIGN)) == "FAIL"
    assert T.row_status(T.mtu1(plan, {**ok, "df_ok": {"sent": 5, "received": 0}}, DESIGN)) == "FAIL"
    p = copy.deepcopy(plan)
    p["fabric_mtu"] = None
    assert T.row_status(T.mtu1(p, ok, DESIGN)) == "FAIL"


def test_mtu1_overhead_from_the_design():
    """The DF size is fabric MTU - FabricDesign.vxlan_encap_overhead (Infrahub), not a constant; missing key FAILs."""
    assert not hasattr(T, "VXLAN_OVERHEAD")
    ok = {"df_ok": {"sent": 5, "received": 5}, "df_over": {"sent": 5, "received": 0, "frag_needed": True}}
    plan = {"fabric_mtu": 9214, "svi_mtu": 9144, "absent": {}}
    rows = T.mtu1(plan, ok, {**DESIGN, "vxlan_encap_overhead": 70})
    assert any(n.startswith("DF ping IP size 9144 ") for n, _, _ in rows), rows
    for d in (None, {k: v for k, v in DESIGN.items() if k != "vxlan_encap_overhead"}):
        assert T.row_status(T.mtu1(plan, ok, d)) == "FAIL"


def test_row_errors_and_not_run(plan):
    assert T.row_status(T.pod1(plan, {"error": "host h2 not attached: veth"}, {})) == "FAIL"
    assert T.row_status(T.pod2(plan, None, {})) == "FAIL"


def test_readers():
    assert T.ping_stats("PING x\n64 bytes from 1.1.1.1: icmp_seq=1 ttl=62 time=1 ms\n5 packets transmitted, 5 received")[
        "ttls"] == [62]
    assert T.ping_stats("5 packets transmitted, 0 received, +5 errors")["received"] == 0
    assert T.arping_stats("Sent 5 probe(s) (1 broadcast(s))\nReceived 0 response(s)") == {"sent": 5, "received": 0}
    assert T.arping_stats("Sent 5 probes (1 broadcast(s))\nReceived 5 response(s)") == {"sent": 5, "received": 5}
    assert T.route_to({"vrfs": {"A": {"routes": {"0.0.0.0/0": {}, "10.0.0.0/24": {}}}}}, "A", "10.0.0.5") == ["10.0.0.0/24"]
    with pytest.raises(ValueError):
        T.route_to({}, "A", "10.0.0.5")
    assert T.line_up({"interfaces": {"Port-Channel1": {"lineProtocolStatus": "up"}}}, "Port-Channel1")
    assert not T.line_up({"interfaces": {}}, "Port-Channel1")


def test_judge_cli_verdict(tmp_path, plan):
    (tmp_path / "plan.json").write_text(json.dumps(plan))
    ph, _ = pod1_ev(plan)
    (tmp_path / "phases.json").write_text(json.dumps({"MTU-1": {"df_ok": {"sent": 5, "received": 5},
                                                                 "df_over": {"sent": 5, "received": 0}}, "POD-1": ph}))
    d = tmp_path / "d.json"
    d.write_text(json.dumps(DESIGN))
    assert T.main(["verdict", "--out", str(tmp_path), "--rows", "MTU-1", "--design", str(d)]) == 0
    assert T.main(["verdict", "--out", str(tmp_path), "--rows", "MTU-1,NS-1", "--design", str(d)]) == 1   # NS-1 ABSENT
    assert T.main(["verdict", "--out", str(tmp_path), "--rows", "POD-1", "--design", str(d)]) == 1        # no pcaps: FAIL


# ---------------------------------------------------------------- port mapping, re-deploy, verify-only attach

def test_plan_links_carry_eos_iface_and_eth_from_the_model_mapping(plan):
    for h in plan["hosts"].values():
        for x in h["links"]:
            node = next(n for n in TOPO["nodes"] if n["name"] == x["leaf"])
            ifs = TOPO["models"][node["model"]]["interfaces"]
            assert x["eos_iface"] in ifs and x["eth"] == f"eth{ifs.index(x['eos_iface']) + 1}"
            assert f"\ninterface {x['eos_iface']}\n" in CFG[x["leaf"]]
    assert T.link_problems(plan["hosts"], CFG, TOPO) == []
    bad = copy.deepcopy(plan["hosts"])
    bad["h3"]["links"][0]["eth"] = "eth9"
    bad["h4"]["links"][0]["eos_iface"] = "Ethernet99"
    p = T.link_problems(bad, CFG, TOPO)
    assert len(p) == 2 and "mapping eth1" in p[0] and "not in model" in p[1]


def test_plan_on_the_redeployed_topology_is_the_same_and_deployed(plan):
    assert plan["deployed"] is False and not plan["hosts"]["h2"]["deployed"]
    doc = T.extended_topology(TOPO, plan, LAB)
    p2 = T.build_plan(CFG, doc, INV, LAB, RES)
    assert p2["deployed"] is True
    strip = lambda p: {k: {**h, "deployed": None} for k, h in p["hosts"].items()}
    assert strip(p2) == strip(plan)
    moved = copy.deepcopy(doc)
    ln = next(ln for ln in moved["links"] if ln["b"]["node"] == "DC1-POD01-H3")
    ln["a"]["interface"] = "Ethernet3"
    with pytest.raises(ValueError, match="differs from the plan"):
        T.build_plan(CFG, moved, INV, LAB, RES)


class FakeT:
    def __init__(self, up):
        self.up, self.calls = up, []

    def run(self, node, cmds):
        self.calls.append((node, cmds[0]))
        i = cmds[0].split()[-1]
        return [{"interfaces": {i: {"lineProtocolStatus": "up" if (node, i) in self.up else "down"}}}]


class Done:
    def __init__(self, out):
        self.stdout, self.returncode, self.stderr = out, 0, ""


def test_attach_verifies_only(tmp_path, plan):
    lab = {**LAB, "link_timeout_s": 0, "poll_s": 0}
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return Done("true")
    doc = T.extended_topology(TOPO, plan, LAB)
    p2 = T.build_plan(CFG, doc, INV, LAB, RES)
    ups = {(x["leaf"], x["eos_iface"]) for h in p2["hosts"].values() for x in h["links"]}
    t = FakeT(ups)
    rec = T.attach(p2, lab, tmp_path, run=run, transport=t)
    assert all(not r.get("error") for r in rec.values()), rec
    assert all(a[:2] == ["docker", "inspect"] for a in calls)                  # no docker run, no veth create
    assert ("DC1-POD01-L3", "show interfaces Ethernet1") in t.calls
    t = FakeT(ups - {("DC1-POD01-L4", "Ethernet1")})
    rec = T.attach(p2, lab, tmp_path, run=run, transport=t)
    assert "DC1-POD01-L4 Ethernet1 (eth1) not line-protocol up" in rec["h2"]["error"] and not rec["h3"].get("error")
    rec = T.attach(plan, lab, tmp_path, run=run, transport=FakeT(ups))           # hosts not in the deployed topology
    assert all("re-deploy the lab with the traffic hosts" in r["error"] for r in rec.values())


# ---------------------------------------------------------------- re-deploy script (rm -rf of a cEOS lab dir fails)

LABUP = (FX / "lab-up.sh").read_text()        # the lab's lab-up.sh as deployed on the lab host


def test_new_lab_dir_never_reused():
    have = {"/h/fullab/lab-c1-traffic", "/h/fullab/lab-c1-traffic2"}
    assert T.new_lab_dir("/h/fullab", "c1", have.__contains__) == "/h/fullab/lab-c1-traffic3"
    assert T.new_lab_dir("/h/fullab", "c2", have.__contains__) == "/h/fullab/lab-c2-traffic"


def test_up_script_never_removes_a_lab_dir():
    assert "rm -rf \"$L\"" in LABUP and "--cleanup" in LABUP              # the rm -rf failure is in the original
    s = T.traffic_up_script(LABUP, "/h/fullab/lab-c1-traffic", "/h/fullab/lab-c1/fullab.clab.yml")
    assert "rm -rf" not in s and "--cleanup" not in s
    assert 'L="/h/fullab/lab-c1-traffic";' in s
    assert 'containerlab destroy -t "/h/fullab/lab-c1/fullab.clab.yml"' in s and "containerlab destroy --name" in s
    assert "docker ps -aq --filter label=containerlab" in s                 # gate: no old container left
    assert '[ ! -e "$L" ] ||' in s and 'echo "$L" > "$W/current-lab"' in s
    assert s.count("\n") >= LABUP.count("\n")                            # nothing else dropped
    with pytest.raises(ValueError, match="not found"):
        T.traffic_up_script(LABUP.replace("containerlab destroy", "clab destroy"), "/x", "/y")


# ---------------------------------------------------------------- XDC-2 positive: hosts on a stretched VLAN
def stretched_cfg():
    """TEST DATA ONLY: the lab set renders plus the lab stretched segment as the current baselines render it (VLAN 3000,
    its SVI, VNI, MAC-VRF and trunk entry on every leaf of DC1-POD01 and DC1-POD02, the RT in the pod spines' list)."""
    base = (ROOT / "tests/expected-configs/DC1-POD01-L1.cfg").read_text()
    spine = (ROOT / "tests/expected-configs/DC1-POD01-S1.cfg").read_text()
    vlan = re.search(r"^vlan 3000\n.*?^!\n", base, re.M | re.S).group(0)
    svi = re.search(r"^interface Vlan3000\n.*?^!\n", base, re.M | re.S).group(0)
    vni = re.search(r"^   vxlan vlan 3000 vni \d+\n", base, re.M).group(0)
    rt = re.search(r"^ip extcommunity-list \S+ permit rt \S+\n", spine, re.M).group(0)
    out = dict(CFG)
    for d, t in CFG.items():
        if re.match(r"DC1-POD0[12]-L\d+$", d):
            mac = re.search(r"^router bgp \d+\n   router-id (\S+)\n", t, re.M).group(1)
            macvrf = re.search(r"^   vlan 3000\n      rd \S+\n.*?redistribute learned\n", base, re.M | re.S).group(0)
            macvrf = re.sub(r"rd \S+:3000", f"rd {mac}:3000", macvrf)
            t = t.replace("vrf instance ", vlan + "vrf instance ", 1)
            t = t.replace("interface Vxlan1\n", svi + "interface Vxlan1\n", 1)
            t = re.sub(r"(^   vxlan vrf )", vni.replace("\\", "") + r"\1", t, count=1, flags=re.M)
            t = re.sub(r"^(   switchport trunk allowed vlan \S+)$", r"\1,3000", t, flags=re.M)
            t = re.sub(r"^(   !\n   address-family evpn\n)", macvrf + r"\1", t, count=1, flags=re.M)
        if re.match(r"DC1-POD01-S\d+$", d):
            t = t.replace("router general\n", rt + "!\nrouter general\n", 1)
        out[d] = t
    return out


def test_plan_places_stretched_hosts_in_two_pods():
    p = T.build_plan(stretched_cfg(), TOPO, INV, LAB, RES)
    assert p["stretched_rts"] == ["3000:1903000"]
    s1, s2 = p["hosts"]["s1"], p["hosts"]["s2"]
    assert (s1["pod"], s2["pod"]) == ("DC1-POD01", "DC1-POD02") and s1["vlan"] == s2["vlan"] == 3000
    assert s1["subnet"] == s2["subnet"] == "10.95.192.0/24" and s1["ip"] != s2["ip"] and s1["l2vni"] == s2["l2vni"] == 1903000
    used = [(x["leaf"], x["leaf_iface"]) for h in p["hosts"].values() for x in h["links"]]
    assert len(used) == len(set(used))
    assert "s1" not in T.build_plan(CFG, TOPO, INV, LAB, RES)["hosts"]      # control: no stretch rendered, no hosts


def stretch_ev(p, ttl=64, neigh=None, vni=None, n=5):
    """XDC-2 positive evidence: ping S1 -> S2 with its reply TTLs, S2's default TTL and MAC, S1's ARP entry for S2,
    the type-2 from pod B, and VXLAN frames S1 -> S2 on S1's leaf uplinks (built byte by byte)."""
    s1, s2 = p["hosts"]["s1"], p["hosts"]["s2"]
    rid_b = F.leaf_facts(stretched_cfg()[s2["links"][0]["leaf"]])["router_id"]
    ph = {**xdc2_ev(p), "stretch_ping": {"sent": 5, "received": 5, "ttls": [ttl]}, "s2_default_ttl": 64,
          "s2_mac": M2, "s1_neigh_mac": neigh or M2,
          "stretch_t2": evpn([(f"RD: {rid_b}:3000 mac-ip 0242.0a00.0002", f"{rid_b}:3000", "10.64.191.5", ["3000:1903000"])])}
    lvtep = F.leaf_facts(stretched_cfg()[s1["links"][0]["leaf"]])["loopbacks"]["Loopback1"]
    fr = eth(M3, M1, ipv4(lvtep, "10.64.191.5", 64, 17, vxlan(vni or s1["l2vni"], eth(M2, M1, ipv4(s1["ip"], s2["ip"], 64, 1, icmp())))))
    first = sorted(p["stretch_uplinks"])[0]
    return ph, {f"uplink {i}": pcap([fr] * n if i == first else []) for i in p["stretch_uplinks"]}


def test_xdc2_positive_half():
    """Bridged across the pods: ping, TTL not decremented, S2's own MAC in S1's ARP table (not the anycast gateway MAC),
    the stretched L2 VNI on S1's leaf uplinks, the type-2 from pod B; each its own PASS line."""
    p = T.build_plan(stretched_cfg(), TOPO, INV, LAB, RES)
    assert p["stretch_uplinks"] and p["hosts"]["s1"]["l2vni"] == 1903000
    ph, pc = stretch_ev(p)
    rows = T.xdc2(p, ph, pc)
    st = statuses(rows)
    assert T.row_status(rows) == "PASS" and "RECORD" not in st.values()
    for key in ("TTL", "ARP", "VNI", "type-2", "->"):
        assert [n for n in st if key in n and st[n] == "PASS"], key
    vrmac = p["vrmac"][p["hosts"]["s1"]["links"][0]["leaf"]]
    rid_b = F.leaf_facts(stretched_cfg()[p["hosts"]["s2"]["links"][0]["leaf"]])["router_id"]
    bad = [({"stretch_ping": {"sent": 5, "received": 0, "ttls": []}}, None),
           ({"stretch_ping": {"sent": 5, "received": 5, "ttls": [63]}}, None),           # routed: one hop
           ({"s1_neigh_mac": vrmac}, None),                                              # answered by the gateway
           ({"s1_neigh_mac": None}, None),
           ({}, stretch_ev(p, vni=p["hosts"]["s1"]["l3vni"])[1]),                         # routed VNI on the wire
           ({}, stretch_ev(p, n=0)[1]),
           ({"stretch_t2": evpn([(f"RD: {rid_b}:1500 mac-ip 0242.0a00.0005", f"{rid_b}:1500", "10.64.191.5",
                                  ["1500:1021500"])])}, None)]
    for ev, pcs in bad:
        assert T.row_status(T.xdc2(p, {**ph, **ev}, pcs or pc)) == "FAIL", (ev, pcs is not None)
    assert T.row_status(T.xdc2(p, ph, {})) == "FAIL"                                    # no capture at all
