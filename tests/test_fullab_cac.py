"""Offline tests of lab/fullab/cac.py and lab/fullab/cac_lab.py (lab rows CAC-1, CAC-2, CAC-3). Fixtures: the deployed lab
topology (lab_topology_traffic.json) and one Infrahub leaf render (DC1-POD01-L1.cfg before the change).
Every check is also run on a deliberately wrong input and must FAIL."""
import copy
import json
from pathlib import Path

import pytest

from lab.fullab import cac as C
from lab.fullab import cac_lab as K

FX = Path(__file__).resolve().parent / "fixtures" / "fullab" / "cac"
TOPO = json.loads((FX / "lab_topology.json").read_text())
L1 = (FX / "DC1-POD01-L1.cfg").read_text()
NODES = {n["name"]: n for n in TOPO["nodes"]}
KINDS = {n: v["kind"] for n, v in NODES.items()}
HOSTS = {n for n, v in NODES.items() if v["kind"] == "linux" and v["groups"].get("role") != "isp"}
CABLES = sorted([[ln["a"]["node"], ln["a"]["interface"]], [ln["b"]["node"], ln["b"]["interface"]]]
                for ln in TOPO["links"] if ln["a"]["node"] not in HOSTS and ln["b"]["node"] not in HOSTS)
LAB = C.load_lab()
FAST = {**LAB, "cac2": {**LAB["cac2"], "diff_wait_s": 0, "diff_poll_s": 0, "merge_wait_s": 0}}   # flow tests: no waits


def inv():
    return {"devices": [{"name": n, "role": v["groups"].get("role"), "model": v.get("model")} for n, v in NODES.items()],
            "models": TOPO["models"], "cables": CABLES}


# ---------------------------------------------------------------- CAC-1 / CAC-2 Infrahub side

def test_pick_change_first_leaf_first_cabled_port_in_model_order():
    ceos = [n for n, k in KINDS.items() if k == "arista_ceos"]
    dev, ifn = C.pick_change(inv(), ceos, LAB["change"]["role"])
    leaves = sorted(n for n in ceos if NODES[n]["groups"]["role"] == "leaf")
    assert dev == leaves[0]
    cabled = {i for p in CABLES for d, i in p if d == dev}
    order = TOPO["models"][NODES[dev]["model"]]["interfaces"]
    assert ifn == next(p for p in order if p in cabled)
    assert ifn not in {ln["a"]["interface"] for ln in TOPO["links"] if ln["b"]["node"] in HOSTS and ln["a"]["node"] == dev}
    with pytest.raises(ValueError, match="no lab cEOS with role"):
        C.pick_change(inv(), ceos, "no-such-role")


def test_canon_ignores_edge_order_and_finds_value_change():
    a = {"D": {"edges": [{"node": {"n": 1}}, {"node": {"n": 2}}]}}
    b = {"D": {"edges": [{"node": {"n": 2}}, {"node": {"n": 1}}]}}
    assert C.canon(a) == C.canon(b)
    c = copy.deepcopy(a)
    c["D"]["edges"][0]["node"]["n"] = 3
    assert C.data_changed({"x": C.canon(a), "y": C.canon(a)}, {"x": C.canon(c), "y": C.canon(b)}) == ["x"]


def desc_change(text, port, new):
    old = next(ln for ln in text.split(f"interface {port}\n", 1)[1].splitlines() if ln.strip().startswith("description"))
    return text.replace(f"interface {port}\n{old}\n", f"interface {port}\n   description {new}\n", 1), old.strip()[12:]


def test_cac1_report_lists_only_changed_devices_with_their_line_diff():
    new, old = desc_change(L1, "Ethernet49/1", "lab CAC test change x")
    base = {"DC1-POD01-L1": L1, "DC1-POD01-L2": L1.replace("L1", "L2")}
    rep = C.diff_report(base, {**base, "DC1-POD01-L1": new})
    assert list(rep) == ["DC1-POD01-L1"]
    assert C.one_description_change(rep["DC1-POD01-L1"], old, "lab CAC test change x")
    assert C.changed_lines(rep["DC1-POD01-L1"]) == ([f"   description {old}"], ["   description lab CAC test change x"])


