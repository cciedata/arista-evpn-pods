"""Fabric post-checks: intent from rendered configs, parsers/compare on recorded-shape JSON, negative controls."""
import copy
import sys
import json
from argparse import Namespace
from pathlib import Path

import pytest

from lab.checks import eos_checks as E
from lab.checks.intent import build_intent, expected_checks, norm_iface, pod_of
from lab.checks.run import main, parse_targets, pod_summary, run, run_checks
from scripts.build_config_fixtures import VARIANT_SUFFIXES

ROOT = Path(__file__).resolve().parent
CFG = ROOT / "expected-configs"
FIX = ROOT / "fixtures" / "checks"
DEVS = ("DC1-POD01-L1", "DC1-POD01-S1", "DC1-SS1A")
def load_dir(path):
    """One config per device: the render variants (TACACS2 of L1, STRETCHED of S1) are second renders, not devices.
    The border pod baselines are part of the fabric intent: pod leaves learn the service-leaf
    subnets and the border VTEPs, and the border devices get their own checks (tests at the end of this file)."""
    return {f.stem: f.read_text() for f in sorted(path.glob("*.cfg")) if not f.stem.endswith(VARIANT_SUFFIXES)}


INTENT = build_intent(load_dir(CFG))
CHECKS = expected_checks(INTENT)


class Fake:
    """eos_json(node, cmd) from {node: {key: doc}}; a missing doc or an Exception value is a failing command."""

    def __init__(self, docs):
        self.docs = docs
        self.by_cmd = {v: k for k, v in E.CMDS.items()}

    def eos_json(self, node, cmd):
        v = self.docs[node][self.by_cmd[cmd]]
        if isinstance(v, Exception):
            raise v
        return copy.deepcopy(v)


def fixtures():
    out = {}
    for dev in DEVS:
        out[dev] = {p.stem: json.loads(p.read_text()) for p in (FIX / dev).glob("*.json")}
        out[dev].setdefault("bgp_evpn", {})
    return out


def run_dev(docs, dev):
    mine = [c for c in CHECKS if c["node"] == dev]
    return E.check_device(Fake(docs), dev, mine, INTENT[dev])


def by(results, typ):
    return [r for r in results if r["type"] == typ]


# ------------------------------------------------------------------------------------------------ intent
def test_intent_leaf_L1():
    f = INTENT["DC1-POD01-L1"]
    assert f["asn"] == 4201001001 and f["loopbacks"]["Loopback1"] == "10.64.127.5"
    assert [i for i, _ in f["underlay"]] == [f"Ethernet{n}/1" for n in (49, 50, 51, 52)]
    assert [ip for ip, _ in f["overlay"]] == [f"10.64.126.{n}" for n in (1, 2, 3, 4)]
    assert f["bfd_underlay"] and f["bfd_overlay"] and f["vxlan_source"] == "Loopback1"
    assert len(f["esis"]) == 32 and f["esis"][0] == "0000:0000:0201:0001:0001"
    assert ("PROD", "10.64.64.0/24") in f["svis"] and f["vrf_vnis"]["PROD"] == 50001 and f["problems"] == []


def test_intent_spine_and_superspine():
    s1, ss = INTENT["DC1-POD01-S1"], INTENT["DC1-SS1A"]
    assert len(s1["underlay"]) == 16 and len(s1["overlay"]) == 10 and not s1["vxlan_source"] and not s1["svis"]
    assert len(ss["underlay"]) == 14 and len(ss["overlay"]) == 8 and ss["asn"] == 4201000000
    assert s1["problems"] == [] and ss["problems"] == []


def test_checks_per_device_come_from_intent_only():
    n = {t: sum(1 for c in CHECKS if c["node"] == "DC1-POD01-L1" and c["type"] == t)
         for t in ("bgp-underlay", "bgp-overlay", "bfd", "vxlan-if", "esi", "vrf-route", "vtep", "vtep-l3", "vrf-route-remote",
                   "bgp-peer", "if-route")}
    # vrf-route-remote: the service-leaf subnets of both DCs in L1's 4 VRFs (border configs are in the intent)
    sl = sorted({(v, n) for d in INTENT if "-BORDER-SL" in d for v, n in INTENT[d]["svis"] if v in INTENT["DC1-POD01-L1"]["vrf_vnis"]})
    assert len(sl) == 8
    # 43 pod segments + the lab set's stretched segment DC1-PROD-3000
    assert n == {"bgp-underlay": 4, "bgp-overlay": 4, "bfd": 8, "vxlan-if": 1, "esi": 32, "vrf-route": 44, "vtep": 44,
                 "vtep-l3": 4, "vrf-route-remote": len(sl), "bgp-peer": 0, "if-route": 0}
    assert {c["iface"] for c in CHECKS if c["node"] == "DC1-POD01-L1" and c["type"] == "bfd" and c["scope"] == "underlay"} == \
        {f"Ethernet{n}/1" for n in (49, 50, 51, 52)}
    esi1 = next(c for c in CHECKS if c["node"] == "DC1-POD01-L1" and c["type"] == "esi")
    assert esi1["members"] == [INTENT["DC1-POD01-L2"]["loopbacks"]["Loopback1"]]
    assert not any(c["type"] in ("vtep", "esi", "vrf-route", "vxlan-if") for c in CHECKS if c["node"] == "DC1-SS1A")


def test_uncabled_link_is_an_intent_problem():
    text = (CFG / "DC1-POD01-S1.cfg").read_text().replace(
        "   neighbor interface Ethernet1/1 peer-group IPv4-UNDERLAY-PEERS remote-as 4201001001\n", "")
    f = build_intent({"DC1-POD01-S1": text})["DC1-POD01-S1"]
    assert f["problems"] == ["cabled fabric link Ethernet1/1 has no 'neighbor interface' line"]
    res = E.check_device(Fake(fixtures()), "DC1-POD01-S1", [c for c in CHECKS if c["node"] == "DC1-POD01-S1"], f)
    assert {r["result"] for r in res} == {"ERROR"}


def test_names():
    assert norm_iface("Et49/1") == "Ethernet49/1" and norm_iface("ethernet3/1") == "Ethernet3/1"
    assert pod_of("DC1-POD01-L1") == "DC1-POD01" and pod_of("DC1-SS1A") == "DC1-SS"


# ------------------------------------------------------------------------------------------------ healthy
@pytest.mark.parametrize("dev", DEVS)
def test_healthy_fixtures_all_pass(dev):
    res = run_dev(fixtures(), dev)
    assert res and {r["result"] for r in res} == {"PASS"}, [r for r in res if r["result"] != "PASS"][:3]


def test_parsers_unnumbered_forms():
    doc = {"vrfs": {"default": {"peers": {"Ethernet1": {"peerState": "Established"},
                                           "fe80::1%Et2": {"peerState": "Active"},
                                           "10.0.0.1": {"peerState": "Established"}}}}}
    assert E.bgp_peers(doc) == {"ips": {"10.0.0.1": "Established"},
                                "ifaces": {"Ethernet1": ["Established"], "Ethernet2": ["Active"]}}
    assert E.bfd_peers({"vrfs": {"default": {"x": {"10.0.0.1": {"a": {"status": "up"}}}}}}) == {"ips": {"10.0.0.1": "up"}, "ifaces": {}}
    assert E.peer_iface("Et3/1", None) == "Ethernet3/1" and E.peer_iface("fe80::1%Ethernet4/1", {}) == "Ethernet4/1"
    assert E.peer_iface("fe80::1", {"interface": "Ethernet5/1(143)"}) == "Ethernet5/1" and E.peer_iface("10.0.0.1", {}) is None
    two = {"vrfs": {"default": {"ipv6Neighbors": {"fe80::1%Et1": {"p": {"status": "up"}, "q": {"status": "down"}}}}}}
    assert E.bfd_peers(two)["ifaces"] == {"Ethernet1": "down"}


# ------------------------------------------------------------------------------------------------ negative controls
def _first_key(d):
    return next(iter(d))


def mut_underlay_active(d):
    p = d["bgp_ipv4"]["vrfs"]["default"]["peers"]
    p[_first_key(p)]["peerState"] = "Active"


def mut_underlay_missing(d):
    p = d["bgp_ipv4"]["vrfs"]["default"]["peers"]
    del p[_first_key(p)]


def mut_overlay_idle(d):
    p = d["bgp_evpn"]["vrfs"]["default"]["peers"]
    p[_first_key(p)]["peerState"] = "Idle"


def mut_bfd_overlay_down(d):
    n = d["bfd"]["vrfs"]["default"]["ipv4Neighbors"]
    n[_first_key(n)]["peerStats"][""]["status"] = "down"


def mut_bfd_underlay_down(d):
    n = d["bfd"]["vrfs"]["default"]["ipv6Neighbors"]
    n[_first_key(n)]["peerStats"][""]["status"] = "down"


def mut_vxlan_down(d):
    d["vxlan_if"]["interfaces"]["Vxlan1"]["lineProtocolStatus"] = "down"


def mut_vtep_gone(d):
    """one remote VTEP missing from the flood list of one VLAN"""
    fl = d["flood"]["vlans"]["1010"]["ip4List"]
    fl.pop()


def _t5_drop(d, ip):
    """remove every type-5 path with next hop ip (vtep-l3 reads the EVPN type-5 table on 4.36.2F, not show vxlan vtep)"""
    for r in d["evpn_t5"]["evpnRoutes"].values():
        r["evpnRoutePaths"] = [p for p in r["evpnRoutePaths"] if p["nextHop"] != ip]


def mut_vtep_l3_gone(d):
    _t5_drop(d, sorted({p["nextHop"] for r in d["evpn_t5"]["evpnRoutes"].values() for p in r["evpnRoutePaths"]})[0])


