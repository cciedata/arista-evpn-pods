"""Fixes of border post-check and ISP limit check bugs found on the live 72-node lab. Runs under pytest or plain python3."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lab.checks import eos_checks as E  # noqa: E402
from lab.fullab import border_checks as B  # noqa: E402
from lab.fullab import isp_edge as I  # noqa: E402

FX = ROOT / "tests/fixtures/checks/live436"


def test_bfd_underlay_nested_436_shape():
    """cEOS 4.36.2F: ipv6Neighbors.<LL>.peers.<iface>.types.normal.peerStats (live). Up and down both seen."""
    p = E.bfd_peers(json.loads((FX / "bfd_bl1.json").read_text()))
    assert p["ifaces"].get("Ethernet29/1") == "up"
    assert p["ifaces"].get("Ethernet25/1") == "down"          # a down session is still a FAIL
    assert p["ips"].get("10.64.62.3") == "up"


def test_esi_without_attached_device_is_absent():
    c = {"type": "esi", "node": "SL1", "members": ["10.0.0.2"], "intf": "Port-Channel1", "member_ports": ["Ethernet1/1"]}
    ok, why = B.peer_present(c, {}, set(), {}, frozenset({("SL1", "Ethernet25/1")}))
    assert not ok and "Port-Channel1" in why
    ok, _ = B.peer_present(c, {}, set(), {}, frozenset({("SL1", "Ethernet1/1")}))
    assert ok


def test_device_without_lab_intent_is_record_not_fail():
    plan = {"border": ["DMZ1", "BL1"], "absent": [], "checks": [], "no_lab_intent": ["DMZ1"]}
    rows = B.rows(plan, [])
    dmz = [r for r in rows if "DMZ1" in r[0]]
    bl = [r for r in rows if "BL1" in r[0]]
    assert dmz and dmz[0][1] == "RECORD" and dmz[0][0].startswith("BORDER DMZ1")   # a record row, never a PASS (review FIX, border_checks.py)
    assert bl and bl[0][1] == "FAIL"                          # a device that should have checks still FAILs


def test_isp_clear_runs_as_text():
    calls = []

    class T:
        def run(self, node, cmds, fmt="json"):
            calls.append((cmds, fmt))
            return [{}]

    class F1:
        def set_extras(self, x):
            pass

    pe = {"restore_lines": ["router bgp 1"], "tested": [{"isp_ip": "10.0.0.1"}], "v4_peers": []}
    with pytest.MonkeyPatch.context() as mp:      # undone on exit: I.IL is lab.checks.isp_limits, tested on its own
        mp.setattr(I.IL, "wait_bgp_ready", lambda c, peers, L: {"summary": {}, "established_s": 0})
        r = I.restore(I.OneNode(T(), "E"), pe, F1(), [], {"clear_cmd": "clear ip bgp {ip}"})
    assert not r["errors"]
    assert (["clear ip bgp 10.0.0.1"], "text") in calls


def test_frr_isp_sends_default_and_pool_only():
    s = [{"isp_asn": "601", "af": "v4", "isp_ip": "10.0.0.0", "edge_ip": "10.0.0.1", "edge_asn": "7"}]
    c = I.frr_conf("ISP2", s, 1, "198.19.0.0/16")
    assert "neighbor 10.0.0.1 route-map ISP-OUT out" in c
    assert "permit 0.0.0.0/0" in c and "permit 198.19.0.0/16 le 32" in c
    assert c.count("set as-path prepend 601\n") == 2


def test_vtep_l3_reads_type5_nexthops_per_rt():
    """Live DC1-BORDER-BL1 type-5 table (trimmed): RT 50022 next hops = 16 pod VTEPs + SL1/SL2 + DCI1/DCI2;
    BL2 (10.64.63.10) has no tenant SVI there and is absent. The same check fails on `show vxlan vtep` (empty there)."""
    import gzip
    doc = json.load(gzip.open(FX / "evpn_t5_bl1.json.gz", "rt"))
    nh = E.t5_nexthops(doc)
    assert len(nh["50022:50022"]) == 20 and "10.64.63.10" not in nh["50022:50022"]
    c = {"id": "BL1:vtep-l3:CITRIX", "node": "BL1", "type": "vtep-l3", "desc": "d", "vrf": "CITRIX", "rt": "50022:50022",
         "vteps": sorted(nh["50022:50022"])}
    assert E.judge(c, {"evpn_t5": doc})["result"] == "PASS"
    c2 = dict(c, vteps=c["vteps"] + ["10.64.63.10"])
    r = E.judge(c2, {"evpn_t5": doc})
    assert r["result"] == "FAIL" and "10.64.63.10" in r["seen"]


def test_vtep_l3_expects_only_originating_vteps():
    """A device with the VRF's L3VNI but no connected subnet in it (the BLs' tenant VRFs) is not expected."""
    from lab.checks.intent import build_intent, expected_checks
    vx = "interface Vxlan1\n   vxlan source-interface Loopback1\n   vxlan vrf PROD vni 50001\n!\n"
    lo = "interface Loopback1\n   ip address {}/32\n!\n"
    rb = ("router bgp {}\n   neighbor 10.9.9.9 remote-as 9\n   address-family evpn\n      neighbor 10.9.9.9 activate\n"
          "   vrf PROD\n      route-target import evpn 50001:50001\n!\n")   # one EVPN domain via a shared peer
    svi = "interface Vlan10\n   vrf PROD\n   ip address virtual 10.1.0.1/24\n!\n"
    cfg = {"A": "hostname A\n" + lo.format("10.0.0.1") + vx + rb.format(1),
           "B": "hostname B\n" + lo.format("10.0.0.2") + vx + svi + rb.format(2),
           "C": "hostname C\n" + lo.format("10.0.0.3") + vx + rb.format(3)}
    ch = [c for c in expected_checks(build_intent(cfg)) if c["type"] == "vtep-l3" and c["node"] == "A"]
    assert len(ch) == 1 and ch[0]["vteps"] == ["10.0.0.2"] and ch[0]["rt"] == "50001:50001"


def test_isp_setup_configures_frr_before_border_checks(tmp_path=None):
    import tempfile
    out = Path(tmp_path or tempfile.mkdtemp())
    plan = {"container_prefix": "clab-fullab-", "ceos": [], "targets": {},
            "isp": {"ISP1": {"sessions": [{"af": "v4", "isp_iface": "eth1", "isp_ip": "10.0.0.0", "plen": 31}],
                             "conf": "router bgp 1\n"}}}
    (out / "isp_plan.json").write_text(json.dumps(plan))
    seen = []

    class D:
        def __init__(self, *a):
            pass

        def sh(self, node, cmd, check=True):
            seen.append((node, cmd))
            return "ok"

    with pytest.MonkeyPatch.context() as mp:      # undone on exit: I.F is lab.fullab.failure_domain, tested on its own
        mp.setattr(I.F, "Docker", D)
        mp.setattr(I.F, "lab_flags", lambda dk, plan, lab: {})
        assert I.setup(out, {"isp": {"frr_conf": "/tmp/x.conf"}}) == 0
    assert any(n == "ISP1" and "vtysh -f /tmp/x.conf" in c for n, c in seen)
    assert json.loads((out / "isp_setup.json").read_text()).get("frr")


def test_isp_warning_read_from_bgp_agent_log():
    """ISP limit test: show logging on DC1-BORDER-EDGE2 had no warning (rsyslog crash-loop under the host AppArmor
    profile); the Bgp agent log has it (seen live). The check reads the agent log and says why in the row detail."""
    text = (FX / "bgp_agent_log_edge2.txt").read_text()
    calls = []

    class D:
        def sh(self, node, cmd, timeout=120, check=True):
            calls.append((node, cmd))
            return text

    L = B.F.load_lab(B.LAB)["isp"]
    lines = I.agent_log(D(), "DC1-BORDER-EDGE2", L)
    assert calls and "/var/log/agents/Bgp-" in calls[0][1] and "show logging" not in calls[0][1]
    hits = I.IL.warning_lines(lines, "10.64.60.20", L["warning_log_regex"])
    assert hits and "IF_MAXROUTESEARLYWARNING" in hits[0]
    assert "show logging not used" in I.LOG_SOURCE_NOTE and "AppArmor" in I.LOG_SOURCE_NOTE


if __name__ == "__main__":
    bad = 0
    for n, f in sorted(globals().items()):
        if n.startswith("test_"):
            try:
                f()
                print("PASS", n)
            except Exception as e:  # noqa: BLE001
                bad += 1
                print("FAIL", n, type(e).__name__, str(e)[:120])
    sys.exit(1 if bad else 0)
