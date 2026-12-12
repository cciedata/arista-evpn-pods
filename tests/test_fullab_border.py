"""Offline tests of the lab border tests: border post-checks and ISP limits on the edge.

Inputs: the rendered configs in tests/expected-configs (Infrahub intent) and tests/fixtures/fullab/border_topology.json (lab
topology input shape: the DC1 border devices, the DC1 superspines, DC2-BORDER-DCI1 as the remote EVPN domain, two FRR
ISP nodes on DC1-BORDER-EDGE1; links from the rendered interface descriptions). EOS replies: the hand-made 'everything
up' documents of tests/fixtures/checks/<device>/ (README there) and the ISP-limit phase fixtures of
tests/fixtures/isp_limits/ with the lab FRR addresses mapped onto the rendered ISP addresses. Every assertion passes on
the fixture and fails on its own negative.
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from lab.checks.eos_checks import CMDS  # noqa: E402
from lab.checks.intent import LAB_ONLY_TYPES, parse_config  # noqa: E402
from lab.eos_transport import CommandError  # noqa: E402
from lab.fullab import border_checks as B  # noqa: E402
from lab.fullab import failure_domain as F  # noqa: E402
from lab.fullab import isp_edge as E  # noqa: E402

LAB = F.load_lab(B.LAB)
TOPO = json.loads((ROOT / "tests/fixtures/fullab/border_topology.json").read_text())
CFG = F.load_configs(ROOT / "tests/expected-configs")
READ = ["DC1-BORDER-BL1", "DC1-BORDER-DCI1", "DC1-BORDER-EDGE1", "DC1-BORDER-SL1"]   # devices with reply fixtures
CHK = ROOT / "tests/fixtures/checks"
ISPFX = ROOT / "tests/fixtures/isp_limits"
EDGE = "DC1-BORDER-EDGE1"
BY_CMD = {v: k for k, v in CMDS.items()}


def topo_without(*names):
    t = copy.deepcopy(TOPO)
    t["nodes"] = [n for n in t["nodes"] if n["name"] not in names]
    t["links"] = [ln for ln in t["links"] if ln["a"]["node"] not in names and ln["b"]["node"] not in names]
    return t


@pytest.fixture(scope="module")
def bplan():
    return B.build_plan(CFG, TOPO, LAB, READ)


class Replies:
    """eos_json from the hand-made 'everything up' documents; `edit(node, key, fn)` changes one reply."""

    def __init__(self):
        self.edits, self.calls = {}, 0

    def eos_json(self, node, cmd):
        self.calls += 1
        key = BY_CMD[cmd]
        doc = json.loads((CHK / node / f"{key}.json").read_text())
        fn = self.edits.get((node, key))
        return fn(doc) if fn else doc


def ids(plan):
    return {c["id"] for c in plan["checks"]}


# ---------------------------------------------------------------- border checks: plan

def test_plan_reads_the_border_devices_with_lab_only_checks(bplan):
    assert bplan["border"] == READ
    assert {c["type"] for c in bplan["checks"]} <= LAB_ONLY_TYPES
    assert {c["node"] for c in bplan["checks"]} == set(READ)
    assert bplan["targets"][EDGE] == next(n["mgmt_ipv4"] for n in TOPO["nodes"] if n["name"] == EDGE)


def test_only_filter_refuses_a_non_border_device():
    with pytest.raises(ValueError, match="not border devices"):
        B.build_plan(CFG, TOPO, LAB, ["DC1-SS1A"])


def test_peer_absent_from_the_lab_is_listed_not_run(bplan):
    # DC1-BORDER-BL2 is not a lab node: EDGE1's sessions to it are absent, with the reason
    absent = {a["id"]: a["why"] for a in bplan["absent"]}
    assert absent[f"{EDGE}:bgp-peer:10.64.60.9"] == "peer 10.64.60.9 is on no lab node"
    assert f"{EDGE}:bgp-peer:10.64.60.1" in ids(bplan)            # BL1 is a lab node
    neg = B.build_plan(CFG, topo_without("DC1-BORDER-BL1"), LAB, [x for x in READ if x != "DC1-BORDER-BL1"])
    assert f"{EDGE}:bgp-peer:10.64.60.1" not in ids(neg)


def test_isp_peers_present_only_with_an_frr_node_on_the_link(bplan):
    assert {f"{EDGE}:bgp-peer:{ip}" for ip in ("10.64.60.16", "10.64.60.24", "2001:db8:1:1::")} <= ids(bplan)
    neg = B.build_plan(CFG, topo_without("DC1-BORDER-ISP1"), LAB, READ)
    assert f"{EDGE}:bgp-peer:10.64.60.16" not in ids(neg) and f"{EDGE}:bgp-peer:10.64.60.24" in ids(neg)


def test_underlay_present_only_when_its_interface_links_to_a_lab_ceos(bplan):
    assert any(c["type"] == "bgp-underlay" and c["node"] == "DC1-BORDER-BL1" for c in bplan["checks"])
    neg = B.build_plan(CFG, topo_without("DC1-SS1A"), LAB, READ)
    lost = {c for c in ids(bplan) - ids(neg) if ":bgp-underlay:" in c}
    assert lost and all(c.split(":")[0] in READ for c in lost)


def test_evpn_learned_checks_need_an_overlay_session_in_the_lab(bplan):
    assert any(c["type"] == "vtep-l3" and c["node"] == "DC1-BORDER-BL1" for c in bplan["checks"])
    ss = [n["name"] for n in TOPO["nodes"] if n["name"].startswith("DC1-SS")]
    neg = B.build_plan(CFG, topo_without(*ss), LAB, READ)
    assert not any(c["type"] in B.EVPN_LEARNED and c["node"] == "DC1-BORDER-BL1" for c in neg["checks"])
    assert any(a["why"].startswith("no EVPN overlay session") for a in neg["absent"])


def test_domain_remote_vtep_learned_from_the_dci_peer(bplan):
    dc2 = parse_config(CFG["DC2-BORDER-DCI1"])
    vtep = dc2["loopbacks"][dc2["vxlan_source"]]
    dci = [c for c in bplan["checks"] if c["node"] == "DC1-BORDER-DCI1" and c["type"] == "vtep-l3"]
    bl = [c for c in bplan["checks"] if c["node"] == "DC1-BORDER-BL1" and c["type"] == "vtep-l3"]
    assert dci and all(vtep in c["vteps"] for c in dci)
    assert bl and not any(vtep in c["vteps"] for c in bl)        # other domain, no direct remote peer
    assert "DC1-BORDER-DCI1:bgp-overlay:10.96.62.13" in ids(bplan)
    neg = B.build_plan(CFG, topo_without("DC2-BORDER-DCI1"), LAB, [x for x in READ])
    assert not any(vtep in c["vteps"] for c in neg["checks"] if c["type"] == "vtep-l3")


def test_plan_refuses_a_lab_ceos_without_config():
    t = copy.deepcopy(TOPO)
    t["nodes"].append({"name": "DC1-BORDER-XX9", "kind": "arista_ceos", "mgmt_ipv4": "10.200.0.99"})
    with pytest.raises(ValueError, match="without a rendered config"):
        B.build_plan(CFG, t, LAB)


def test_plan_refuses_a_lab_with_no_border_device():
    with pytest.raises(ValueError, match="no lab cEOS in a pod"):
        B.build_plan(CFG, TOPO, {**LAB, "border_pod_regex": "^NOPE$"})


# ---------------------------------------------------------------- border checks: verdict

def verdict_of(plan, results):
    return F.verdict({"BORDER": B.rows(plan, results)})


def test_all_up_replies_pass(bplan):
    lines, ok = verdict_of(bplan, B.read_all(Replies(), bplan, 4))
    assert ok and lines[-1] == "RESULT: PASS"


def _idle(ip):
    def fn(doc):
        doc = copy.deepcopy(doc)
        for v in doc["vrfs"].values():
            if ip in v.get("peers", {}):
                v["peers"][ip]["peerState"] = "Idle"
        return doc
    return fn


def test_one_isp_session_down_fails_the_edge_row(bplan):
    r = Replies()
    r.edits[(EDGE, "bgp_ipv4")] = _idle("10.64.60.16")
    rows = B.rows(bplan, B.read_all(r, bplan, 4))
    bad = [x for x in rows if x[1] == "FAIL"]
    assert [x[0] for x in bad] == [f"BORDER {EDGE} bgp-peer"] and "Idle" in bad[0][2]
    assert not verdict_of(bplan, B.read_all(r, bplan, 4))[1]


def test_overlay_session_down_fails(bplan):
    r = Replies()
    r.edits[("DC1-BORDER-DCI1", "bgp_evpn")] = _idle("10.96.62.13")
    rows = B.rows(bplan, B.read_all(r, bplan, 4))
    assert [x[0] for x in rows if x[1] == "FAIL"] == ["BORDER DC1-BORDER-DCI1 bgp-overlay"]


def test_missing_remote_domain_vtep_fails(bplan):
    dc2 = parse_config(CFG["DC2-BORDER-DCI1"])
    vtep = dc2["loopbacks"][dc2["vxlan_source"]]

    def drop(doc):
        s = json.dumps(doc)
        assert vtep in s
        return json.loads(s.replace(f'"{vtep}"', '"192.0.2.254"'))
    r = Replies()
    r.edits[("DC1-BORDER-DCI1", "evpn_t5")] = drop      # vtep-l3 reads the type-5 table (4.36.2F), not show vxlan vtep
    rows = B.rows(bplan, B.read_all(r, bplan, 4))
    assert [x[0] for x in rows if x[1] == "FAIL"] == ["BORDER DC1-BORDER-DCI1 vtep-l3"]


def test_command_error_is_a_fail(bplan):
    class Err(Replies):
        def eos_json(self, node, cmd):
            if node == "DC1-BORDER-SL1" and cmd == CMDS["bfd"]:
                raise CommandError(1002, "invalid command")
            return super().eos_json(node, cmd)
    rows = B.rows(bplan, B.read_all(Err(), bplan, 4))
    assert [x[0] for x in rows if x[1] == "FAIL"] == ["BORDER DC1-BORDER-SL1 bfd"]


def test_missing_result_and_device_without_checks_fail(bplan):
    res = B.read_all(Replies(), bplan, 4)
    rows = B.rows(bplan, [r for r in res if r["id"] != res[0]["id"]])
    assert any(x[0] == "BORDER every planned check has a result" and x[1] == "FAIL" for x in rows)
    p = copy.deepcopy(bplan)
    p["checks"] = [c for c in p["checks"] if c["node"] != EDGE]
    rows = B.rows(p, [r for r in res if r["node"] != EDGE])
    assert any(x[1] == "FAIL" and x[0].startswith(f"BORDER {EDGE}: at least one") for x in rows)


def test_poll_rereads_until_up_and_stops_at_settle(bplan):
    class Late(Replies):
        def __init__(self, bad_reads):
            super().__init__()
            self.left = bad_reads

        def eos_json(self, node, cmd):
            doc = super().eos_json(node, cmd)
            if node == EDGE and cmd == CMDS["bgp_ipv4"] and self.left:
                self.left -= 1
                return _idle("10.64.60.16")(doc)
            return doc
    clock = {"t": 0.0}
    C = {**LAB["checks"], "settle_s": 30, "poll_s": 10, "max_workers": 1}

    def now():
        return clock["t"]

    def sleep(s):
        clock["t"] += s
    rec = B.poll(Late(2), bplan, C, now, sleep)
    assert len(rec["attempts"]) == 3 and verdict_of(bplan, rec["results"])[1]
    clock["t"] = 0.0
    rec = B.poll(Late(99), bplan, C, now, sleep)
    assert len(rec["attempts"]) == 5 and not verdict_of(bplan, rec["results"])[1]


def test_no_lab_intent_device_is_a_record_and_zero_checks_never_pass():
    """A device with no lab-only check in its intent is a RECORD row, not a PASS; a border set where every device is
    such a device runs zero checks and must not give RESULT BORDER PASS."""
    plan = {"border": ["DC1-BORDER-DMZ1", "DC1-BORDER-DMZ2"], "checks": [], "absent": [],
            "no_lab_intent": ["DC1-BORDER-DMZ1", "DC1-BORDER-DMZ2"]}
    rs = B.rows(plan, [])
    assert [r[1] for r in rs] == ["RECORD", "RECORD"], rs
    lines, ok = F.verdict({"BORDER": rs})
    assert not ok and "RESULT BORDER: PASS" not in lines


def test_border_judge_from_files(tmp_path, bplan):
    (tmp_path / "border_plan.json").write_text(json.dumps(bplan))
    (tmp_path / "border_checks.json").write_text(json.dumps({"results": B.read_all(Replies(), bplan, 4)}))
    lines, ok = B.judge(tmp_path)
    assert ok and lines[0].startswith("SUMMARY: RECORD BORDER absent peers")
    (tmp_path / "border_checks.json").write_text(json.dumps({"error": "RuntimeError: docker exec failed"}))
    lines, ok = B.judge(tmp_path)
    assert not ok and "docker exec failed" in "\n".join(lines)


# ---------------------------------------------------------------- ISP limits: plan

@pytest.fixture(scope="module")
def iplan():
    return E.build_plan(CFG, TOPO, LAB)


def test_isp_sessions_come_from_the_render_and_the_links():
    s = E.isp_sessions(CFG, TOPO, LAB)
    got = {(x["isp"], x["isp_iface"], x["af"]): (x["isp_ip"], x["edge_ip"], x["isp_asn"]) for x in s}
    assert got[("DC1-BORDER-ISP1", "eth1", "v4")] == ("10.64.60.16", "10.64.60.17", "4201000600")
    assert got[("DC1-BORDER-ISP2", "eth2", "v6")] == ("2001:db8:1:1::a", "2001:db8:1:1::b", "4201000601")
    assert len(s) == 8 and {x["edge_asn"] for x in s} == {parse_config(CFG[EDGE])["asn"].__str__()}


def test_isp_link_on_the_wrong_frr_interface_is_refused():
    t = copy.deepcopy(TOPO)
    for ln in t["links"]:
        for end in (ln["a"], ln["b"]):
            if end["node"] == "DC1-BORDER-ISP1":
                end["interface"] = {"eth1": "eth2", "eth2": "eth1"}[end["interface"]]
    with pytest.raises(ValueError, match="does not name the linked"):
        E.isp_sessions(CFG, t, LAB)


def test_plan_tests_the_first_v4_session_per_isp_and_isolates_the_rest(iplan):
    pe = iplan["edges"][EDGE]
    assert [(x["router"], x["isp_ip"]) for x in pe["tested"]] == [("DC1-BORDER-ISP1", "10.64.60.16"),
                                                                   ("DC1-BORDER-ISP2", "10.64.60.24")]
    assert sorted(x["isp_ip"] for x in pe["isolate"]) == ["10.64.60.18", "10.64.60.26"]
    assert pe["v4_peers"] == ["10.64.60.16", "10.64.60.18", "10.64.60.24", "10.64.60.26"]
    assert iplan["isp"]["DC1-BORDER-ISP1"]["container"] == "clab-fullab-DC1-BORDER-ISP1"


def test_lab_limits_replace_only_the_numbers_and_restore_is_the_render(iplan):
    pe, lim = iplan["edges"][EDGE], LAB["isp"]["limits"]
    rendered = pe["tested"][0]["rendered_limits"]
    assert rendered != {k: lim[k] for k in rendered}                       # the production values are not lab values
    assert pe["lab_lines"][1:3] == [
        f"   neighbor 10.64.60.16 maximum-routes {lim['max_routes']} warning-limit {lim['warning_percent']} percent",
        f"   neighbor 10.64.60.16 maximum-accepted-routes {lim['max_accepted']}"]
    assert all(str(rendered["max_routes"]) not in ln for ln in pe["lab_lines"])
    text = CFG[EDGE].splitlines()
    assert all(ln in text for ln in pe["restore_lines"])                  # restore = the rendered lines verbatim
    assert pe["limits"]["max_routes"] == lim["max_routes"] and pe["limits"]["extra_c"] > lim["max_routes"]


def test_unexpected_limit_line_form_is_refused():
    with pytest.raises(ValueError, match="unexpected rendered limit line form"):
        E.limit_attr("maximum-routes 100 warning-only", LAB["isp"]["limits"])


def test_frr_conf_backup_prepends_and_peers_the_edge(iplan):
    c1, c2 = iplan["isp"]["DC1-BORDER-ISP1"]["conf"], iplan["isp"]["DC1-BORDER-ISP2"]["conf"]
    assert "router bgp 4201000600" in c1 and "as-path prepend" not in c1
    assert f"set as-path prepend {' '.join(['4201000601'] * LAB['isp']['backup_prepend'])}" in c2
    edge_asn = iplan["edges"][EDGE]["asn"]
    for ip in ("10.64.60.17", "10.64.60.19", "2001:db8:1:1::1", "2001:db8:1:1::3"):
        assert f"neighbor {ip} remote-as {edge_asn}" in c1
    assert "network 0.0.0.0/0" in c1 and "network ::/0" in c1


# ---------------------------------------------------------------- ISP limits: verdict

def ifx(phase):
    """isp_limits phase fixture with the lab FRR addresses mapped onto the rendered ISP addresses of EDGE1."""
    s = (ISPFX / f"phase_{phase}.json").read_text()
    return json.loads(s.replace("172.29.251.21", "10.64.60.16").replace("172.29.251.22", "10.64.60.24"))


def established(plan_e):
    return {"vrfs": {"default": {"peers": {ip: {"peerState": "Established"} for ip in plan_e["v4_peers"]}}}}


def phases(a=None, b=None, c=None, d=None, plan_e=None):
    a, b, c, d = a or ifx("a")["pass"], b or ifx("b")["pass"], c or ifx("c")["pass"], d or ifx("d")["pass"]
    return {"pre_rows": [["pre BGP running and every IPv4 ISP peer Established", True, "ok"]],
            "a": {"summary": a["summary"], "route": a["route"], "new_log": b["base_hits"]},
            "d": {"route_isp1_down": d["route_down"], "route_isp1_back": d["route_back"]},
            "b": {"summary": b["summary"], "new_log": b["new_log"]},
            "c": {"summary_after_breach": c["first"], "summary_after_hold": c["held"]},
            "restore": {"errors": {}, "summary": established(plan_e)}}


REGEX = LAB["isp"]["warning_log_regex"]


def test_edge_phases_pass(iplan):
    pe = iplan["edges"][EDGE]
    rows = E.edge_rows(pe, phases(plan_e=pe), REGEX)
    assert rows and all(r[1] == "PASS" for r in rows), [r for r in rows if r[1] != "PASS"]
    assert F.verdict({"ISP": rows})[1]


@pytest.mark.parametrize("phase", ["a", "b", "c", "d"])
def test_each_phase_negative_fails_its_row(iplan, phase):
    pe = iplan["edges"][EDGE]
    fx = ifx(phase)
    for name, case in list(fx["negatives"].items()) + list(fx.get("negatives_extra", {}).items()):
        kw = {phase: case}
        if phase == "b":
            kw["b"] = {**ifx("b")["pass"], **case}
        rows = E.edge_rows(pe, phases(plan_e=pe, **kw), REGEX)
        target = "c above maximum-routes: session torn down and held down" if phase == "c" else name
        assert [r[1] for r in rows if r[0] == f"ISP {target}"] == ["FAIL"], (name, rows)


def test_restore_not_established_or_errors_fail(iplan):
    pe = iplan["edges"][EDGE]
    ph = phases(plan_e=pe)
    ph["restore"]["summary"]["vrfs"]["default"]["peers"]["10.64.60.16"]["peerState"] = "Idle"
    rows = E.edge_rows(pe, ph, REGEX)
    assert [r[0] for r in rows if r[1] == "FAIL"] == ["ISP restore: rendered limits back, every IPv4 ISP peer Established"]
    ph = phases(plan_e=pe)
    ph["restore"]["errors"] = {"clear": "CommandError: invalid"}
    assert [r[1] for r in E.edge_rows(pe, ph, REGEX) if r[0].startswith("ISP restore")] == ["FAIL"]


def test_failed_precondition_stops_the_verdict(iplan):
    pe = iplan["edges"][EDGE]
    ph = phases(plan_e=pe)
    ph["pre_rows"] = [["pre ISP 10.64.60.16 answers ping from the edge", False, "0/2 replies"]]
    rows = E.edge_rows(pe, ph, REGEX)
    assert [r[1] for r in rows] == ["FAIL"]
    ph = phases(plan_e=pe)
    ph["error"] = "TransportTimeout: x"
    for k in ("a", "b", "c", "d"):
        ph.pop(k)
    rows = E.edge_rows(pe, ph, REGEX)
    assert ("ISP run completed", "FAIL", "TransportTimeout: x") in rows


def test_isp_judge_from_files(tmp_path, iplan):
    pe = iplan["edges"][EDGE]
    (tmp_path / "isp_plan.json").write_text(json.dumps(iplan))
    (tmp_path / "isp_phases.json").write_text(json.dumps({"edges": {EDGE: phases(plan_e=pe)}}))
    lines, ok = E.judge(tmp_path, REGEX)
    assert ok and f"RESULT ISP {EDGE}: PASS" in lines
    (tmp_path / "isp_phases.json").write_text(json.dumps({"edges": {}}))
    assert not E.judge(tmp_path, REGEX)[1]


# ---------------------------------------------------------------- ISP limits: live helpers (fakes)

class Eos:
    def __init__(self, ping_text="2 packets transmitted, 2 received"):
        self.cmds, self.ping_text, self.fail = [], ping_text, set()

    def run(self, node, cmds, fmt="json"):
        self.cmds.append((node, cmds))
        if any(c in self.fail for c in cmds):
            raise CommandError(1002, "invalid command")
        if cmds[0].startswith("ping "):
            return [{"output": self.ping_text}]
        return [{}]


def test_ping_gate_on_the_eos_side(iplan):
    pe = iplan["edges"][EDGE]
    ok = E.ping_gate(E.OneNode(Eos(), EDGE), pe["v4_peers"], LAB["isp"])
    assert all(r[1] for r in ok) and len(ok) == 4
    bad = E.ping_gate(E.OneNode(Eos("2 packets transmitted, 0 received"), EDGE), pe["v4_peers"], LAB["isp"])
    assert not any(r[1] for r in bad)


def test_restore_tries_every_step_and_keeps_errors(iplan, monkeypatch):
    pe = iplan["edges"][EDGE]
    eos = Eos()
    eos.fail.add(LAB["isp"]["clear_cmd"].format(ip="10.64.60.16"))
    done = []

    class Frr:
        def set_extras(self, p):
            done.append(("extras", p))

        def shut(self, down):
            done.append(("shut", down))
    monkeypatch.setattr(E.IL, "wait_bgp_ready", lambda t, ips, L: {"summary": established(pe), "established_s": 1})
    r = E.restore(E.OneNode(eos, EDGE), pe, Frr(), [Frr(), Frr()], LAB["isp"])
    assert list(r["errors"]) == ["clear"]
    assert ("extras", []) in done and done.count(("shut", False)) == 2
    assert (EDGE, ["configure", *pe["restore_lines"], "end"]) in eos.cmds


def test_run_edge_end_to_end_on_a_simulated_edge(iplan, monkeypatch):
    """run_edge + restore + edge_rows against a small EOS/FRR simulator (limits as the lab sets them): PASS; the same
    simulator with no session teardown above maximum-routes: FAIL on phase c."""
    pe = iplan["edges"][EDGE]
    lim = pe["limits"]
    isp1, isp2 = pe["tested"][0]["isp_ip"], pe["tested"][1]["isp_ip"]

    def make(teardown=True):
        st = {"extras": 0, "up": True, "breached": False, "shut": set(), "log": []}

        class Sim:
            def run(self, node, cmds, fmt="json"):
                c = cmds[0]
                if c.startswith("ping "):
                    return [{"output": "2 packets transmitted, 2 received"}]
                if c == "show ip bgp summary":
                    peers = {ip: {"peerState": "Idle" if ip in st["shut"] else "Established",
                                  "prefixReceived": 1, "prefixAccepted": 1} for ip in pe["v4_peers"]}
                    ok1 = st["up"] and not st["breached"]
                    peers[isp1] = {"peerState": "Established" if ok1 else "Idle",
                                   "prefixReceived": st["extras"] + 1 if ok1 else 0, "prefixAccepted": 1 if ok1 else 0}
                    return [{"vrfs": {"default": {"peers": peers}}}]
                if c.startswith("show ip route "):
                    via = isp1 if st["up"] and not st["breached"] else isp2
                    return [{"vrfs": {"default": {"routes": {"0.0.0.0/0": {"vias": [{"nexthopAddr": via}]}}}}}]
                if c == "show logging":
                    return [{"output": "\n".join(st["log"])}]
                if c.startswith("show ip bgp neighbors"):
                    return [{"output": "BGP state is Idle, maximum routes exceeded"}]
                if c == LAB["isp"]["clear_cmd"].format(ip=isp1):
                    st["breached"] = False
                return [{}]

        class Frr:
            def __init__(self, container, asn, ceos_ip):
                self.ip = next(s["isp_ip"] for s in pe["sessions"] if s["edge_ip"] == ceos_ip)

            def set_extras(self, prefixes):
                st["extras"] = len(prefixes)
                if st["extras"] + 1 > lim["warning_count"]:
                    st["log"].append(f"Bgp: %BGP-5-IF_MAXROUTESEARLYWARNING: peer {isp1} warning limit reached ({len(st['log'])})")
                if st["extras"] + 1 > lim["max_routes"] and teardown:
                    st["breached"] = True

            def shut(self, down):
                if self.ip == isp1:
                    st["up"] = not down
                else:
                    (st["shut"].add if down else st["shut"].discard)(self.ip)
        return Sim(), Frr, st

    monkeypatch.setattr(E.time, "sleep", lambda s: None)
    monkeypatch.setattr(E.IL.time, "sleep", lambda s: None)
    L = {**LAB["isp"], "settle_s": 0, "hold_s": 0, "bgp_ready_timeout_s": 0, "established_timeout_s": 0}
    for teardown, want in ((True, True), (False, False)):
        sim, frr, st = make(teardown)
        monkeypatch.setattr(E.IL, "Frr", frr)
        class Dk:   # the edge's Bgp agent log (isp_edge.agent_log), not show logging (rsyslog down in cEOS)
            def sh(self, node, cmd, timeout=120, check=True):
                return "\n".join(st["log"])
        rec = E.run_edge(sim, Dk(), EDGE, pe, L)
        rows = E.edge_rows(pe, json.loads(json.dumps(rec)), REGEX)
        assert F.verdict({"ISP": rows})[1] is want, [r for r in rows if r[1] != "PASS"]
        assert not st["shut"] and not st["breached"] and st["extras"] == 0      # restored
        if not want:
            assert [r[0] for r in rows if r[1] == "FAIL"] == ["ISP c above maximum-routes: session torn down and held down"]


# ---------------------------------------------------------------- per-check split

def test_every_check_not_single_box_is_run_or_listed_absent(bplan):
    """lab takes every check of a border device that the single-box recording cannot prove (on_single_box, the
    recorder's wiring), not a type list: the 5 DC1-BORDER-SL1 SVI routes (VLANs on LACP port-channels) are lab-only."""
    from lab.checks.intent import build_intent, expected_checks, on_single_box
    intent = build_intent({d: CFG[d] for d in CFG if d in {n["name"] for n in TOPO["nodes"]}})
    want = {c["id"] for c in expected_checks(intent)
            if c["node"] in READ and not on_single_box(c)}
    got = ids(bplan) | {a["id"] for a in bplan["absent"]}
    assert want == got
    sl1 = [i for i in want if i.startswith("DC1-BORDER-SL1:vrf-route:")]
    assert len(sl1) == 5


def test_svi_route_absent_only_when_no_vlan_member_port_has_a_lab_link(bplan):
    absent = {a["id"]: a["why"] for a in bplan["absent"]}
    sl1 = sorted(i for i in absent if i.startswith("DC1-BORDER-SL1:vrf-route:"))
    assert len(sl1) == 5                                    # the firewalls on the SL1 port-channels are not lab nodes
    assert all(absent[i].startswith("no port of VLAN") for i in sl1)
    t = copy.deepcopy(TOPO)                                 # wire one firewall: its port-channel member gets a lab link
    t["nodes"].append({"name": "FW1A", "kind": "linux"})
    t["links"].append({"a": {"node": "DC1-BORDER-SL1", "interface": "Ethernet1/1"}, "b": {"node": "FW1A", "interface": "eth1"}})
    p = B.build_plan(CFG, t, LAB, READ)
    assert set(sl1) <= ids(p)