def mut_vtep_l3_stray(d):
    """the VTEP's paths are gone but its address still appears elsewhere in the reply (a route key, a stray field)"""
    ip = sorted({p["nextHop"] for r in d["evpn_t5"]["evpnRoutes"].values() for p in r["evpnRoutePaths"]})[0]
    _t5_drop(d, ip)
    d["evpn_t5"]["note"] = {"source": ip}
    d["evpn_t5"]["evpnRoutes"][f"RD: {ip}:1 ip-prefix 192.0.2.250/32"] = {"evpnRoutePaths": []}


def mut_bfd_hidden_down(d):
    """two entries for one underlay peer, one up and one down (the old parser reported up)"""
    n = d["bfd"]["vrfs"]["default"]["ipv6Neighbors"]
    n[_first_key(n)]["peerStats"]["second"] = {"status": "down"}


def mut_esi_member_missing(d):
    e = _es(d)
    e["dFPeer"], e["nonDFPeers"], e["forwardingPeers"] = {"ip": ""}, [], []


def mut_esi_df_elected_other_word(d):
    _es(d)["dFElectionState"] = "elected"


def mut_esi_gone(d):
    e = d["esi"]["bgpEvpnInstances"]["VLAN 1010"]["ethernetSegments"]
    del e[_first_key(e)]


def _es(d):
    e = d["esi"]["bgpEvpnInstances"]["VLAN 1010"]["ethernetSegments"]
    return e[_first_key(e)]


def mut_esi_down(d):
    _es(d)["state"] = "down"


def mut_esi_df_pending(d):
    _es(d)["dFElectionState"] = "pending"


def mut_esi_wrong_rt(d):
    _es(d)["importRTs"] = ["02:01:00:01:ff:ff"]
    _es(d)["importRT"] = "02:01:00:01:ff:ff"


def mut_esi_not_all_active(d):
    _es(d)["redundancyMode"] = "singleActive"


def mut_esi_wrong_intf(d):
    _es(d)["intf"] = "Port-Channel9"


def mut_route_gone(d):
    r = d["routes"]["vrfs"]["PROD"]["routes"]
    del r[_first_key(r)]


CONTROLS = [
    ("DC1-POD01-L1", "bgp-underlay", mut_underlay_active), ("DC1-POD01-S1", "bgp-underlay", mut_underlay_missing),
    ("DC1-SS1A", "bgp-underlay", mut_underlay_active), ("DC1-POD01-L1", "bgp-overlay", mut_overlay_idle),
    ("DC1-SS1A", "bgp-overlay", mut_overlay_idle), ("DC1-POD01-L1", "bfd", mut_bfd_overlay_down),
    ("DC1-POD01-L1", "bfd", mut_bfd_underlay_down), ("DC1-POD01-S1", "bfd", mut_bfd_underlay_down),
    ("DC1-POD01-L1", "vxlan-if", mut_vxlan_down), ("DC1-POD01-L1", "vtep", mut_vtep_gone),
    ("DC1-POD01-L1", "vtep-l3", mut_vtep_l3_gone), ("DC1-POD01-L1", "vtep-l3", mut_vtep_l3_stray),
    ("DC1-POD01-L1", "bfd", mut_bfd_hidden_down), ("DC1-POD01-S1", "bfd", mut_bfd_hidden_down),
    ("DC1-POD01-L1", "esi", mut_esi_member_missing), ("DC1-POD01-L1", "esi", mut_esi_df_elected_other_word),
    ("DC1-POD01-L1", "esi", mut_esi_gone), ("DC1-POD01-L1", "esi", mut_esi_down),
    ("DC1-POD01-L1", "esi", mut_esi_df_pending), ("DC1-POD01-L1", "esi", mut_esi_wrong_rt),
    ("DC1-POD01-L1", "esi", mut_esi_not_all_active), ("DC1-POD01-L1", "esi", mut_esi_wrong_intf), ("DC1-POD01-L1", "vrf-route", mut_route_gone),
]


@pytest.mark.parametrize("dev,typ,mutate", CONTROLS, ids=[f"{d}-{t}-{m.__name__}" for d, t, m in CONTROLS])
def test_negative_control_fails_exactly_one(dev, typ, mutate):
    docs = fixtures()
    mutate(docs[dev])
    res = run_dev(docs, dev)
    bad = [r for r in res if r["result"] != "PASS"]
    assert len(bad) == (4 if typ == "vtep-l3" else 1) and {r["result"] for r in bad} == {"FAIL"} \
        and {r["type"] for r in bad} == {typ}, bad  # a VTEP gone from the L3 list fails each of L1's 4 VRFs


def test_command_failure_is_error_only_for_dependent_checks():
    docs = fixtures()
    docs["DC1-POD01-L1"]["routes"] = RuntimeError("boom")
    res = run_dev(docs, "DC1-POD01-L1")
    dep = {"vrf-route", "vrf-route-remote"}                                            # the L1 checks that read the routes reply
    assert {r["type"] for r in res} >= dep and {E.need(c) for c in CHECKS if c["node"] == "DC1-POD01-L1" and c["type"] in dep} == {"routes"}
    assert {r["result"] for r in res if r["type"] in dep} == {"ERROR"} and "boom" in by(res, "vrf-route")[0]["seen"]
    assert {r["result"] for r in res if r["type"] not in dep} == {"PASS"}


def test_non_json_reply_is_error():
    docs = fixtures()
    docs["DC1-SS1A"]["bgp_evpn"] = "garbage"
    assert {r["result"] for r in by(run_dev(docs, "DC1-SS1A"), "bgp-overlay")} == {"ERROR"}


# ------------------------------------------------------------------------------------------------ run + summary
def test_run_checks_skips_unselected_and_summarises(tmp_path):
    docs = fixtures()
    mut_underlay_active(docs["DC1-POD01-L1"])
    res = run_checks(Fake(docs), INTENT, set(DEVS))
    assert {r["result"] for r in res if r["node"] not in DEVS} == {"SKIP"}
    text = pod_summary(res)
    lines = text.splitlines()
    pod = [ln for ln in lines if ln.startswith("DC1-POD01: PASS=")]
    assert len(pod) == 1 and "FAIL=1" in pod[0] and lines[lines.index(pod[0]) + 1].startswith("  FAIL DC1-POD01-L1 ")
    fails = [ln for ln in lines if ln.startswith("  ")]
    assert fails == ["  FAIL DC1-POD01-L1 underlay BGP Ethernet49/1 (AS 4201001000) Established -> Active"]
    assert any(ln.startswith("DC1-SS: ") for ln in lines)


def cfg_dir(tmp_path, names=DEVS):
    d = tmp_path / "cfg"
    d.mkdir(exist_ok=True)
    for n in names:
        (d / f"{n}.cfg").write_text((CFG / f"{n}.cfg").read_text())
    return d


def test_cli_exit_codes_and_out(tmp_path, capsys):
    ns = dict(configs_dir=str(cfg_dir(tmp_path, list(INTENT))), targets=[f"{d}=192.0.2.1" for d in DEVS], only=None, inventory_url=None, branch=None,
              token_env=None, defaults_file=None, group_file=None, scheme="https", timeout=5.0, max_workers=2,
              insecure=True, out=str(tmp_path / "r.json"))
    docs = fixtures()
    assert run(Namespace(**ns), transport=Fake(docs)) == 0
    doc = json.loads((tmp_path / "r.json").read_text())
    assert doc["summary"]["FAIL"] == 0 and doc["summary"]["PASS"] > 0 and doc["summary"]["ERROR"] == 0
    mut_vtep_gone(docs["DC1-POD01-L1"])
    assert run(Namespace(**ns), transport=Fake(docs)) == 1
    assert run(Namespace(**{**ns, "targets": ["NOPE=1.1.1.1"]}), transport=Fake(docs)) == 2
    assert "NOPE" in capsys.readouterr().err


def test_parse_targets_and_usage():
    assert parse_targets(["a=1.2.3.4"]) == {"a": "1.2.3.4"}
    with pytest.raises(ValueError):
        parse_targets(["a"])
    with pytest.raises(SystemExit):
        main(["--configs-dir", str(CFG), "--scheme", "https", "--timeout", "5", "--max-workers", "1"])


# ------------------------------------------------------------------------------------------------ real cEOS 4.36.2F replies
REAL = FIX / "real"


class RealFake:
    """Replies recorded from a cEOS booted on L1's rendered config (no peers up). Any other command is invalid, like on EOS."""

    def __init__(self):
        # the commands as recorded on the real switch, fixed here (not read from E.CMDS, so a changed command shows up)
        self.by_cmd = {"show ip bgp summary vrf all": "bgp_ipv4", "show ipv6 bgp summary vrf all": "bgp_ipv6",
                       "show bgp evpn summary": "bgp_evpn",
                       "show bfd peers": "bfd", "show interfaces Vxlan1": "vxlan_if", "show vxlan vtep": "vtep",
                       "show bgp evpn instance": "esi", "show ip route vrf all": "routes",
                       "show vxlan flood vtep": "flood",
                       "show bgp evpn route-type ip-prefix ipv4 detail": "evpn_t5"}   # vtep-l3 source on 4.36.2F

    def eos_json(self, node, cmd):
        key = self.by_cmd.get(cmd)
        if key is None or not (REAL / node / f"{key}.json").is_file():
            raise RuntimeError(f"Invalid input: {cmd}")
        return json.loads((REAL / node / f"{key}.json").read_text())


def tally(res, typ):
    rows = [r for r in res if r["type"] == typ]
    return {k: sum(1 for r in rows if r["result"] == k) for k in ("PASS", "FAIL", "ERROR")}


def real_run(dev):
    mine = [c for c in CHECKS if c["node"] == dev]
    res = E.check_device(RealFake(), dev, mine, INTENT[dev])
    assert len(res) == len(mine) and not [r for r in res if r["result"] == "ERROR"]
    return res