def test_cac1_verdict_pass_and_fail_first():
    new, old = desc_change(L1, "Ethernet49/1", "chg")
    rep = C.diff_report({"DC1-POD01-L1": L1}, {"DC1-POD01-L1": new})
    args = dict(dev="DC1-POD01-L1", old=old, new="chg", report=rep, data_diff=["DC1-POD01-L1"],
                rendered=["DC1-POD01-L1"], base_after=old, cleanup={"branch": "deleted"})
    assert C.cac1_verdict(**args)[1]
    wrong = {  # each a deliberately wrong input: must FAIL
        "device missing": {"report": {}},
        "extra device reported": {"report": {**rep, "DC1-POD01-L2": ["-a", "+b"]}},
        "two-line diff": {"report": C.diff_report({"DC1-POD01-L1": L1}, {"DC1-POD01-L1": new.replace("mtu 9214", "mtu 1500", 1)})},
        "base branch changed": {"base_after": "chg"},
        "branch left": {"cleanup": {"branch": "Error"}},
        "unrendered data change": {"data_diff": ["DC1-POD01-L1", "DC1-POD01-L2"]},
    }
    for name, w in wrong.items():
        lines, ok, cause = C.cac1_verdict(**{**args, **w})
        assert not ok and cause, name


def test_cac2_verdict_pass_and_fail_first():
    new, old = desc_change(L1, "Ethernet49/1", "chg")
    base = {"DC1-POD01-L1": L1}
    d = {"DC1-POD01-L1": C.canon({"a": 1}), "DC1-POD01-L2": C.canon({"a": 2})}
    attrs = {"description": old, "mtu": 9214}
    args = dict(dev="DC1-POD01-L1", base=base, merged={"DC1-POD01-L1": new}, reverted=dict(base), diff_nodes=["i1"],
                iface_id="i1", data_before=d, data_after=dict(d), attrs_before=attrs, attrs_after=dict(attrs))
    assert C.cac2_verdict(**args)[1]
    lines, ok, cause = C.cac2_verdict(**{**args, "diff_nodes": None})    # SDK without diff summary: not judged = FAIL
    assert not ok and "branch diff not read" in cause and "not read" in lines[1]
    wrong = {
        "revert not byte-equal": {"reverted": {"DC1-POD01-L1": L1 + "\n"}},
        "merge did not change": {"merged": dict(base)},
        "branch diff has another node": {"diff_nodes": ["i1", "i2"]},
        "main query data not back": {"data_after": {**d, "DC1-POD01-L2": C.canon({"a": 3})}},
        "interface attribute not back": {"attrs_after": {**attrs, "description": "chg"}},
        "render set missing": {"reverted": {}},
    }
    for name, w in wrong.items():
        assert not C.cac2_verdict(**{**args, **w})[1], name


def test_diff_node_ids():
    assert C.diff_node_ids([{"id": "a"}, {"node_uuid": "b"}]) == ["a", "b"]
    assert C.diff_node_ids([{"kind": "x"}]) is None and C.diff_node_ids(None) is None


# ---------------------------------------------------------------- CAC-2 lab

def test_cac2_precheck_and_judge_pass_and_fail_first():
    b = {"A": "x", "B": "y"}
    assert K.cac2_precheck(b, dict(b), {**b, "C": "z"}) == []
    assert K.cac2_precheck(b, {"A": "x", "B": "y2"}, b)                 # revert not byte-equal
    assert K.cac2_precheck(b, dict(b), {"A": "x", "B": "OTHER"})        # lab not at the baseline
    assert K.cac2_precheck(b, dict(b), {"A": "x"})                      # affected device not in the lab
    aff, ch = ["A", "B"], ["A"]
    good = dict(changed=ch, affected=aff, merged_st={"A": "pushed", "B": "no-change"},
                rev_st={"A": "pushed", "B": "no-change"}, rep_st={"A": "no-change", "B": "no-change"},
                dry_all={"A": "no-change", "B": "no-change", "C": "no-change"}, fab_ok=True)
    assert K.cac2_judge(**good)[0]
    wrong = {"merge not pushed": {"merged_st": {"A": "no-change", "B": "no-change"}},
             "revert rolled back": {"rev_st": {"A": "rolled-back-pending", "B": "no-change"}},
             "repush changed": {"rep_st": {"A": "pushed", "B": "no-change"}},
             "other switch differs": {"dry_all": {"A": "no-change", "B": "no-change", "C": "dry-run"}},
             "pushed outside the affected set": {"merged_st": {"A": "pushed", "B": "no-change", "C": "pushed"}},
             "fabric down": {"fab_ok": False}, "nothing changed": {"changed": []}}
    for name, w in wrong.items():
        assert not K.cac2_judge(**{**good, **w})[0], name


# ---------------------------------------------------------------- CAC-3

def tlv(t, v):
    return ((t << 9) | len(v)).to_bytes(2, "big") + v


def lldpdu(sysname, port):
    return (tlv(1, b"\x04" + bytes(6)) + tlv(2, b"\x05" + port.encode()) + tlv(3, b"\x00\x78")
            + tlv(5, sysname.encode()) + tlv(0, b"")).hex()


def observed_ok(exp):
    """What a correctly cabled lab shows: cEOS LLDP tables and FRR-node captures from a cEOS sender."""
    ceos, caps = {}, {}
    for me, p in exp.items():
        if KINDS[p[0]] != "arista_ceos":
            continue
        if KINDS[me[0]] == "arista_ceos":
            ceos.setdefault(me[0], []).append({"port": me[1].replace("Ethernet", "Et"), "neighborDevice": p[0],
                                               "neighborPort": p[1], "ttl": 120})
        else:
            caps.setdefault(me[0], {}).setdefault(me[1], []).append(lldpdu(p[0], p[1]))
    obs = {}
    for n, rows in ceos.items():
        obs.update(K.parse_ceos_lldp(n, {"lldpNeighbors": rows + [{"port": "Management1", "neighborDevice": "X",
                                                                  "neighborPort": "Management1"}]}))
    for n, d in caps.items():
        obs.update(K.parse_capture(n, {**d, "eth0": [lldpdu("mgmt-peer", "Management1")]}))
    return obs


def test_expected_links_from_infrahub_cables_and_topology_hosts():
    exp, probs, hosts = K.expected_links(TOPO, CABLES)
    assert probs == [] and len(hosts) == 7 and len(exp) == 2 * len(TOPO["links"])
    assert exp[("DC1-POD01-L5", "Ethernet2")] == ("DC1-POD01-H4", "eth1")
    _, probs, _ = K.expected_links(TOPO, CABLES[1:])                     # fail first: a lab link without its cable
    assert probs and "without an Infrahub cable" in probs[0]
    extra = CABLES + [[["DC1-POD01-L1", "Ethernet55/1"], ["DC1-POD01-S1", "Ethernet55/1"]]]
    assert "not in the lab topology" in K.expected_links(TOPO, extra)[1][0]


def test_parse_lldpdu_and_ceos_reply():
    assert K.parse_lldpdu(lldpdu("DC1-POD01-L5", "Ethernet1")) == ("DC1-POD01-L5", "Ethernet1")
    r = K.parse_ceos_lldp("DC1-POD01-L5", {"lldpNeighbors": [{"port": "Ethernet49/1", "neighborDevice": "DC1-POD01-S1",
                                                              "neighborPort": "Ethernet5/1", "ttl": 120}]})  # shape seen in the lab
    assert r == {("DC1-POD01-L5", "Ethernet49/1"): {("DC1-POD01-S1", "Ethernet5/1")}}