def test_real_two_ceos_l1_pass_where_up_fail_where_not():
    """Live L1 <-> S1 lab: one unnumbered link, one EVPN session, one BFD pair are up; the rest are not in the lab."""
    res = real_run("DC1-POD01-L1")
    assert tally(res, "bgp-underlay") == {"PASS": 1, "FAIL": 3, "ERROR": 0}   # peer fe80::..%Et49/1 Established
    assert [r["result"] for r in res if r["id"].endswith("bgp-underlay:Ethernet49/1")] == ["PASS"]
    assert tally(res, "bgp-overlay") == {"PASS": 1, "FAIL": 3, "ERROR": 0}    # 10.64.126.1 Established, 3 Active
    assert [r["result"] for r in res if r["id"].endswith("bfd:Ethernet49/1")] == ["PASS"]  # ipv6Neighbors/peerStats/l3intf
    assert tally(res, "bfd") == {"PASS": 2, "FAIL": 6, "ERROR": 0}
    assert {r["result"] for r in by(res, "vxlan-if")} == {"PASS"}
    assert {r["result"] for r in by(res, "vtep")} == {"FAIL"} and "no flood list" in by(res, "vtep")[0]["seen"]  # floodMap {}
    assert {r["result"] for r in by(res, "vtep-l3")} == {"FAIL"}
    # connected SVI subnets present in the VRFs; the recording predates the lab stretched segment, whose subnet is
    # absent there and FAILs, as it must on a box without it
    stretched = {r["id"] for r in by(res, "vrf-route") if r["id"].endswith(":10.95.192.0/24")}
    assert {r["result"] for r in by(res, "vrf-route") if r["id"] not in stretched} == {"PASS"}
    assert len(stretched) == 1 and {r["result"] for r in by(res, "vrf-route") if r["id"] in stretched} == {"FAIL"}
    esi = by(res, "esi")
    assert {r["result"] for r in esi} == {"FAIL"} and all("state down" in r["seen"] and "DF election pending" in r["seen"]
                                                         for r in esi), esi[0]


def test_real_two_ceos_s1_pass_where_up_fail_where_not():
    res = real_run("DC1-POD01-S1")
    assert tally(res, "bgp-underlay") == {"PASS": 1, "FAIL": 15, "ERROR": 0}   # fe80::..%Et1/1 Established
    assert tally(res, "bgp-overlay") == {"PASS": 1, "FAIL": 9, "ERROR": 0}     # 10.64.126.5 Established
    assert tally(res, "bfd") == {"PASS": 2, "FAIL": 24, "ERROR": 0}
    assert [r["result"] for r in res if r["id"].endswith("bfd:Ethernet1/1")] == ["PASS"]


def test_real_l1_old_esi_command_is_error(monkeypatch):
    monkeypatch.setitem(E.CMDS, "esi", "show bgp evpn instance ethernet-segment")
    mine = [c for c in CHECKS if c["node"] == "DC1-POD01-L1"]
    res = E.check_device(RealFake(), "DC1-POD01-L1", mine, INTENT["DC1-POD01-L1"])
    assert {r["result"] for r in by(res, "esi")} == {"ERROR"}


# ------------------------------------------------------------------------------------------------ never a false pass
BASE = dict(targets=None, only=None, inventory_url=None, branch=None, token_env=None, defaults_file=None, group_file=None,
            scheme="https", timeout=5.0, max_workers=2, insecure=True, out=None)


def test_exit_2_when_nothing_selected_or_no_check_ran(tmp_path, capsys):
    d = cfg_dir(tmp_path)
    (d / "EMPTY.cfg").write_text("hostname EMPTY\n")  # a device with no checks at all
    ns = {**BASE, "configs_dir": str(d)}
    assert run(Namespace(**{**ns, "targets": ["EMPTY=192.0.2.9"]}), transport=Fake({})) == 1  # ERROR row, never 0
    assert run(Namespace(**{**ns, "targets": ["DC1-SS1A=192.0.2.1"], "only": ["NOPE"]}), transport=Fake(fixtures())) == 2
    assert "no device selected" in capsys.readouterr().err
    assert run(Namespace(**{**ns, "targets": ["DC1-SS1A=192.0.2.1"]}), transport=Fake(fixtures())) == 0


def test_duplicate_hostname_in_configs_dir_is_refused(tmp_path, capsys):
    d = cfg_dir(tmp_path, ["DC1-SS1A"])
    (d / "copy.cfg").write_text((CFG / "DC1-SS1A.cfg").read_text())
    assert run(Namespace(**{**BASE, "configs_dir": str(d), "targets": ["DC1-SS1A=192.0.2.1"]}), transport=Fake(fixtures())) == 2
    assert "one config per device" in capsys.readouterr().err


def remote_subnet_setup():
    """L2 carries an extra PROD subnet that L1 does not have: L1 must learn it over BGP, not as a connected route."""
    l2 = (CFG / "DC1-POD01-L2.cfg").read_text() + "\ninterface Vlan2999\n   vrf PROD\n   ip address virtual 10.99.1.1/24\n"
    intent = build_intent({"DC1-POD01-L1": (CFG / "DC1-POD01-L1.cfg").read_text(), "DC1-POD01-L2": l2})
    checks = [c for c in expected_checks(intent) if c["node"] == "DC1-POD01-L1" and c["type"] == "vrf-route-remote"]
    return checks, fixtures()["DC1-POD01-L1"]


def test_remote_subnet_must_be_learned_over_bgp():
    checks, docs = remote_subnet_setup()
    assert [c["prefix"] for c in checks] == ["10.99.1.0/24"] and checks[0]["origin"] == "DC1-POD01-L2"
    for route_type, want in ((None, "FAIL"), ("connected", "FAIL"), ("static", "FAIL"), ("eBGP", "PASS"), ("iBGP", "PASS")):
        d = copy.deepcopy(docs)
        if route_type:
            d["routes"]["vrfs"]["PROD"]["routes"]["10.99.1.0/24"] = {"routeType": route_type}
        assert E.judge(checks[0], d)["result"] == want, route_type


def test_vtep_extraction_is_restricted_to_the_vteps_keys():
    doc = {"vteps": {"10.0.0.1": {}}, "interfaces": {"Vxlan1": {"vteps": []}}, "source": "10.0.0.2", "x": ["10.0.0.3"]}
    assert E.vtep_ips(doc) == {"10.0.0.1"}
    assert E.flood_vteps({"vlans": {"10": {"ip4List": ["10.0.0.1"]}}, "other": "10.0.0.9"}) == {"10": {"10.0.0.1"}}


# ------------------------------------------------------------------------------------------------ review round 3
def unusable(doc_by_key):
    docs = fixtures()["DC1-POD01-L1"]
    docs.update(doc_by_key)
    return run_dev({"DC1-POD01-L1": docs}, "DC1-POD01-L1")


def test_selected_device_without_checks_is_an_error_row(tmp_path, capsys):
    d = cfg_dir(tmp_path, ["DC1-SS1A"])
    (d / "BROKEN.cfg").write_text("hostname BROKEN\n")
    out = tmp_path / "r.json"
    ns = {**BASE, "configs_dir": str(d), "targets": ["DC1-SS1A=192.0.2.1", "BROKEN=192.0.2.2"], "out": str(out)}
    assert run(Namespace(**ns), transport=Fake(fixtures())) == 1                      # old code: 0, BROKEN vanished
    rows = [r for r in json.loads(out.read_text())["results"] if r["node"] == "BROKEN"]
    assert [r["result"] for r in rows] == ["ERROR"] and "no expected checks" in rows[0]["seen"]
    assert "ERROR BROKEN" in capsys.readouterr().out


def fake_inventory(hosts):
    from lab.day2.inventory import Inventory
    return lambda options: Inventory(hosts=dict(hosts))


def inv_ns(tmp_path, cfgs, **kw):
    (tmp_path / "f.yml").write_text("{}")
    return Namespace(**{**BASE, "configs_dir": str(cfgs), "inventory_url": "http://x", "branch": "b", "token_env": "T_INFRAHUB_TOKEN",
                        "defaults_file": str(tmp_path / "f.yml"), "group_file": str(tmp_path / "f.yml"), **kw})


def test_infrahub_cabled_link_without_a_check_is_an_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("T_INFRAHUB_TOKEN", "x")
    d = cfg_dir(tmp_path, ["DC1-SS1A"])
    inv = fake_inventory({"DC1-SS1A": "192.0.2.1"})
    out = tmp_path / "r.json"
    ok = lambda a, devices: {"DC1-SS1A": {"links": ["Ethernet1/1", "Ethernet57/1"]}}      # noqa: E731
    assert run(inv_ns(tmp_path, d, out=str(out)), loader=inv, links_loader=ok, transport=Fake(fixtures())) == 0
    assert json.loads(out.read_text())["link_cross_check"] == "RUN"
    bad = lambda a, devices: {"DC1-SS1A": {"links": ["Ethernet1/1", "Ethernet33/1"]}}     # noqa: E731
    assert run(inv_ns(tmp_path, d, out=str(out)), loader=inv, links_loader=bad, transport=Fake(fixtures())) == 1
    assert "Ethernet33/1" in capsys.readouterr().out


def test_inventory_device_without_config_is_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("T_INFRAHUB_TOKEN", "x")
    d = cfg_dir(tmp_path, ["DC1-SS1A"])
    inv = fake_inventory({"DC1-SS1A": "192.0.2.1", "DC1-SS9Z": "192.0.2.9"})
    assert run(inv_ns(tmp_path, d, only=["DC1-SS1A"]), loader=inv, links_loader=lambda a, dv: {},
               transport=Fake(fixtures())) == 2
    assert "DC1-SS9Z" in capsys.readouterr().err


def test_targets_mode_says_link_cross_check_not_run(tmp_path, capsys):
    out = tmp_path / "r.json"
    ns = {**BASE, "configs_dir": str(cfg_dir(tmp_path, ["DC1-SS1A"])), "targets": ["DC1-SS1A=192.0.2.1"], "out": str(out)}
    assert run(Namespace(**ns), transport=Fake(fixtures())) == 0
    assert "SUMMARY link cross-check (Infrahub cabling): NOT RUN" in capsys.readouterr().out
    assert json.loads(out.read_text())["link_cross_check"] == "NOT RUN"


def test_cable_graphql_reply_parsed_to_links():
    from lab.checks.infrahub_links import parse_cables
    def end(dev, name):
        return {"node": {"name": {"value": name}, "device": {"node": {"name": {"value": dev}}}}}
    reply = {"DcimCable": {"edges": [{"node": {"connected_endpoints": {"edges": [end("A", "Ethernet1/1"), end("B", "Ethernet49/1")]}}},
                                     {"node": {"connected_endpoints": {"edges": [end("A", "Ethernet2/1"), end("R1", "Ethernet1")]}}}]}}
    assert parse_cables(reply, {"A", "B"}) == {"A": {"links": ["Ethernet1/1"]}, "B": {"links": ["Ethernet49/1"]}}
    with pytest.raises(ValueError):
        parse_cables({"DcimCable": []}, {"A"})


def test_stray_address_in_flood_reply_is_not_a_learned_vtep():
    vt = next(c for c in CHECKS if c["node"] == "DC1-POD01-L1" and c["type"] == "vtep")
    stray = {"floodMap": {str(vt["vlan"]): {"source": vt["vteps"][0], "ip4List": []}}}
    res = unusable({"flood": stray})
    r = next(x for x in res if x["id"] == vt["id"])
    assert r["result"] == "FAIL" and vt["vteps"][0] in r["seen"]                      # old code: PASS (any IPv4 counted)
    unknown = {"floodMap": {str(vt["vlan"]): {"somethingNew": vt["vteps"]}}}
    assert next(x for x in unusable({"flood": unknown}) if x["id"] == vt["id"])["result"] == "ERROR"


def test_stray_address_in_es_reply_is_not_a_member():
    docs = fixtures()["DC1-POD01-L1"]
    es = next(iter(docs["esi"]["bgpEvpnInstances"]["VLAN 1010"]["ethernetSegments"].values()))
    member = es["forwardingPeers"][0]
    es["dFPeer"], es["nonDFPeers"], es["forwardingPeers"] = {"ip": ""}, [], []
    es["note"] = member
    r = run_dev({"DC1-POD01-L1": docs}, "DC1-POD01-L1")
    first = next(x for x in r if x["type"] == "esi")
    assert first["result"] == "FAIL" and "members not seen" in first["seen"]
    es["nonDFPeers"] = [{"unexpected": member}]
    assert next(x for x in run_dev({"DC1-POD01-L1": docs}, "DC1-POD01-L1") if x["type"] == "esi")["result"] == "ERROR"


@pytest.mark.parametrize("key,bad", [("flood", {"floodMap": []}), ("routes", {"vrfs": {"PROD": []}}),
                                     ("esi", {"bgpEvpnInstances": {"VLAN 1": {"ethernetSegments": []}}}),
                                     ("evpn_t5", {"evpnRoutes": []}),   # vtep-l3 reads evpn_t5 on 4.36.2F, no check reads vtep
                                     ("bgp_ipv4", {"vrfs": {"default": {"peers": []}}})])
def test_malformed_reply_is_error_rows_not_a_crash(key, bad):
    res = unusable({key: bad})                                                         # old code: raises
    assert any(r["result"] == "ERROR" for r in res)
    assert len(res) == len([c for c in CHECKS if c["node"] == "DC1-POD01-L1"])


@pytest.mark.parametrize("key,typ", [("bgp_ipv4", "bgp-underlay"), ("bgp_evpn", "bgp-overlay"), ("bfd", "bfd"),
                                     ("routes", "vrf-route"), ("esi", "esi"), ("vxlan_if", "vxlan-if")])
@pytest.mark.parametrize("bad", [[], {"foo": 1}])
def test_wrong_shape_reply_is_error_not_fail(key, typ, bad):
    res = unusable({key: bad})
    assert {r["result"] for r in by(res, typ)} == {"ERROR"}                            # old code: FAIL


def test_two_sessions_on_one_interface_all_must_be_established():
    docs = fixtures()["DC1-POD01-L1"]
    peers = docs["bgp_ipv4"]["vrfs"]["default"]["peers"]
    k = _first_key(peers)
    docs["bgp_ipv4"]["vrfs"]["default"]["peers"] = {"fe80::99%" + k: {"peerState": "Active"}, **peers}
    res = run_dev({"DC1-POD01-L1": docs}, "DC1-POD01-L1")
    row = next(r for r in res if r["id"].endswith(f"bgp-underlay:{k}"))
    assert row["result"] == "FAIL" and "Active" in row["seen"]                          # old code: last wins


def test_es_without_route_target_or_members_is_error():
    base = next(c for c in CHECKS if c["type"] == "esi" and c["node"] == "DC1-POD01-L1")
    d = {"esi": fixtures()["DC1-POD01-L1"]["esi"]}
    assert E.judge({**base, "rt": None}, d)["result"] == "ERROR"
    assert E.judge({**base, "members": []}, d)["result"] == "ERROR"
    assert E.judge(base, d)["result"] == "PASS"


@pytest.mark.parametrize("route_type", ["eBGP", "static", None])
def test_local_svi_subnet_must_be_connected(route_type):
    c = next(x for x in CHECKS if x["node"] == "DC1-POD01-L1" and x["type"] == "vrf-route")
    d = {"routes": fixtures()["DC1-POD01-L1"]["routes"]}
    d["routes"]["vrfs"][c["vrf"]]["routes"][c["prefix"]] = {"routeType": route_type}
    assert E.judge(c, d)["result"] == "FAIL"                                           # old code: PASS


# ------------------------------------------------------------------------------------------------ review round 4: cabling data
def _end(dev, name):
    return {"node": {"name": {"value": name}, "device": {"node": {"name": {"value": dev}}}}}


def _cable(a, b):
    return {"node": {"connected_endpoints": {"edges": [a, b]}}}


def test_cable_endpoint_without_names_raises():
    from lab.checks.infrahub_links import parse_cables
    empty = _cable({"node": {}}, _end("B", "Ethernet49/1"))                              # fragment did not match: empty node
    with pytest.raises(ValueError, match="without device name or interface name"):
        parse_cables({"DcimCable": {"edges": [empty]}}, {"A", "B"})
    with pytest.raises(ValueError, match="2"):
        parse_cables({"DcimCable": {"edges": [{"node": {"connected_endpoints": {"edges": [_end("A", "Ethernet1/1")]}}}]}}, {"A"})


def test_zero_fabric_links_raises():
    from lab.checks.infrahub_links import parse_cables
    with pytest.raises(ValueError, match="no fabric cable links"):
        parse_cables({"DcimCable": {"edges": []}}, {"A", "B"})
    with pytest.raises(ValueError, match="no fabric cable links"):
        parse_cables({"DcimCable": {"edges": [_cable(_end("A", "Ethernet1/1"), _end("R1", "Ethernet1"))]}}, {"A", "B"})