def test_lldp_report_clean_then_fail_first_on_wrong_inputs():
    exp, _, _ = K.expected_links(TOPO, CABLES)
    obs = observed_ok(exp)
    assert K.lldp_report(exp, obs, KINDS) == []
    bad = dict(obs)
    k = ("DC1-POD01-S1", "Ethernet5/1")
    bad[k] = {("DC1-POD01-L6", "Ethernet49/1")}
    assert [(r["node"], r["port"]) for r in K.lldp_report(exp, bad, KINDS)] == [k]
    bad = dict(obs)
    del bad[("DC1-BORDER-ISP1", "eth1")]                                 # ISP saw nothing
    assert [(r["node"], r["port"]) for r in K.lldp_report(exp, bad, KINDS)] == [("DC1-BORDER-ISP1", "eth1")]
    bad = {**obs, ("DC1-POD01-L1", "Ethernet40"): {("DC1-POD01-L2", "Ethernet40")}}   # neighbour on an uncabled port
    assert [(r["node"], r["port"]) for r in K.lldp_report(exp, bad, KINDS)] == [("DC1-POD01-L1", "Ethernet40")]


def test_miscable_swap_reported_on_exactly_the_two_host_ports():
    leaf, hl = K.pick_miscable(TOPO, "leaf")
    assert leaf == "DC1-POD01-L5" and hl == [("Ethernet1", "DC1-POD01-H3", "eth1"), ("Ethernet2", "DC1-POD01-H4", "eth1")]
    exp, _, _ = K.expected_links(TOPO, CABLES)
    obs = observed_ok(exp)
    (pa, ha, ia), (pb, hb, ib) = hl
    obs[(ha, ia)], obs[(hb, ib)] = obs[(hb, ib)], obs[(ha, ia)]           # what the host-end swap shows
    rep = K.lldp_report(exp, obs, KINDS)
    ports = {(ha, ia), (hb, ib)}
    assert {(r["node"], r["port"]) for r in rep} == ports
    restore = {"ok": True, "error": None}
    assert K.cac3_judge([], rep, ports, [], restore, [])[0]
    assert not K.cac3_judge([], [], ports, [], restore, [])[0]                     # miscable not detected
    assert not K.cac3_judge([], rep + [{"node": "X", "port": "e"}], ports, [], restore, [])[0]   # extra port
    assert not K.cac3_judge([], rep, ports, [], {"ok": False, "error": "x"}, [])[0]
    assert not K.cac3_judge([], rep, ports, rep, restore, [])[0]                    # not clean after the restore
    assert not K.cac3_judge(rep, None, ports, [], restore, [])[0]                   # dirty before: swap not run
    with pytest.raises(ValueError):
        K.pick_miscable(TOPO, "super_spine")


def test_swap_script_symmetric_and_cEOS_end_untouched():
    s = K.swap_script(11, 22, "eth1", "eth1", "bond0", "bond0", "cac")
    assert "nsenter -t 11 -n ip link set caca netns 22" in s and "nsenter -t 22 -n ip link set cacb netns 11" in s
    assert "nsenter -t 22 -n ip link set caca name eth1" in s and "nsenter -t 11 -n ip link set cacb name eth1" in s
    assert s.count("master bond0") == 2 and "veth" not in s and "del" not in s and "containerlab" not in s


def test_link_state_lacp_and_interval():
    t = ("2112: eth1@if2113: <BROADCAST,MULTICAST,SLAVE,UP,LOWER_UP> mtu 9164 qdisc noqueue master bond0 state UP mode "
         "DEFAULT group default")                                        # shape seen in the lab
    assert K.link_state(t) == {"peer_ifindex": 2113, "master": "bond0"}
    bond = ("Bonding Mode: IEEE 802.3ad Dynamic link aggregation\n\nSlave Interface: eth1\nMII Status: up\n"
            "details partner lacp pdu:\n    system priority: 32768\n    system mac address: 00:1c:73:a1:51:50\n")
    assert K.lacp_partner(bond, "eth1")
    assert not K.lacp_partner(bond.replace("00:1c:73:a1:51:50", "00:00:00:00:00:00"), "eth1")
    assert not K.lacp_partner(bond, "eth2")
    assert K.lldp_interval("LLDP transmit interval      : 30 seconds\nLLDP transmit holdtime      : 120 seconds") == 30
    with pytest.raises(ValueError):
        K.lldp_interval("no lldp")