def test_cable_check_with_no_data_exits_2(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("T_INFRAHUB_TOKEN", "x")
    from lab.checks.infrahub_links import parse_cables
    d = cfg_dir(tmp_path, ["DC1-SS1A"])
    empty = lambda a, devices: parse_cables({"DcimCable": {"edges": []}}, devices)         # noqa: E731
    assert run(inv_ns(tmp_path, d), loader=fake_inventory({"DC1-SS1A": "192.0.2.1"}), links_loader=empty,
               transport=Fake(fixtures())) == 2
    assert "no fabric cable links" in capsys.readouterr().err


def test_routed_config_but_no_cabled_links_for_device_is_error(tmp_path, monkeypatch):
    monkeypatch.setenv("T_INFRAHUB_TOKEN", "x")
    d = cfg_dir(tmp_path, ["DC1-SS1A", "DC1-POD01-S1"])
    out = tmp_path / "r.json"
    only_s1 = lambda a, devices: {"DC1-POD01-S1": {"links": [f"Ethernet{n}/1" for n in range(1, 9)]}}   # noqa: E731
    inv = fake_inventory({"DC1-SS1A": "192.0.2.1", "DC1-POD01-S1": "192.0.2.2"})
    run(inv_ns(tmp_path, d, out=str(out)), loader=inv, links_loader=only_s1, transport=Fake(fixtures()))
    rows = [r for r in json.loads(out.read_text())["results"] if r["node"] == "DC1-SS1A"]
    assert rows and {r["result"] for r in rows} == {"ERROR"} and "no cabled links" in rows[0]["seen"]


def _fake_sdk(monkeypatch, pages, count):
    import sys
    import types
    mod = types.ModuleType("infrahub_sdk")
    mod.Config = lambda **kw: kw
    seen = []

    class Client:
        def __init__(self, **kw):
            pass

        def execute_graphql(self, query, variables, branch_name):
            seen.append(variables["offset"])
            i = variables["offset"] // 2
            return {"DcimCable": {"count": count, "edges": pages[i] if i < len(pages) else []}}

    mod.InfrahubClientSync = Client
    monkeypatch.setitem(sys.modules, "infrahub_sdk", mod)
    monkeypatch.setenv("T_INFRAHUB_TOKEN", "x")
    import lab.checks.infrahub_links as L
    monkeypatch.setattr(L, "PAGE", 2)
    return seen


def test_cable_paging_count_mismatch_raises(monkeypatch):
    from lab.checks.infrahub_links import fetch_cable_links
    c = [_cable(_end("A", f"Ethernet{n}/1"), _end("B", f"Ethernet{n + 48}/1")) for n in range(1, 4)]
    a = Namespace(inventory_url="http://x", token_env="T_INFRAHUB_TOKEN", branch="b")
    _fake_sdk(monkeypatch, [c[:2], c[2:]], 3)
    assert fetch_cable_links(a, {"A", "B"})["A"]["links"] == ["Ethernet1/1", "Ethernet2/1", "Ethernet3/1"]
    _fake_sdk(monkeypatch, [c[:2], c[2:]], 4)                                             # a cable missing between pages
    with pytest.raises(ValueError, match="count is 4"):
        fetch_cable_links(a, {"A", "B"})


# ------------------------------------------------------------------------------------------------ border pod
from lab.checks.intent import LAB_ONLY_TYPES, SINGLE_BOX_TYPES, on_single_box  # noqa: E402

BORDER = sorted(d for d in INTENT if "-BORDER-" in d)
BORDER_HAND = ("DC1-BORDER-BL1", "DC1-BORDER-DCI1", "DC1-BORDER-EDGE1", "DC1-BORDER-SL1")   # hand-made 'everything up' docs


def mine(dev):
    return [c for c in CHECKS if c["node"] == dev]


def border_docs():
    return {dev: {p.stem: json.loads(p.read_text()) for p in (FIX / dev).glob("*.json")} for dev in BORDER_HAND}


def test_border_vrf_neighbors_are_not_evpn_overlay_peers():
    """`neighbor` lines inside `vrf TRANSIT` (edge sessions) belong to that VRF, not to the EVPN overlay (old: 12 overlay)."""
    bl = INTENT["DC1-BORDER-BL1"]
    evpn_group = {ip for ip, _ in bl["overlay"]}
    transit = [(v, ip) for v, ip, _ in bl["bgp_peers"]]
    assert len(bl["overlay"]) == 8 and transit and {v for v, _ in transit} == {"TRANSIT"}
    assert not evpn_group & {ip for _, ip in transit}
    assert {c["type"] for c in mine("DC1-BORDER-BL1") if c.get("peer") in {ip for _, ip in transit}} == {"bgp-peer"}


def test_border_numbered_default_peers_by_address_family():
    """EVPN = activated (itself or its peer group) under `address-family evpn`; other numbered peers are bgp-peer."""
    dci, edge, sl = INTENT["DC1-BORDER-DCI1"], INTENT["DC1-BORDER-EDGE1"], INTENT["DC1-BORDER-SL1"]
    core = [ip for ip, asn in dci["overlay"] if asn != dci["underlay"][0][1]]
    assert len(dci["overlay"]) == 9 and len(core) == 1                                  # 8 SS + the remote DCI loopback
    assert {v for v, _, _ in dci["bgp_peers"]} == {"default"} and len(dci["bgp_peers"]) == 4
    assert edge["overlay"] == [] and {v for v, _, _ in edge["bgp_peers"]} == {"default"} and len(edge["bgp_peers"]) == 16
    assert {v for v, _, _ in sl["bgp_peers"]} == set(sl["vrf_vnis"]) and len(sl["bgp_peers"]) == 6   # 5 IPv4 + 1 IPv6
    assert INTENT["DC1-POD01-L1"]["bgp_peers"] == [] and INTENT["DC1-SS1A"]["bgp_peers"] == []


def test_border_connected_routed_ports():
    edge = [c for c in mine("DC1-BORDER-EDGE1") if c["type"] == "if-route"]
    bl = [c for c in mine("DC1-BORDER-BL1") if c["type"] == "if-route"]
    assert len(edge) == 8 and {c["vrf"] for c in edge} == {"default"}
    assert len(bl) == 4 and {c["vrf"] for c in bl} == {"TRANSIT"} and all(c["iface"].startswith("Ethernet") for c in bl)
    assert not [c for c in CHECKS if c["type"] == "if-route" and "-BORDER-" not in c["node"]]


def test_border_dmz_has_no_derived_check():
    """DMZ: L2 trunks + Loopback0 only; a selected DMZ is one ERROR row (never a silent pass), see d306 open item."""
    assert mine("DC1-BORDER-DMZ1") == [] and mine("DC2-BORDER-DMZ1") == []
    assert [r["result"] for r in run_checks(Fake({}), INTENT, {"DC1-BORDER-DMZ1"}) if r["node"] == "DC1-BORDER-DMZ1"] == ["ERROR"]


def test_single_box_split_covers_every_check_type():
    assert not SINGLE_BOX_TYPES & LAB_ONLY_TYPES
    assert {c["type"] for c in CHECKS} <= SINGLE_BOX_TYPES | LAB_ONLY_TYPES
    assert set(E.NEEDS) == SINGLE_BOX_TYPES | LAB_ONLY_TYPES


def incomplete(dev):
    """ES checks whose other member has no baseline config (DC1-BORDER-SL2 is not rendered in tests/expected-configs):
    ERROR 'intent incomplete' by design, never PASS."""
    return {c["id"] for c in mine(dev) if c["type"] == "esi" and not c["members"]}


def test_border_service_leaf_es_without_member_config_is_error():
    res = E.check_device(Fake(border_docs()), "DC1-BORDER-SL1", mine("DC1-BORDER-SL1"), INTENT["DC1-BORDER-SL1"])
    rows = [r for r in res if r["id"] in incomplete("DC1-BORDER-SL1")]
    assert len(rows) == len(INTENT["DC1-BORDER-SL1"]["esis"]) > 0
    assert {r["result"] for r in rows} == {"ERROR"} and all("no other ES member" in r["seen"] for r in rows)


@pytest.mark.parametrize("dev", BORDER_HAND)
def test_border_healthy_fixtures_all_pass(dev):
    res = E.check_device(Fake(border_docs()), dev, mine(dev), INTENT[dev])
    res = [r for r in res if r["id"] not in incomplete(dev)]
    assert res and len(res) == len(mine(dev)) - len(incomplete(dev)) and {r["result"] for r in res} == {"PASS"}, \
        [r for r in res if r["result"] != "PASS"][:3]


def _pick(dev, typ, pred=lambda c: True):
    return next(c for c in mine(dev) if c["type"] == typ and pred(c))


def _v6(c):
    return ":" in c["peer"]


def bmut_peer_state(state, reply_of):
    def m(d, c):
        d[reply_of(c)]["vrfs"][c["vrf"]]["peers"][c["peer"]]["peerState"] = state
    m.__name__ = f"peer_{state}"
    return m


def bmut_peer_gone(d, c):
    del d["bgp_ipv6" if _v6(c) else "bgp_ipv4"]["vrfs"][c["vrf"]]["peers"][c["peer"]]


def bmut_peer_only_in_evpn(d, c):
    """the session is up but only in the EVPN reply: a VRF/IPv4 session must be read from its own VRF table"""
    key = "bgp_ipv6" if _v6(c) else "bgp_ipv4"
    p = d[key]["vrfs"][c["vrf"]]["peers"].pop(c["peer"])
    d["bgp_evpn"]["vrfs"]["default"]["peers"][c["peer"]] = p


def bmut_peer_in_other_vrf(d, c):
    key = "bgp_ipv6" if _v6(c) else "bgp_ipv4"
    p = d[key]["vrfs"][c["vrf"]]["peers"].pop(c["peer"])
    d[key]["vrfs"].setdefault("default" if c["vrf"] != "default" else "PROD", {"peers": {}})["peers"][c["peer"]] = p


def bmut_ifroute_gone(d, c):
    del d["routes"]["vrfs"][c["vrf"]]["routes"][c["prefix"]]


def bmut_ifroute_learned(d, c):
    d["routes"]["vrfs"][c["vrf"]]["routes"][c["prefix"]]["routeType"] = "eBGP"


def bmut_ifroute_other_vrf(d, c):
    r = d["routes"]["vrfs"][c["vrf"]]["routes"].pop(c["prefix"])
    d["routes"]["vrfs"].setdefault("default" if c["vrf"] != "default" else "PROD", {"routes": {}})["routes"][c["prefix"]] = r


def bmut_overlay_idle(d, c):
    d["bgp_evpn"]["vrfs"]["default"]["peers"][c["peer"]]["peerState"] = "Idle"


def bmut_routes_remote_gone(d, c):
    del d["routes"]["vrfs"][c["vrf"]]["routes"][c["prefix"]]


V4V6 = lambda c: "bgp_ipv6" if _v6(c) else "bgp_ipv4"   # noqa: E731
BORDER_CONTROLS = [
    ("DC1-BORDER-BL1", "bgp-peer", lambda c: c["vrf"] == "TRANSIT" and not _v6(c), bmut_peer_state("Active", V4V6)),
    ("DC1-BORDER-BL1", "bgp-peer", lambda c: c["vrf"] == "TRANSIT" and _v6(c), bmut_peer_state("Idle", V4V6)),
    ("DC1-BORDER-BL1", "bgp-peer", lambda c: c["vrf"] == "TRANSIT" and not _v6(c), bmut_peer_only_in_evpn),
    ("DC1-BORDER-BL1", "bgp-peer", lambda c: c["vrf"] == "TRANSIT" and not _v6(c), bmut_peer_in_other_vrf),
    ("DC1-BORDER-EDGE1", "bgp-peer", lambda c: not _v6(c), bmut_peer_gone),
    ("DC1-BORDER-EDGE1", "bgp-peer", _v6, bmut_peer_gone),
    ("DC1-BORDER-DCI1", "bgp-peer", lambda c: True, bmut_peer_state("Connect", V4V6)),
    ("DC1-BORDER-SL1", "bgp-peer", _v6, bmut_peer_state("OpenSent", V4V6)),
    ("DC1-BORDER-SL1", "bgp-peer", lambda c: c["vrf"] == "PROD", bmut_peer_gone),
    ("DC1-BORDER-EDGE1", "if-route", lambda c: True, bmut_ifroute_gone),
    ("DC1-BORDER-BL1", "if-route", lambda c: True, bmut_ifroute_learned),
    ("DC1-BORDER-BL1", "if-route", lambda c: True, bmut_ifroute_other_vrf),
    ("DC1-BORDER-DCI1", "bgp-overlay", lambda c: c["remote_as"] != INTENT["DC1-BORDER-DCI1"]["underlay"][0][1], bmut_overlay_idle),
    ("DC1-BORDER-SL1", "vrf-route", lambda c: True, bmut_ifroute_gone),
    ("DC1-BORDER-BL1", "vrf-route-remote", lambda c: "-BORDER-SL" in c["origin"], bmut_routes_remote_gone),
]


@pytest.mark.parametrize("dev,typ,pred,mutate", BORDER_CONTROLS,
                         ids=[f"{d}-{t}-{m.__name__}-{i}" for i, (d, t, _, m) in enumerate(BORDER_CONTROLS)])
def test_border_negative_control_fails_exactly_one(dev, typ, pred, mutate):
    docs = border_docs()
    c = _pick(dev, typ, pred)
    mutate(docs[dev], c)
    res = E.check_device(Fake(docs), dev, mine(dev), INTENT[dev])
    bad = [r for r in res if r["result"] != "PASS" and r["id"] not in incomplete(dev)]
    assert [r["id"] for r in bad] == [c["id"]] and bad[0]["result"] == "FAIL", bad


def test_border_ipv6_summary_failure_is_error_only_for_ipv6_sessions():
    docs = border_docs()
    docs["DC1-BORDER-EDGE1"]["bgp_ipv6"] = RuntimeError("Invalid input")
    res = E.check_device(Fake(docs), "DC1-BORDER-EDGE1", mine("DC1-BORDER-EDGE1"), INTENT["DC1-BORDER-EDGE1"])
    err = {r["id"] for r in res if r["result"] == "ERROR"}
    assert err == {c["id"] for c in mine("DC1-BORDER-EDGE1") if c["type"] == "bgp-peer" and _v6(c)} and err
    assert {r["result"] for r in res if r["id"] not in err} == {"PASS"}


# ---------------- recorded single-box cEOS replies: skipped only while the recording is absent
def _recorded(dev):
    return (REAL / dev).is_dir() and any((REAL / dev).glob("*.json"))


@pytest.mark.parametrize("dev", [d for d in BORDER if mine(d)])
def test_border_single_box_recording(dev):
    """One cEOS booted on the device's rendered config, routed ports wired to docker bridges, no BGP neighbour present:
    single-box checks (config-derived: Vxlan1, connected SVI / routed-port subnets) PASS; every session / EVPN check FAILs
    (lab-only). Any ERROR (missing reply, unreadable shape) fails the test."""
    if not _recorded(dev):
        pytest.skip(f"recorded cEOS replies for {dev} absent ({(REAL / dev).relative_to(ROOT)}): run the single-box recorder and bring back "
                    f"$LOGDIR/fixtures")
    res = E.check_device(RealFake(), dev, mine(dev), INTENT[dev])
    assert len(res) == len(mine(dev))
    assert not [r for r in res if r["result"] == "ERROR" and r["id"] not in incomplete(dev)], \
        [r for r in res if r["result"] == "ERROR"][:3]
    res = [r for r in res if r["id"] not in incomplete(dev)]
    ok1 = {c["id"] for c in mine(dev) if on_single_box(c)}
    single = [r for r in res if r["id"] in ok1]
    lab_set = [r for r in res if r["id"] not in ok1]
    assert {r["result"] for r in single} <= {"PASS"}, [r for r in single if r["result"] != "PASS"][:3]
    assert {r["result"] for r in lab_set} <= {"FAIL"}, [r for r in lab_set if r["result"] != "FAIL"][:3]


def test_border_recording_negative_control(tmp_path, monkeypatch):
    """The recording test fails on a recording that lacks a connected subnet (shown with a synthetic recording)."""
    dev = "DC1-BORDER-EDGE1"
    good = border_docs()[dev]
    for k, v in good.items():
        doc = copy.deepcopy(v)
        if k.startswith("bgp_"):
            for vrf in doc["vrfs"].values():
                for p in vrf["peers"].values():
                    p["peerState"] = "Active"
        (tmp_path / dev).mkdir(exist_ok=True)
        (tmp_path / dev / f"{k}.json").write_text(json.dumps(doc))
    monkeypatch.setattr(sys.modules[__name__], "REAL", tmp_path)
    test_border_single_box_recording(dev)                                              # sessions down, routes there: PASS
    r = json.loads((tmp_path / dev / "routes.json").read_text())
    c = _pick(dev, "if-route")
    del r["vrfs"][c["vrf"]]["routes"][c["prefix"]]
    (tmp_path / dev / "routes.json").write_text(json.dumps(r))
    with pytest.raises(AssertionError):
        test_border_single_box_recording(dev)
    (tmp_path / dev / "routes.json").write_text(json.dumps(good["routes"]))
    (tmp_path / dev / "bgp_ipv6.json").unlink()                                       # a missing reply is ERROR, not a skip
    with pytest.raises(AssertionError):
        test_border_single_box_recording(dev)


def test_evpn_domains_limit_learned_vteps():
    """A DCI gateway (`domain remote`) re-originates: a DC1 leaf learns DC1 VTEPs only; the DC1 DCI also learns its
    remote-domain peer. Old code expected every VTEP of both DCs on every device (L1 failed with 10.96.63.x missing)."""
    from lab.checks.intent import evpn_domains
    dom = evpn_domains(INTENT)
    dc1 = {d for d in INTENT if dom[d] == dom["DC1-POD01-L1"]}
    assert {"DC1-BORDER-BL1", "DC1-BORDER-SL1", "DC1-BORDER-DCI1", "DC1-SS1A"} <= dc1 and not {d for d in dc1 if d.startswith("DC2-")}
    vtep = lambda d: INTENT[d]["loopbacks"][INTENT[d]["vxlan_source"]]   # noqa: E731
    l1 = _pick("DC1-POD01-L1", "vtep-l3")
    assert vtep("DC1-BORDER-SL1") in l1["vteps"] and vtep("DC2-BORDER-SL1") not in l1["vteps"]
    dci = _pick("DC1-BORDER-DCI1", "vtep-l3")
    assert vtep("DC2-BORDER-DCI1") in dci["vteps"] and vtep("DC2-BORDER-BL1") not in dci["vteps"]
    assert INTENT["DC1-BORDER-DCI1"]["overlay_remote"] == {INTENT["DC2-BORDER-DCI1"]["loopbacks"]["Loopback0"]}


# ---------------- single-box recorder (lab/checks/record.py)
from lab.checks import record as R  # noqa: E402

LAB = R.load_lab(ROOT.parent / "lab" / "checks" / "border_record_lab.yml")
HASH = "$6$abcdefgh$" + "A" * 86


def test_record_device_list_is_every_border_baseline():
    assert R.devices(CFG, LAB) == BORDER and len(BORDER) == 10


def test_record_plan_startup_config_and_wires(tmp_path, monkeypatch):
    monkeypatch.setenv("EOS_USERNAME", "probe")
    monkeypatch.setenv("EOS_PASSWORD_HASH", HASH)
    text = (CFG / "DC1-BORDER-BL1.cfg").read_text()
    r = R.plan(CFG / "DC1-BORDER-BL1.cfg", LAB, tmp_path)
    sc = (tmp_path / "startup-config").read_text()
    assert R.MARKER not in sc and f"username probe privilege 15 role network-admin secret sha512 {HASH}" in sc
    mg = sc.split("interface Management1\n", 1)[1].split("\n!", 1)[0]
    assert f"   ip address {LAB['mgmt_ip']}/24" in mg and "vrf MGMT" in mg
    changed = [(a, b) for a, b in zip(text.splitlines(), sc.splitlines()) if a != b]
    assert len(sc.splitlines()) == len(text.splitlines()) and len(changed) == 2                # marker + Management1 address
    ifr = [c for c in mine("DC1-BORDER-BL1") if c["type"] == "if-route"]
    assert [(w["iface"], w["vrf"], w["subnet"]) for w in r["wires"]] == [(c["iface"], c["vrf"], c["prefix"]) for c in ifr]
    m = json.loads((tmp_path / "EosIntfMapping.json").read_text())
    assert m == {"ManagementIntf": {"eth0": "Management1"}, "EthernetIntf": {w["eth"]: w["iface"] for w in r["wires"]}}
    assert [w["eth"] for w in r["wires"]] == [f"eth{i}" for i in range(1, len(ifr) + 1)]
    assert sorted(w["network"] for w in r["wires"]) == [w["network"] for w in r["wires"]]      # name order == eth order
    assert R.wires((CFG / "DC1-BORDER-SL1.cfg").read_text(), LAB) == []                     # SVIs only, nothing to wire


@pytest.mark.parametrize("text,user,h", [("hostname X\n", "probe", HASH), ("x\n__VAULT_INCLUDE_AAA_SECRETS__\n", "probe", "plain"),
                                         ("x\n__VAULT_INCLUDE_AAA_SECRETS__\n", "Bad User", HASH)])
def test_record_startup_config_refuses(text, user, h):
    with pytest.raises(ValueError):
        R.startup_config(text, LAB, user, h)


class _Inactive(Exception):
    code = 1000


class _Seq:
    def __init__(self, seq):
        self.seq, self.calls = list(seq), 0

    def eos_json(self, node, cmd):
        self.calls += 1
        x = self.seq.pop(0) if len(self.seq) > 1 else self.seq[0]
        if isinstance(x, Exception):
            raise x
        return x


def _clock():
    t = [0.0]
    return (lambda s: t.__setitem__(0, t[0] + s)), (lambda: t[0])


def test_record_waits_while_bgp_inactive():
    sleep, clock = _clock()
    r = R.wait_bgp(_Seq([_Inactive("BGP inactive"), _Inactive("x"), {"vrfs": {}}]), "n", LAB, sleep, clock)
    assert r["ready"] and r["inactive_replies"] == 2
    sleep, clock = _clock()
    assert R.wait_bgp(_Seq([_Inactive("BGP inactive")]), "n", LAB, sleep, clock)["ready"] is False
    with pytest.raises(RuntimeError):
        R.wait_bgp(_Seq([RuntimeError("Invalid input")]), "n", LAB, sleep, clock)


def _edge_down():
    docs = copy.deepcopy(border_docs()["DC1-BORDER-EDGE1"])
    for k in ("bgp_ipv4", "bgp_ipv6"):
        for v in docs[k]["vrfs"].values():
            for p in v["peers"].values():
                p["peerState"] = "Active"
    return docs


def test_record_writes_every_command_and_verdict(tmp_path):
    docs = _edge_down()
    for k in E.CMDS:
        docs.setdefault(k, {"vrfs": {}} if k.startswith("bgp") or k == "bfd" else {"interfaces": {}} if k == "vxlan_if" else {})
    errs = R.record(Fake({"DC1-BORDER-EDGE1": docs}), "DC1-BORDER-EDGE1", tmp_path / "e")
    assert errs == {} and sorted(p.stem for p in (tmp_path / "e").glob("*.json")) == sorted(E.CMDS)
    v = R.verdict(INTENT, "DC1-BORDER-EDGE1", tmp_path / "e")
    assert v["ok"] and v["single_box_pass"] == v["single_box_total"] == 8 and v["lab_fail"] == v["lab_total"] == 16
    c = _pick("DC1-BORDER-EDGE1", "if-route")                                           # negative: one connected subnet gone
    r = json.loads((tmp_path / "e" / "routes.json").read_text())
    del r["vrfs"][c["vrf"]]["routes"][c["prefix"]]
    (tmp_path / "e" / "routes.json").write_text(json.dumps(r))
    v = R.verdict(INTENT, "DC1-BORDER-EDGE1", tmp_path / "e")
    assert not v["ok"] and [b["id"] for b in v["bad"]] == [c["id"]]
    (tmp_path / "e" / "routes.json").write_text(json.dumps(docs["routes"]))
    p = json.loads((tmp_path / "e" / "bgp_ipv4.json").read_text())                      # negative: a session Established
    next(iter(next(iter(p["vrfs"].values()))["peers"].values()))["peerState"] = "Established"
    (tmp_path / "e" / "bgp_ipv4.json").write_text(json.dumps(p))
    assert not R.verdict(INTENT, "DC1-BORDER-EDGE1", tmp_path / "e")["ok"]


def test_record_failing_command_is_listed_not_written(tmp_path):
    docs = _edge_down()
    for k in E.CMDS:
        docs.setdefault(k, RuntimeError("Invalid input"))
    errs = R.record(Fake({"n": docs}), "n", tmp_path / "x")
    assert set(errs) == set(E.CMDS) - set(_edge_down()) and not (tmp_path / "x" / "esi.json").exists()


def test_record_wait_routes_until_present():
    c = _pick("DC1-BORDER-EDGE1", "if-route")
    full = border_docs()["DC1-BORDER-EDGE1"]["routes"]
    part = copy.deepcopy(full)
    del part["vrfs"][c["vrf"]]["routes"][c["prefix"]]
    sleep, clock = _clock()
    r = R.wait_routes(_Seq([part, part, full]), "n", mine("DC1-BORDER-EDGE1"), LAB, sleep, clock)
    assert r["present"] == r["wanted"] == 8
    sleep, clock = _clock()
    r = R.wait_routes(_Seq([part]), "n", mine("DC1-BORDER-EDGE1"), LAB, sleep, clock)
    assert r["present"] == 7 and r["seconds"] >= LAB["settle_timeout_s"]


def test_record_device_verdict_ignores_only_unneeded_command_errors():
    v = {"ok": True, "needed": ["bgp_ipv4", "routes"]}
    up = {"ok": True}
    assert R.device_ok({"errors": {"vxlan_if": "Interface does not exist"}, "bgp": {"ready": True}, "ports": up}, v)
    assert not R.device_ok({"errors": {"routes": "boom"}, "bgp": {"ready": True}, "ports": up}, v)
    assert not R.device_ok({"errors": {}, "bgp": {"ready": False}, "ports": up}, v)
    assert not R.device_ok({"errors": {}, "bgp": {"ready": None}, "ports": up}, {**v, "ok": False})


# ---------------- recorder access path: docker exec Cli (default) or eAPI, same files (eAPI on the lab address never answered)
class _FakeDocker:
    """DockerExecTransport.exec stand-in: replies `<cmd> | json` from docs (same documents the eAPI fake returns)."""

    def __init__(self, docs, special=None):
        self.docs, self.special, self.calls = docs, list(special or []), []
        self.by_cmd = {v: k for k, v in E.CMDS.items()}

    def exec(self, container, argv, timeout=None):
        self.calls.append((container, argv, timeout))
        if self.special:                                                                   # the last scripted reply repeats
            return self.special.pop(0) if len(self.special) > 1 else self.special[0]
        assert argv[:3] == ["Cli", "-p", "15"] and argv[4].endswith(" | json")
        v = self.docs.get(self.by_cmd.get(argv[4][:-len(" | json")]))
        if v is None or isinstance(v, Exception):
            return 1, "", "% Invalid input"
        return 0, json.dumps(v), ""


def _edge_all():
    docs = _edge_down()
    for k in E.CMDS:
        docs.setdefault(k, {"vrfs": {}} if k.startswith("bgp") or k == "bfd" else {"interfaces": {}} if k == "vxlan_if" else {})
    return docs


@pytest.mark.parametrize("kind", ["eapi", "docker"])
def test_record_same_files_through_either_transport(tmp_path, kind):
    docs = _edge_all()
    t = Fake({"DC1-BORDER-EDGE1": docs}) if kind == "eapi" else R.DockerCli("ap-x", 30, _FakeDocker(docs))
    sleep, clock = _clock()
    assert R.wait_bgp(t, "DC1-BORDER-EDGE1", LAB, sleep, clock)["ready"]
    assert R.record(t, "DC1-BORDER-EDGE1", tmp_path / kind) == {}
    got = {p.name: json.loads(p.read_text()) for p in (tmp_path / kind).glob("*.json")}
    assert got == {f"{k}.json": docs[k] for k in E.CMDS}
    assert R.verdict(INTENT, "DC1-BORDER-EDGE1", tmp_path / kind)["ok"]
    if kind == "docker":
        assert {c[0] for c in t.docker.calls} == {"ap-x"} and {c[2] for c in t.docker.calls} == {30}


def test_docker_cli_errors_raise_with_eos_text():
    cli = R.DockerCli("c", 30, _FakeDocker({}, [(1, "", "% BGP inactive"), (0, '{"errors": ["BGP inactive"]}', ""),
                                               (0, "not json", ""), (124, "", "timeout")]))
    for want in ("BGP inactive", "BGP inactive", "not JSON", "rc 124"):
        with pytest.raises(R.CliError, match=want):
            cli.eos_json("n", E.CMDS["bgp_ipv4"])
    sleep, clock = _clock()                                                                 # 'BGP inactive' over docker is retried
    seq = R.DockerCli("c", 30, _FakeDocker({}, [(1, "", "% BGP inactive"), (0, '{"vrfs": {}}', "")]))
    assert R.wait_bgp(seq, "n", LAB, sleep, clock) == {"ready": True, "seconds": LAB["poll_s"], "inactive_replies": 1,
                                                        "timeouts": 0, "last_error": "CliError: rc 1: % BGP inactive"}


def test_cli_readiness_per_try_and_overall_timeout():
    sleep, clock = _clock()
    fd = _FakeDocker({}, [(124, "", "timeout"), (1, "", "% not ready"), (0, '{"version": "4.36.2F"}', "")])
    r = R.wait_cli(R.DockerCli("c", LAB["cli_try_timeout_s"], fd), LAB, sleep, clock)
    assert r["ready"] and r["tries"] == 3 and r["version"] == "4.36.2F" and "rc 1" in r["last_error"]
    assert {c[2] for c in fd.calls} == {LAB["cli_try_timeout_s"]} and fd.calls[0][1][4] == "show version | json"
    sleep, clock = _clock()
    r = R.wait_cli(R.DockerCli("c", 5, _FakeDocker({}, [(124, "", "timeout")])), LAB, sleep, clock)
    assert not r["ready"] and r["seconds"] >= LAB["cli_up_timeout_s"] and "timeout" in r["last_error"]


# ---------------- port gate: every planned EOS port link-up with its rendered address; docker ethN order
# is information only (no recorded reply depends on which bridge sits behind which port: no port has a peer)
def _bl_wires():
    return R.wires((CFG / "DC1-BORDER-BL1.cfg").read_text(), LAB)


def _port_docs(ws):
    st = {"interfaceStatuses": {w["iface"]: {"linkStatus": "connected", "lineProtocolStatus": "up"} for w in ws}}
    br = {"interfaces": {w["iface"]: {"name": w["iface"], "interfaceStatus": "connected", "lineProtocolStatus": "up",
                                      "interfaceAddress": {"ipAddr": {"address": w["address"].split("/")[0],
                                                                      "maskLen": int(w["address"].split("/")[1])}}}
                         for w in ws}}
    return st, br


def test_wires_carry_the_rendered_address():
    ws = _bl_wires()
    assert len(ws) == 4 and all(str(__import__("ipaddress").ip_interface(w["address"]).network) == w["subnet"] for w in ws)


def test_port_gate_passes_when_every_planned_port_is_up_with_its_address():
    ws = _bl_wires()
    st, br = _port_docs(ws)
    assert R.port_problems(ws, st, br, _vrf_doc(ws)) == []


@pytest.mark.parametrize("breakit", ["down", "missing", "wrong_ip", "no_ip", "proto_down", "shape"])
def test_port_gate_fails_on_one_bad_port(breakit):
    ws = _bl_wires()
    st, br = _port_docs(ws)
    i = ws[2]["iface"]
    if breakit == "down":
        st["interfaceStatuses"][i]["linkStatus"] = "notconnect"
    elif breakit == "missing":
        del st["interfaceStatuses"][i]
        del br["interfaces"][i]
    elif breakit == "wrong_ip":
        br["interfaces"][i]["interfaceAddress"]["ipAddr"]["address"] = "192.0.2.1"
    elif breakit == "no_ip":
        br["interfaces"][i]["interfaceAddress"] = {"ipAddr": {"address": "0.0.0.0", "maskLen": 0}}
    elif breakit == "proto_down":
        br["interfaces"][i]["lineProtocolStatus"] = "down"
    else:
        br = {"something": {}}
    p = R.port_problems(ws, st, br, _vrf_doc(ws))
    assert p and (breakit == "shape" or all(i in x for x in p)), p


def test_port_wait_polls_until_up_and_reports_on_timeout():
    ws = _bl_wires()
    st, br = _port_docs(ws)
    down = copy.deepcopy(st)
    down["interfaceStatuses"][ws[0]["iface"]]["linkStatus"] = "notconnect"
    seq = {"show interfaces status": [down, st], "show ip interface brief": [br], "show vrf": [_vrf_doc(ws)]}

    class T:
        def eos_json(self, node, cmd):
            q = seq[cmd]
            return q.pop(0) if len(q) > 1 else q[0]
    sleep, clock = _clock()
    r = R.wait_ports(T(), "n", ws, LAB, sleep, clock)
    assert r["ok"] and r["problems"] == [] and r["tries"] == 2
    seq["show interfaces status"] = [down]
    sleep, clock = _clock()
    r = R.wait_ports(T(), "n", ws, LAB, sleep, clock)
    assert not r["ok"] and ws[0]["iface"] in r["problems"][0] and r["seconds"] >= LAB["settle_timeout_s"]


def test_record_device_verdict_needs_the_port_gate():
    v = {"ok": True, "needed": []}
    assert R.device_ok({"errors": {}, "bgp": {"ready": True}, "ports": {"ok": True}}, v)
    assert not R.device_ok({"errors": {}, "bgp": {"ready": True}, "ports": {"ok": False}}, v)


# ---------------- BGP summary timing out right after boot is 'not ready yet'; no planned port = no gate
def test_wait_bgp_retries_docker_timeouts_then_answers():
    sleep, clock = _clock()
    cli = R.DockerCli("c", 30, _FakeDocker({}, [(124, "", "timeout"), (124, "", "timeout"), (0, '{"vrfs": {}}', "")]))
    r = R.wait_bgp(cli, "n", LAB, sleep, clock)
    assert r["ready"] and r["timeouts"] == 2 and r["inactive_replies"] == 0


def test_wait_bgp_keeps_timing_out_is_not_ready_not_a_crash():
    sleep, clock = _clock()
    cli = R.DockerCli("c", 30, _FakeDocker({}, [(1, "", "% BGP inactive"), (124, "", "timeout")]))
    r = R.wait_bgp(cli, "n", LAB, sleep, clock)
    assert r["ready"] is False and r["timeouts"] >= 1 and r["inactive_replies"] == 1 and r["seconds"] >= LAB["bgp_ready_timeout_s"]
    assert "timeout" in r["last_error"]
    assert not R.device_ok({"errors": {}, "bgp": r, "ports": {"ok": True}}, {"ok": True, "needed": []})


def test_port_gate_with_no_planned_port_passes_without_running_a_command():
    class Boom:
        def eos_json(self, node, cmd):
            raise R.CliError(f"rc 1: > {cmd} | json")
    sleep, clock = _clock()
    r = R.wait_ports(Boom(), "n", [], LAB, sleep, clock)
    assert r == {"ok": True, "problems": [], "tries": 0, "seconds": 0.0, "note": "no planned port"}
    assert R.wires((CFG / "DC1-BORDER-DMZ1.cfg").read_text(), LAB) == []


# ---------------- cEOS 4.36.2F accepts no `vrf` keyword on `show ip interface brief`; the plain command
# lists every VRF's interfaces; VRF membership comes from `show vrf`
def _vrf_doc(ws, extra=None):
    d = {"vrfs": {"default": {"interfaces": []}, "MGMT": {"interfaces": ["Management1"]}}}
    for w in ws:
        if w["vrf"] != "default":
            d["vrfs"].setdefault(w["vrf"], {"interfaces": []})["interfaces"].append(w["iface"])
    return d


class _BriefFake:
    """Rejects any `vrf` keyword on interface brief, like cEOS 4.36.2F."""

    def __init__(self, st, br, vr):
        self.st, self.br, self.vr, self.asked = st, br, vr, []

    def eos_json(self, node, cmd):
        self.asked.append(cmd)
        if cmd.startswith("show ip interface brief") and " vrf" in cmd:
            raise R.CliError("rc 1: % Invalid input at line 1")
        return {"show interfaces status": self.st, "show ip interface brief": self.br, "show vrf": self.vr}[cmd]


def _two_vrf_wires():
    ws = copy.deepcopy(_bl_wires())
    ws[0]["vrf"] = ws[1]["vrf"] = "default"
    return ws


def test_port_gate_one_brief_and_show_vrf_membership():
    ws = _two_vrf_wires()
    st, br = _port_docs(ws)
    t = _BriefFake(st, br, _vrf_doc(ws))
    sleep, clock = _clock()
    r = R.wait_ports(t, "n", ws, LAB, sleep, clock)
    assert r["ok"] and r["tries"] == 1, r
    assert sorted(t.asked) == ["show interfaces status", "show ip interface brief", "show vrf"]


@pytest.mark.parametrize("breakit", ["in_other_vrf", "default_port_in_vrf", "vrf_missing", "shape"])
def test_port_gate_vrf_membership_problems(breakit):
    ws = _two_vrf_wires()
    st, br = _port_docs(ws)
    vr = _vrf_doc(ws)
    t_if, d_if = ws[2]["iface"], ws[0]["iface"]
    if breakit == "in_other_vrf":
        vr["vrfs"]["TRANSIT"]["interfaces"].remove(t_if)
        vr["vrfs"]["MGMT"]["interfaces"].append(t_if)
    elif breakit == "default_port_in_vrf":
        vr["vrfs"]["TRANSIT"]["interfaces"].append(d_if)
    elif breakit == "vrf_missing":
        del vr["vrfs"]["TRANSIT"]
    else:
        vr = {"vrfs": {"TRANSIT": {"interfaces": "Et33/1"}}}
    p = R.port_problems(ws, st, br, vr)
    assert p, breakit
    if breakit in ("in_other_vrf", "default_port_in_vrf"):
        assert all((t_if if breakit == "in_other_vrf" else d_if) in x for x in p), p


def test_port_gate_vrf_member_names_may_be_short():
    ws = _two_vrf_wires()
    st, br = _port_docs(ws)
    vr = _vrf_doc(ws)
    vr["vrfs"]["TRANSIT"]["interfaces"] = [i.replace("Ethernet", "Et") for i in vr["vrfs"]["TRANSIT"]["interfaces"]]
    assert R.port_problems(ws, st, br, vr) == []


def test_show_vrf_entry_without_interfaces_key_is_empty_not_unreadable():
    ws = _two_vrf_wires()
    st, br = _port_docs(ws)
    vr = _vrf_doc(ws)
    vr["vrfs"]["CITRIX"] = {"vrfState": "up"}                                             # unplanned VRF, no members
    assert R.port_problems(ws, st, br, vr) == []
    vr["vrfs"]["TRANSIT"] = {"vrfState": "up"}                                            # planned VRF without its ports
    assert R.port_problems(ws, st, br, vr)


# ---------------- an SVI is up only with a live member port in its VLAN. The single-box recorder wires
# routed ports only, and the SL SVI VLANs ride LACP port-channels (no partner on one box): their connected routes are lab-only.


def wired(dev):
    return {w["iface"] for w in R.wires((CFG / f"{dev}.cfg").read_text(), LAB)}


def test_sl_svi_vlans_have_no_standalone_member_port():
    rows = [c for c in mine("DC1-BORDER-SL1") if c["type"] == "vrf-route"]
    assert len(rows) == 5 and all(isinstance(c["vlan"], int) for c in rows)
    assert all(c["vlan_ports"] == [] for c in rows)                                      # members are Port-Channel/LACP only
    assert not any(on_single_box(c) for c in rows)
    assert all(on_single_box(c) for c in mine("DC1-BORDER-EDGE1") if c["type"] == "if-route")
    assert {w["iface"] for w in R.wires((CFG / "DC1-BORDER-EDGE1.cfg").read_text(), LAB)} == wired("DC1-BORDER-EDGE1")


def test_svi_with_a_wired_access_port_is_single_box():
    text = (CFG / "DC1-BORDER-SL1.cfg").read_text()
    c0 = next(c for c in mine("DC1-BORDER-SL1") if c["type"] == "vrf-route")
    text = text.replace("interface Ethernet20/1\n   shutdown\n",
                        f"interface Ethernet20/1\n   no shutdown\n   switchport access vlan {c0['vlan']}\n", 1)
    assert f"switchport access vlan {c0['vlan']}" in text
    f = build_intent({"DC1-BORDER-SL1": text})
    c = next(x for x in expected_checks(f) if x["id"] == c0["id"])
    assert c["vlan_ports"] == ["Ethernet20/1"]
    # the recorder wires routed ports only, so a switchport is never live on one box: the SVI route stays lab-only, and
    # in lab its access port is the member port that must have a lab link (border_checks.peer_present)
    assert "Ethernet20/1" not in {w["iface"] for w in R.wires(text, LAB)}
    assert not on_single_box(c) and "vrf-route" in LAB_ONLY_TYPES
    trunk = text.replace(f"switchport access vlan {c0['vlan']}", f"switchport mode trunk\n   switchport trunk allowed vlan 1-{c0['vlan']}")
    c = next(x for x in expected_checks(build_intent({"DC1-BORDER-SL1": trunk})) if x["id"] == c0["id"])
    assert c["vlan_ports"] == ["Ethernet20/1"]


def test_recorder_verdict_uses_the_per_check_split():
    v = R.verdict(INTENT, "DC1-BORDER-SL1", REAL / "DC1-BORDER-SL1")
    assert v["ok"], v["bad"][:3]
    assert v["single_box_total"] == 1 and v["single_box_pass"] == 1                      # Vxlan1 only