# ---------------------------------------------------------------- CAC-1 / CAC-2 flow with a fake Infrahub

class FakeBranches:
    def __init__(self, live):
        self.live = live

    def create(self, branch_name, **_):
        self.live.store[branch_name] = dict(self.live.store[self.live.base])

    def delete(self, name):
        self.live.store.pop(name)

    def merge(self, branch_name):
        self.live.store[self.live.base] = dict(self.live.store[branch_name])


class FakeLive:
    """Infrahub of two devices; the device config = its description (the render) plus the peer name."""
    def __init__(self, base="main", leak=False):
        self.base, self.leak = base, leak
        self.store = {base: {"DC1-POD01-L1": "old", "DC1-POD01-L2": "x"}}
        self.c = type("C", (), {})()
        self.c.branch = FakeBranches(self)
        self.computed = set()               # Infrahub: no DiffTree until DiffUpdate ran for the branch (infrahub-sdk 1.23.2)
        self.c.execute_graphql = lambda query, variables, branch_name: self.computed.add(variables["b"]) or {}
        self.c.get_diff_summary = lambda branch: ([{"id": "i1", "action": "updated"},
                                                   {"id": "dev1", "action": "unchanged"}] if branch in self.computed else [])
        self.inv = inv()
        self.sel = {"ceos": ["DC1-POD01-L1", "DC1-POD01-L2"]}
        self.targets = {"DC1-POD01-L1": "leaf_config", "DC1-POD01-L2": "leaf_config"}

    DIFF_UPDATE = getattr(C.Live, "DIFF_UPDATE", "")
    branch_diff = getattr(C.Live, "branch_diff", None)

    def data(self, b):
        return {n: C.canon({"d": v}) for n, v in self.store[b].items()}

    def attrs(self, b, dev, ifn):
        return {"description": self.store[b]["DC1-POD01-L1"]}

    def set_desc(self, b, dev, ifn, v):
        self.store[b][dev] = v
        if self.leak:                       # a wrong change: another device's data moves with it
            self.store[b]["DC1-POD01-L2"] = "leak"
        return "i1"

    def render(self, devs, b, d, out):
        d.mkdir(parents=True, exist_ok=True)
        for n in devs:
            (d / f"{n}.cfg").write_text(f"hostname {n}\ninterface Ethernet49/1\n   description {self.store[b][n]}\n")
        return []


class A:
    def __init__(self, out):
        self.out, self.base_branch, self.run_id = out, "main", "t1"


def test_run_cac1_flow_fake(tmp_path, capsys):
    f = FakeLive()
    assert C.run_cac1(A(tmp_path), LAB, f) == 0
    assert set(f.store) == {"main"} and f.store["main"]["DC1-POD01-L1"] == "old"
    rep = (tmp_path / "cac1" / "report.txt").read_text()
    assert rep.startswith("== DC1-POD01-L1 (leaf_config)") and "DC1-POD01-L2" not in rep
    assert "RESULT CAC-1: PASS" in capsys.readouterr().out
    g = FakeLive(leak=True)                 # a change that also moves L2's data: L2 changes too, so it is reported
    assert C.run_cac1(A(tmp_path / "w"), LAB, g) == 0
    assert "== DC1-POD01-L2" in (tmp_path / "w" / "cac1" / "report.txt").read_text()
    h = FakeLive()                          # fail first: the change never reaches the branch (no diff for the device)
    h.set_desc = lambda b, dev, ifn, v: "i1"
    assert C.run_cac1(A(tmp_path / "x"), LAB, h) == 1


def test_run_cac2_flow_fake(tmp_path, capsys):
    f = FakeLive()
    assert C.run_cac2(A(tmp_path), FAST, f) == 0
    assert f.store["main"] == {"DC1-POD01-L1": "old", "DC1-POD01-L2": "x"} and set(f.store) == {"main"}
    info = json.loads((tmp_path / "cac2" / "info.json").read_text())
    assert info["affected"] == ["DC1-POD01-L1"] and info["merged"] and info["reverted"]
    assert "RESULT CAC-2 infrahub: PASS" in capsys.readouterr().out
    g = FakeLive(leak=True)                 # fail first: the branch moves another device's data; the revert leaves it
    assert C.run_cac2(A(tmp_path / "w"), FAST, g) == 1


def test_cac2_branch_diff_needs_diffupdate_and_empty_diff_fails(tmp_path, capsys):
    """Seen in the lab: get_diff_summary gave [] (no DiffTree computed) and the run failed before the merge. New: DiffUpdate first;
    a diff still empty after diff_wait_s is a FAIL, not a pass."""
    lab = {**LAB, "cac2": {**LAB["cac2"], "diff_wait_s": 0, "diff_poll_s": 0}}
    f = FakeLive()
    assert C.diff_node_ids(f.c.get_diff_summary(branch="b")) == []     # the lab reply: no DiffTree yet
    assert f.branch_diff("b", 0, 0) == ["i1"]              # after DiffUpdate; the 'unchanged' parent left out
    g = FakeLive()                                          # fail first: Infrahub never computes the diff
    g.c.execute_graphql = lambda query, variables, branch_name: {}
    assert C.run_cac2(A(tmp_path), lab, g) == 1
    out = capsys.readouterr().out
    assert "diff empty" in out and g.store["main"]["DC1-POD01-L1"] == "old"
    assert "query data equal to the start on 2/2" in out    # real end read, not the earlier '0/72' artifact
    assert "renders not compared (merged False" in out
    assert "'cac2r-t1': 'not created'" in out                # no BranchDelete on a branch never created


def test_cac2_verdict_end_read_missing_fails():
    d = {"DC1-POD01-L1": "x"}
    lines, ok, cause = C.cac2_verdict("DC1-POD01-L1", {}, {}, {}, None, "i1", d, {}, {"a": 1}, {}, False, False)
    assert not ok and "not read" in lines[1] and "not merged" in cause and "not read at the end" in cause


def test_branch_diff_none_stops_the_run_before_the_merge(tmp_path, capsys):
    """An SDK without get_diff_summary cannot judge the branch diff: the run stops (no merge), the row FAILs."""
    lab = {**LAB, "cac2": {**LAB["cac2"], "diff_wait_s": 0, "diff_poll_s": 0}}
    f = FakeLive()
    del f.c.get_diff_summary
    assert f.branch_diff("b", 0, 0) is None
    assert C.run_cac2(A(tmp_path), lab, f) == 1
    out = capsys.readouterr().out
    assert "diff not read" in out and "RESULT CAC-2 infrahub: FAIL" in out
    assert f.store["main"]["DC1-POD01-L1"] == "old"                    # stopped before the merge


def test_branch_diff_polls_until_infrahub_has_computed_it():
    """DiffUpdate may return before the DiffTree is stored: the summary is polled until it lists the change."""
    f, t = FakeLive(), [0.0]
    replies = iter([[], [], [{"id": "i1", "action": "updated"}]])
    f.c.get_diff_summary = lambda branch: next(replies)
    ids = f.branch_diff("b", 30, 5, sleep=lambda s: t.__setitem__(0, t[0] + s), now=lambda: t[0])
    assert ids == ["i1"] and t[0] == 10
    g, t = FakeLive(), [0.0]
    g.c.get_diff_summary = lambda branch: []
    assert g.branch_diff("b", 30, 5, sleep=lambda s: t.__setitem__(0, t[0] + s), now=lambda: t[0]) == [] and t[0] == 30


# ---------------------------------------------------------------- CAC-2 lab push on cEOS (platform filter)

def cac2_case():
    """Fake cEOS (tests/test_fullab_ops.py FakeEOS: rejects storm-control inside a session, as cEOS 4.36.2F did in the lab):
    the lab booted without the storm-control line (rejected at boot); the Infrahub renders carry it."""
    import test_fullab_ops as T0
    from lab.fullab import ops as O
    clk, booted, eos, t = T0.setup({"A-L1": "leaf", "SS1": "super_spine"})
    base = {"A-L1": T0.leaf_with_storm("A-L1"), "SS1": booted["SS1"]}
    merged = {**base, "A-L1": base["A-L1"].replace("   description up\n", "   description lab CAC test change t1\n", 1)}
    waves = O.plan_waves(T0.topo({"A-L1": "leaf", "SS1": "super_spine"}), T0.LAB, ["A-L1"])
    return T0, O, eos, t, base, merged, waves


def judge_seq(seq, changed, affected):
    st = {k: dict(sorted(v.node_status.items())) for k, v in seq.items()}
    return K.cac2_judge(changed, affected, st["merged"], st["revert"], st["repush"], st["dry"], True)


def test_cac2_lab_unfiltered_push_fails_on_ceos():
    T0, O, eos, t, base, merged, waves = cac2_case()
    seq = K.cac2_push(t, base, merged, ["A-L1"], waves, ["A-L1", "SS1"], T0.P, T0.T, lambda n: True, 2)
    assert seq["merged"].node_status["A-L1"] == "failed"
    assert "not supported on this hardware platform" in seq["merged"].results["A-L1"].message
    assert not judge_seq(seq, ["A-L1"], ["A-L1"])[0]


def test_cac2_lab_platform_filtered_push_passes():
    T0, O, eos, t, base, merged, waves = cac2_case()
    base_f, merged_f, rec, causes = K.cac2_intended(t, base, merged, ["A-L1"], T0.P, 2, "description lab CAC test change t1")
    assert causes == [] and rec["removed"] == {"A-L1": ["storm-control broadcast level pps 5000"]}
    assert "storm-control" not in merged_f["A-L1"] and "description lab CAC test change t1" in merged_f["A-L1"]
    seq = K.cac2_push(t, base_f, merged_f, ["A-L1"], waves, ["A-L1", "SS1"], T0.P, T0.T, lambda n: True, 2)
    ok, why = judge_seq(seq, ["A-L1"], ["A-L1"])
    assert ok, why
    assert eos.run["A-L1"] == T0.norm(base_f["A-L1"].splitlines())          # back to the baseline


def test_cac2_lab_filter_stops_when_the_change_line_is_removed_or_moves_platform_lines():
    T0, O, eos, t, base, merged, waves = cac2_case()
    eos.unsupported = eos.unsupported | {"description lab CAC test change t1"}  # fail first: the filter eats the change
    causes = K.cac2_intended(t, base, merged, ["A-L1"], T0.P, 2, "description lab CAC test change t1")[3]
    assert any("not in the filtered merged config" in c for c in causes)
    assert any("alters the platform-removed lines" in c for c in causes)


def test_cac2_lab_dry_run_diffs_recorded_for_drifted_nodes():
    """Seen in the lab: dry-run not no-change on two switches; cac2-lab.json must carry their session diff lines."""
    T0, O, eos, t, base, merged, waves = cac2_case()
    base_f, merged_f, rec, causes = K.cac2_intended(t, base, merged, ["A-L1"], T0.P, 2, "description lab CAC test change t1")
    t.run("SS1", ["configure", "interface Loopback0", "description drift left by another row", "end"])
    seq = K.cac2_push(t, base_f, merged_f, ["A-L1"], waves, ["A-L1", "SS1"], T0.P, T0.T, lambda n: True, 2)
    ok, why = judge_seq(seq, ["A-L1"], ["A-L1"])
    assert not ok and "SS1" in why
    dd = K.dry_diffs(seq["dry"])
    assert list(dd) == ["SS1"] and any("drift left by another row" in ln for ln in dd["SS1"])
