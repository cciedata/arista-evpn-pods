"""Offline tests of the lab failure rows FAIL-1..3 (lab/fullab/failover.py, lab/fullab/loss_meter.py).

Inputs: the Infrahub renders and the built lab topology input of tests/test_fullab_bringup.py; pcaps built byte by byte
(tests/test_fullab_failure_domain.py builders); route replies in the recorded cEOS shape (tests/fixtures/checks/real);
ping output in the iputils and BusyBox forms. Every assertion passes on the fixture and fails on its own negative.
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import test_fullab_bringup as GB  # noqa: E402
import test_fullab_failure_domain as TF  # noqa: E402
from lab.fullab import failover as V  # noqa: E402
from lab.fullab import failure_domain as F  # noqa: E402
from lab.fullab import loss_meter as M  # noqa: E402

LAB = V.load_lab()
DESIGN = {"failover_max_loss_ms": 1000, "drain_max_loss_ms": 0, "bgp_convergence_time": 300}
PLAN = V.build_plan(GB.CFG, GB.DOC, LAB, F.load_lab(), DESIGN)
PLAN0 = V.build_plan(GB.CFG, GB.DOC, LAB, F.load_lab(), {k: v for k, v in DESIGN.items() if k != "bgp_convergence_time"})


# ---------------------------------------------------------------- plan

def test_limits_come_from_the_design_keys():
    assert PLAN["limits"]["FAIL-1"] == {"key": "failover_max_loss_ms", "ms": 1000}
    assert PLAN["limits"]["FAIL-2"] == {"key": "drain_max_loss_ms", "ms": 0}
    assert PLAN["limits"]["FAIL-3"]["ms"] == 1000


def test_missing_or_bad_limit_is_none_never_a_default():
    p = V.build_plan(GB.CFG, GB.DOC, LAB, F.load_lab(), {"failover_max_loss_ms": 1000})
    assert p["limits"]["FAIL-2"]["ms"] is None and p["limits"]["FAIL-1"]["ms"] == 1000
    assert V.design_limit({"x": True}, "x") is None and V.design_limit({"x": "1000"}, "x") is None
    assert V.design_limit({"x": -1}, "x") is None and V.design_limit({"x": {"value": 250}}, "x") == 250


def test_bfd_detect_from_the_render():
    txt = GB.CFG["DC1-POD01-S1"]
    assert "   multihop interval 300 min-rx 300 multiplier 3" in txt
    assert PLAN["bfd_detect_ms"]["DC1-POD01-S1"] == 900
    assert V.bfd_detect_ms(txt.replace("min-rx 300", "min-rx 500")) == 1500
    assert V.bfd_detect_ms("hostname X\n") is None


def test_flow_is_the_failure_domain_flow():
    fp = F.build_plan(GB.CFG, GB.DOC, F.load_lab())
    assert PLAN["host_a"] == fp["host_a"] and PLAN["host_b"] == fp["host_b"] and PLAN["leaf_a"] == "DC1-POD01-L1"


def test_node_links_cover_every_topology_link_with_clab_names():
    n = sum(1 for ln in GB.DOC["links"] if "DC1-POD01-S1" in (ln["a"]["node"], ln["b"]["node"]))
    links = PLAN["links"]["DC1-POD01-S1"]
    assert n == len(links) == 16
    up = next(ln for ln in links if ln["peer"] == "DC1-POD01-L1")
    models = GB.DOC["models"]
    s1 = next(x for x in GB.DOC["nodes"] if x["name"] == "DC1-POD01-S1")
    assert up["eth"] == f"eth{models[s1['model']]['interfaces'].index(up['iface']) + 1}"
    assert up["peer_iface"] == "Ethernet49/1" and up["peer_eth"] == PLAN_UPLINK_ETH


PLAN_UPLINK_ETH = F.build_plan(GB.CFG, GB.DOC, F.load_lab())["uplinks"]["Ethernet49/1"]


def test_candidates_by_peer_role():
    ups = V.candidates(PLAN, "DC1-POD01-L1", "pod_spine")
    assert sorted(ln["peer"] for ln in ups) == [f"DC1-POD01-S{i}" for i in (1, 2, 3, 4)]
    ss = V.candidates(PLAN, "DC1-POD01-S1", "super_spine")
    assert sorted({ln["peer"] for ln in ss}) == ["DC1-SS1A", "DC1-SS1B"] and len(ss) == 8


def test_veth_one_per_link_both_ends_by_container():
    av = V.veth_argv(PLAN, "DC1-SS1A")
    assert len(av) == len(PLAN["links"]["DC1-SS1A"])
    a = av[0]
    assert a[:4] == ["containerlab", "tools", "veth", "create"] and a[5].startswith("clab-fullab-DC1-SS1A:eth")
    assert a[7].startswith(PLAN["container_prefix"]) and a[7].split(":")[0][len("clab-fullab-"):] in PLAN["ceos"]


def test_drain_lines_fill_the_victim_asn():
    lines = V.drain_lines(LAB, "drain_add", PLAN, "DC1-POD01-S1")
    asn = F.leaf_facts(GB.CFG["DC1-POD01-S1"])["asn"]
    assert f"   set as-path prepend {asn} {asn}" in lines and "      quiesce" in lines
    assert all("{" not in ln for ln in lines + V.drain_lines(LAB, "drain_remove", PLAN, "DC1-POD01-S1"))
    assert all(LAB["drain_marker"] in ln for ln in lines if "LAB-DRAIN" in ln)


# ---------------------------------------------------------------- locate

def flow_pcap(n=3, a=None, b=None):
    a, b = a or PLAN["host_a"]["ip"], b or PLAN["host_b"]["ip"]
    inner = TF.eth("00:1c:73:b1:00:05", "00:1c:73:a1:00:05", TF.ipv4(a, b, 63, 1, TF.icmp()))
    fr = TF.eth(TF.SPINE_MAC, TF.L1_PHY, TF.ipv4(PLAN["leaf_a_vtep"], "10.64.191.5", 64, 17,
                                                 TF.vxlan(50001, inner, PLAN["udp_port"])))
    return TF.pcap([fr] * n)


def test_locate_counts_only_the_flow():
    hits = V.locate_hits({"eth49": TF.pcap([]), "eth50": flow_pcap(3), "eth51": flow_pcap(2, b="10.9.9.9")},
                         PLAN["host_a"]["ip"], PLAN["host_b"]["ip"], PLAN["udp_port"])
    assert hits == {"eth49": 0, "eth50": 3, "eth51": 0}


def test_pick_the_link_that_carries_the_flow():
    ups = V.candidates(PLAN, "DC1-POD01-L1", "pod_spine")
    eth = {ln["peer"]: ln["eth"] for ln in ups}
    assert V.pick({eth["DC1-POD01-S3"]: 4, eth["DC1-POD01-S1"]: 1}, ups) == "DC1-POD01-S3"
    assert V.pick({}, ups) is None and V.pick({eth["DC1-POD01-S2"]: 0}, ups) is None


# ---------------------------------------------------------------- drain

def route(vias):
    return {"routeType": "eBGP", "vias": [{"nexthopAddr": "fe80::1", "interface": i} for i in vias]}


def rib(**pfx):
    return {"vrfs": {"default": {"routes": {p.replace("_", "."): r for p, r in pfx.items()}}}}


def test_drain_targets_leaf_a_avoids_its_link_to_the_victim():
    t = V.drain_targets(PLAN, "DC1-POD01-S1")
    assert t["DC1-POD01-L1"]["avoid"] == ["Ethernet49/1"]
    assert t["DC1-POD01-L1"]["vteps"] == sorted(PLAN["vtep_dev"])
    assert all(v["vteps"] == [PLAN["leaf_a_vtep"]] for d, v in t.items() if d != "DC1-POD01-L1")


def test_drain_targets_other_pod_avoids_the_victim_plane():
    p = copy.deepcopy(PLAN)          # pod B spine DC1-POD02-S1 on the victim's super-spines, pod B leaf on it
    p["role"]["DC1-POD02-S1"], p["pod"]["DC1-POD02-S1"] = "pod_spine", "DC1-POD02"
    p["links"]["DC1-POD02-S1"] = [{"iface": "Ethernet49/1", "eth": "eth49", "peer": "DC1-SS1A", "peer_iface": "x", "peer_eth": "e"}]
    p["links"]["DC1-POD02-L1"].append({"iface": "Ethernet49/1", "eth": "eth49", "peer": "DC1-POD02-S1",
                                      "peer_iface": "Ethernet1/1", "peer_eth": "eth1"})
    t = V.drain_targets(p, "DC1-POD01-S1")
    assert t["DC1-POD02-L1"]["avoid"] == ["Ethernet49/1"]
    p["links"]["DC1-POD02-S1"][0]["peer"] = "DC1-SS2A"          # another plane: nothing to avoid
    assert V.drain_targets(p, "DC1-POD01-S1")["DC1-POD02-L1"]["avoid"] == []


def test_drain_state_needs_every_vtep_off_the_victim():
    tg = {"DC1-POD01-L1": {"avoid": ["Ethernet49/1"], "vteps": ["10.64.191.5"]}}
    ok, bad = V.drain_state({"DC1-POD01-L1": rib(**{"10_64_191_5/32": route(["Ethernet50/1", "Ethernet51/1"])})}, tg)
    assert ok and bad == []
    ok, bad = V.drain_state({"DC1-POD01-L1": rib(**{"10_64_191_5/32": route(["Et49/1", "Ethernet50/1"])})}, tg)
    assert not ok and "Ethernet49/1" in bad[0]
    assert not V.drain_state({"DC1-POD01-L1": rib(**{"10_64_191_5/32": route([])})}, tg)[0]
    assert not V.drain_state({"DC1-POD01-L1": rib(**{"10_0_0_0/8": route(["Ethernet49/1"])})}, tg)[0]
    assert not V.drain_state({}, tg)[0] and not V.drain_state({}, {})[0]


def test_lpm_prefers_the_longest_prefix():
    doc = rib(**{"10_64_191_0/24": route(["Ethernet49/1"]), "10_64_191_5/32": route(["Ethernet50/1"])})
    assert V.lpm(doc, "10.64.191.5")[0] == "10.64.191.5/32" and V.lpm(doc, "10.64.191.9")[0] == "10.64.191.0/24"
    assert V.lpm(doc, "192.0.2.1") is None
    with pytest.raises(ValueError):
        V.lpm({}, "10.0.0.1")


def test_drain_state_on_the_recorded_route_reply():
    doc = TF.json.loads((ROOT / "tests/fixtures/checks/real/DC1-POD01-L1/routes.json").read_text())
    tg = {"L": {"avoid": ["Ethernet49/1"], "vteps": ["10.64.126.1"]}}
    assert not V.drain_state({"L": doc}, tg)[0]                       # recorded: via Ethernet49/1
    tg["L"]["avoid"] = ["Ethernet50/1"]
    assert V.drain_state({"L": doc}, tg)[0]


# ---------------------------------------------------------------- loss meter

def meter_rec(seqs, sent, iv=0.1, first=1, stats=True):
    m = M.Meter(["docker", "exec", "h"], "10.0.0.2", iv, clock=lambda: 0.0)
    for s in seqs:
        m.feed(f"64 bytes from 10.0.0.2: icmp_seq={s} ttl=61 time=0.5 ms" if first else
               f"64 bytes from 10.0.0.2: seq={s} ttl=61 time=0.5 ms", t=s * iv)
    if stats:
        m.feed(f"{sent} packets transmitted, {len(seqs)} received, x% packet loss")
    return {"replies": m.replies, "transmitted": m.transmitted, "t_start": 0.0, "interval": iv, "first_seq": m.first_seq}


def test_meter_no_loss():
    s = M.summarize(meter_rec(range(1, 101), 100), 5.0, 5)
    assert s["ok"] and s["missing"] == 0 and s["loss_ms"] == 0 and s["resumed"] and s["baseline_missing"] == 0


def test_meter_loss_counts_missing_seqs():
    seqs = [x for x in range(1, 201) if not 60 <= x < 67]
    s = M.summarize(meter_rec(seqs, 200), 5.9, 5)
    assert s["missing"] == 7 and s["loss_ms"] == 700 and s["resumed"] and s["baseline_received"] > 0


def test_meter_last_in_flight_not_counted():
    s = M.summarize(meter_rec(range(1, 100), 100), 5.0, 5)
    assert s["missing"] == 0 and s["unanswered_at_end"] == 1 and s["resumed"]


def test_meter_not_resumed_when_the_tail_is_lost():
    s = M.summarize(meter_rec(range(1, 81), 200), 5.0, 5)
    assert not s["resumed"] and s["loss_ms"] == 11900


def test_meter_busybox_numbers_from_zero():
    s = M.summarize(meter_rec(range(0, 100), 100, first=0), 5.0, 5)
    assert s["missing"] == 0 and s["received"] == 100
    s = M.summarize(meter_rec(range(1, 100), 100, first=0), 5.0, 5)     # BusyBox seq 0 lost, none in flight
    assert s["missing"] == 1 and s["unanswered_at_end"] == 0


def test_meter_without_statistics_is_not_ok():
    s = M.summarize(meter_rec(range(1, 50), 0, stats=False), 1.0, 5)
    assert not s["ok"] and "statistics" in s["why"]


def test_meter_dup_replies_ignored():
    m = M.Meter(["x"], "y", 0.1, clock=lambda: 0.0)
    m.feed("64 bytes from y: icmp_seq=3 ttl=61 time=1 ms (DUP!)")
    assert m.replies == []


def test_meter_stop_sends_sigint_inside_the_container():
    m = M.Meter(["docker", "exec", "clab-fullab-H"], "10.0.0.2", 0.1)
    assert m.argv == ["docker", "exec", "clab-fullab-H", "ping", "-i", "0.1", "10.0.0.2"]
    assert m.kill_argv[:5] == ["docker", "exec", "clab-fullab-H", "pkill", "-INT"]


# ---------------------------------------------------------------- verdict

def onboot_rec():
    """The victim's on-boot maintenance ended after the restore (on-boot record; tests/test_onboot_undrain.py)."""
    return {"ok": True, "active_s": 6.0,
            "before": {"state": "onboot", "unit_state": "underMaintenance", "exit_time": 1793585549.7681527,
                       "exit_utc": "2026-11-02T02:12:29Z", "profile": "FABRIC-BOOT"},   # undrain-boot1 capture
            "after": {"state": "off", "unit_state": "active", "exit_time": None, "exit_utc": None,
                      "profile": "Default"},   # exit-after-c capture, after try C (default unit profile removed)
            "meter": {"ok": True, "loss_ms": 0, "missing": 0, "transmitted": 400, "longest_gap_ms": 100,
                      "resumed": True}}


def good_ev(rid, loss=300, restored=True):
    v = {"FAIL-1": "DC1-POD01-S2", "FAIL-2": "DC1-POD01-S2", "FAIL-3": "DC1-SS2A"}[rid]
    ev = {"pre": {"ok": True, "s": 1, "bad": []}, "warm": {"ok": True, "tries": 1, "s": 1.0}, "victim": v, "locate": {},
          "meter": {"ok": True, "baseline_received": 50, "baseline_missing": 0, "loss_ms": loss, "missing": loss // 100,
                    "transmitted": 600, "interval_ms": 100, "longest_gap_ms": loss, "resumed": True, "unanswered_at_end": 0},
          "stopped": {"rc": 0}, "restore": {"ok": restored, "reconverge_s": 200, "bad": [], "meter": {
              "ok": True, "loss_ms": 0, "missing": 0, "transmitted": 2000, "longest_gap_ms": 100, "resumed": True},
              "convergence": conv_rec(), "onboot": onboot_rec()}}
    if rid == "FAIL-2":
        ev["drain"] = {"ok": True, "s": 20, "bad": [], "left": []}
        ev["meter"]["loss_ms"] = ev["meter"]["missing"] = 0
    return ev


def res(rid, ev, plan=PLAN):
    lines, ok = V.verdict(plan, {rid: ev})
    return ok, lines


@pytest.mark.parametrize("rid", V.ROWS)
def test_good_rows_pass(rid):
    ok, lines = res(rid, good_ev(rid))
    assert ok and f"RESULT {rid}: PASS" in lines and not any(ln.startswith("CAUSE") for ln in lines)


def test_loss_over_the_limit_fails_with_cause():
    ok, lines = res("FAIL-1", good_ev("FAIL-1", loss=1100))
    assert not ok and any(ln.startswith("CAUSE FAIL-1: FAIL-1 measured loss <= 1000 ms") for ln in lines)
    assert lines.index(next(ln for ln in lines if ln.startswith("CAUSE"))) < lines.index("RESULT FAIL-1: FAIL")


def test_drain_needs_zero_loss():
    ev = good_ev("FAIL-2")
    ev["meter"]["loss_ms"] = 100
    assert not res("FAIL-2", ev)[0]


def test_drain_not_drained_fails_and_no_stop():
    ev = good_ev("FAIL-2")
    ev["drain"] = {"ok": False, "s": 180, "bad": ["DC1-POD01-L1 10.64.191.5: via ['Ethernet50/1']"]}
    del ev["meter"], ev["stopped"], ev["restore"]
    ok, lines = res("FAIL-2", ev)
    assert not ok and any("CAUSE FAIL-2: FAIL-2 drained before the stop" in ln for ln in lines)


def test_drain_line_left_fails():
    ev = good_ev("FAIL-2")
    ev["drain"]["left"] = ["route-map LAB-DRAIN permit 10"]
    assert not res("FAIL-2", ev)[0]


def test_missing_limit_fails_the_row():
    p = copy.deepcopy(PLAN)
    p["limits"]["FAIL-3"]["ms"] = None
    ok, lines = res("FAIL-3", {"skipped": "no failover_max_loss_ms in the design JSON: row not run"}, p)
    assert not ok and any("CAUSE FAIL-3" in ln and "failover_max_loss_ms" in ln for ln in lines)


def test_victim_must_have_the_row_role():
    ev = good_ev("FAIL-3")
    ev["victim"] = "DC1-POD01-S2"                 # a pod spine is not a super-spine
    assert not res("FAIL-3", ev)[0]
    ev["victim"] = None
    assert not res("FAIL-3", ev)[0]


def test_traffic_must_resume():
    ev = good_ev("FAIL-3")
    ev["meter"]["resumed"] = False
    ok, lines = res("FAIL-3", ev)
    assert not ok and any("cross-pod traffic resumed" in ln for ln in lines if ln.startswith("CAUSE"))


def test_failed_restore_fails_the_row():
    ok, lines = res("FAIL-1", good_ev("FAIL-1", restored=False))
    assert not ok and any(ln.startswith("CAUSE FAIL-1: FAIL-1 restore") for ln in lines)


def test_unclean_baseline_fails():
    ev = good_ev("FAIL-1")
    ev["meter"]["baseline_missing"] = 2
    assert not res("FAIL-1", ev)[0]


def test_fabric_not_established_before_fails():
    ev = good_ev("FAIL-1")
    ev["pre"] = {"ok": False, "s": 300, "bad": ["X:bgp-underlay:Ethernet1/1"]}
    assert not res("FAIL-1", ev)[0]


def test_reconvergence_is_reported_not_judged():
    ok, lines = res("FAIL-1", good_ev("FAIL-1"))
    rec = [ln for ln in lines if "reconvergence and restore loss" in ln]
    assert ok and len(rec) == 1 and rec[0].startswith("SUMMARY: RECORD") and "200 s" in rec[0]


def test_run_error_fails():
    ev = good_ev("FAIL-1")
    ev["error"] = "TransportTimeout: x"
    assert not res("FAIL-1", ev)[0]


# ---------------------------------------------------------------- restore --node (monitoring test)

NODE = "DC1-POD01-L1"
LINKS = V.node_links(GB.DOC, NODE)
ALL_ENDS = {(NODE, ln["eth"]) for ln in LINKS} | {(ln["peer"], ln["peer_eth"]) for ln in LINKS}


def test_link_actions_all_present_keeps():
    act = V.link_actions(LINKS, NODE, ALL_ENDS)
    assert len(act["keep"]) == len(LINKS) and not act["create"] and not act["delete"] and not act["bounce"]


def test_link_actions_after_docker_start_creates_every_link():
    act = V.link_actions(LINKS, NODE, set())
    assert len(act["create"]) == len(LINKS) and act["bounce"] and not act["delete"]


def test_link_actions_deletes_a_stale_single_end():
    ln = LINKS[0]
    act = V.link_actions(LINKS, NODE, ALL_ENDS - {(NODE, ln["eth"])})
    assert act["create"] == [ln] and act["delete"] == [(ln["peer"], ln["peer_eth"])]


def test_node_checks_own_and_peer_sessions():
    from lab.fullab import bringup as U
    present, _ = U.fabric_checks(GB.CFG, GB.DOC)
    got = V.node_checks(V.with_link_peer(present, GB.DOC), GB.CFG, NODE)
    ids = {c["id"] for c in got}
    assert f"{NODE}:bgp-underlay:Ethernet49/1" in ids                         # its own
    assert any(c["node"] == "DC1-POD01-S1" and c["type"] == "bgp-underlay" for c in got)   # spine side of its link
    assert any(c["node"].startswith("DC1-POD01-S") and c["type"] == "bgp-overlay" for c in got)  # overlay towards it
    assert not any(c["node"] == "DC1-POD01-S1" and c.get("link_peer") not in (NODE, None) for c in got)
    assert not any(c["node"] == "DC1-POD02-L1" for c in got)


class FakeLab:
    """docker / containerlab / Cli for restore_node: containers with interface sets."""

    def __init__(self, running: dict[str, bool], ifs: dict[str, set], veth_rc=0, ready=True, fabric_ok=True):
        self.running, self.ifs, self.veth_rc, self.ready, self.fabric_ok = running, ifs, veth_rc, ready, fabric_ok
        self.calls = []

    def sh(self, argv, timeout):
        self.calls.append(argv)
        n = argv[-1][len("clab-fullab-"):] if argv[:2] in (["docker", "start"], ["docker", "stop"]) else None
        if argv[:2] == ["docker", "start"]:
            self.running[n] = True
        elif argv[:2] == ["docker", "stop"]:
            self.running[n] = False
            self.ifs[n] = set()                      # its veth ends go with the netns
        elif argv[:4] == ["containerlab", "tools", "veth", "create"]:
            if self.veth_rc:
                return {"argv": " ".join(argv), "rc": self.veth_rc, "err": "x"}
            for e in (argv[5], argv[7]):
                c, eth = e.split(":")
                self.ifs.setdefault(c[len("clab-fullab-"):], set()).add(eth)
        return {"argv": " ".join(argv), "rc": 0, "err": ""}


@pytest.fixture
def fake(monkeypatch, tmp_path):
    from lab.fullab import bringup as U

    def make(**kw):
        peers = {ln["peer"] for ln in LINKS}
        lab = FakeLab({NODE: False, **{p: True for p in peers}},
                      {NODE: set(), **{p: {ln["peer_eth"] for ln in LINKS if ln["peer"] == p} for p in peers}}, **kw)
        lab.ifs = {k: set(v) for k, v in lab.ifs.items()}

        class Dk:
            def __init__(self, *a):
                pass

            def sh(self, node, script, timeout=120, check=True):
                lab.calls.append(["sh", node, script])
                if script == "ls /sys/class/net":
                    return " ".join(sorted(lab.ifs.get(node, set())) + ["lo", "eth0"])
                m = __import__("re").match(r"ip link del (\S+)", script)
                if m:
                    lab.ifs[node].discard(m.group(1))
                return ""
        monkeypatch.setattr(V, "_sh", lab.sh)
        monkeypatch.setattr(V, "_running", lambda c: lab.running.get(c[len("clab-fullab-"):], False))
        monkeypatch.setattr(V.F, "Docker", Dk)
        monkeypatch.setattr(U, "ready_all", lambda sub, bl: {NODE: {"ready": lab.ready}})
        monkeypatch.setattr(U, "flags_all", lambda sub, bl, cfg, out: lab.calls.append(["flags", sorted(
            n["name"] for n in sub["nodes"])]) or {NODE: {}})
        monkeypatch.setattr(V, "repair_links", lambda *a, **k: lab.calls.append(["links"]) or
                            {"ok": True, "dead": [], "tried": []})
        monkeypatch.setattr(U, "_cli", lambda topo, bl, raw=None: None)
        monkeypatch.setattr(V, "_fabric", lambda plan, topo, cfg, to, only=None: lab.calls.append(["fabric", only]) or
                            {"ok": lab.fabric_ok, "s": 1, "bad": [] if lab.fabric_ok else ["x"], "sessions": 12})
        return lab
    return make


def test_restore_node_stopped_node_gets_every_link(fake, tmp_path):
    lab = fake()
    for ln in LINKS:                                   # docker stop left the peer ends dangling? no: peer ends gone too
        lab.ifs[ln["peer"]].discard(ln["peer_eth"])
    r = V.restore_node(GB.DOC, GB.CFG, NODE, tmp_path)
    veths = [c for c in lab.calls if c[:4] == ["containerlab", "tools", "veth", "create"]]
    assert r["ok"] and r["created"] == len(LINKS) == len(veths)
    assert ["docker", "start", f"clab-fullab-{NODE}"] in lab.calls
    assert ["flags", [NODE]] in lab.calls and ["fabric", [NODE]] in lab.calls
    assert lab.calls.index(["flags", [NODE]]) < lab.calls.index(["links"]) < lab.calls.index(["fabric", [NODE]])
    assert lab.calls.index(["docker", "start", f"clab-fullab-{NODE}"]) < lab.calls.index(veths[0])


def test_restore_node_running_with_links_down_is_bounced(fake, tmp_path):
    lab = fake()                                       # MON-5 state: docker start done, no fabric links
    lab.running[NODE] = True
    r = V.restore_node(GB.DOC, GB.CFG, NODE, tmp_path)
    stop = ["docker", "stop", "-t", "10", f"clab-fullab-{NODE}"]
    assert r["ok"] and stop in lab.calls and r["before"] == {"running": True, "missing_links": len(LINKS)}
    assert r["created"] == len(LINKS)


def test_restore_node_deletes_stale_peer_ends(fake, tmp_path):
    fake()                                             # peers still hold their ends (stopped node lost its own)
    r = V.restore_node(GB.DOC, GB.CFG, NODE, tmp_path)
    assert r["ok"] and len(r["deleted"]) == len(LINKS)


def test_restore_node_healthy_node_untouched(fake, tmp_path):
    lab = fake()
    lab.running[NODE] = True
    lab.ifs[NODE] = {ln["eth"] for ln in LINKS}
    r = V.restore_node(GB.DOC, GB.CFG, NODE, tmp_path)
    assert r["ok"] and r["created"] == 0 and not any(c[:2] in (["docker", "stop"], ["docker", "start"]) for c in lab.calls)


@pytest.mark.parametrize("kw,why", [({"veth_rc": 1}, "veth create failed"), ({"ready": False}, "Cli not ready"),
                                    ({"fabric_ok": False}, "fabric not Established")])
def test_restore_node_failures_fail(fake, tmp_path, kw, why):
    fake()
    assert V.restore_node(GB.DOC, GB.CFG, NODE, tmp_path)["ok"]
    fake(**kw)
    r = V.restore_node(GB.DOC, GB.CFG, NODE, tmp_path)
    assert not r["ok"] and why in r["error"]


def test_restore_node_probes_must_come_back(fake, tmp_path, monkeypatch):
    from lab.fullab import bringup as U
    fake()
    bl = U.load_lab()
    monkeypatch.setattr(U, "load_lab", lambda: {**bl, "fabric_timeout_s": 0, "fabric_poll_s": 0})
    r = V.restore_node(GB.DOC, GB.CFG, NODE, tmp_path, probes=lambda: (False, "eapi=0"))
    assert not r["ok"] and "probes not back" in r["error"]
    fake()
    assert V.restore_node(GB.DOC, GB.CFG, NODE, tmp_path, probes=lambda: (True, "3/3"))["ok"]


def test_restore_cli_unknown_node_fails(tmp_path, capsys):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    for d in ("DC1-POD01-L1", "DC1-POD01-S1"):
        (cfg / f"{d}.cfg").write_text(GB.CFG[d])
    topo = tmp_path / "t.json"
    topo.write_text(TF.json.dumps(GB.DOC))
    rc = V.main(["restore", "--node", "NOPE", "--configs-dir", str(cfg), "--topology", str(topo), "--out", str(tmp_path / "o")])
    out = capsys.readouterr().out
    assert rc == 1 and "CAUSE restore:" in out and out.strip().endswith("RESULT restore: FAIL")
    assert out.index("CAUSE") < out.index("RESULT restore")


def test_mon5_uses_the_restore_not_a_bare_docker_start():
    import inspect
    from lab.fullab import monitoring_rows as R
    src = inspect.getsource(R.main)
    assert "restore_node(" in src and '["docker", "start"' not in src


# ---------------------------------------------------------------- dataplane over recreated links (root cause found in the lab)

ETBA_STALE = ("2026-11-01 03:41:01.332351  1259 EthDevPam            2 sendmsg failed for eth8 with errno 6 (No such "
              "device or address). sd 35\n2026-11-01 03:41:01.332380  1259 EthDevPam            2 ifIndex not set. "
              "perIntfSocket true\n")   # recorded on DC2-POD01-S1
PING_OK = "PING 10.96.126.1 (10.96.126.1) from 10.96.126.12 : 72(100) bytes of data.\n80 bytes from 10.96.126.1: icmp_seq=1 ttl=65 time=1 ms\n\n--- 10.96.126.1 ping statistics ---\n3 packets transmitted, 3 received, 0% packet loss, time 2ms\n"
PING_DEAD = "PING 10.96.126.1 (10.96.126.1) from 10.96.126.12 : 72(100) bytes of data.\n\n--- 10.96.126.1 ping statistics ---\n3 packets transmitted, 0 received, 100% packet loss, time 21ms\n"   # recorded in the lab


def test_stale_ends_from_the_recorded_etba_log():
    assert V.stale_ends(ETBA_STALE, {"eth8"}) == {"eth8"}
    assert V.stale_ends(ETBA_STALE, {"eth7"}) == set()
    assert V.stale_ends("2026 EthDevPam 2 sendmsg ok for eth8\n", {"eth8"}) == set()


def test_link_ok_on_recorded_pings():
    assert V.link_ok(PING_OK) and not V.link_ok(PING_DEAD) and not V.link_ok("")
    assert not V.link_ok(PING_OK.replace("3 received", "1 received"))


def test_link_probe_from_loopback0_to_the_peer_loopback0():
    from lab.checks.intent import parse_config
    s1 = parse_config(GB.CFG["DC1-POD01-S1"])["loopbacks"]["Loopback0"]
    assert V.link_probe_cmd(GB.CFG, NODE, "DC1-POD01-S1") == f"ping {s1} source Loopback0 repeat 3 timeout 1"
    assert V.link_probe_cmd(GB.CFG, NODE, "NOPE") is None


def test_repair_plan_stale_socket_goes_to_etba_first():
    assert V.repair_plan({"S1": [], "S2": []}, {"S1": {"eth8"}, "S2": set()}) == \
        [("S1", "etba"), ("S2", "bounce"), ("S2", "etba")]
    assert V.repair_plan({}, {"S1": {"eth8"}}) == []


class ProbeLab:
    """Cli ping results per peer (list consumed per probe; last repeats) and an Etba restart that heals."""

    def __init__(self, results: dict[str, list[bool]], stale=(), heal_on="etba"):
        self.results, self.stale, self.heal_on, self.calls, self.pid = results, set(stale), heal_on, [], {}

    def run(self, node, cmds, fmt="json"):
        self.calls.append(("cli", node, cmds))
        if cmds and cmds[0].startswith("ping "):
            peer = next(p for p in self.results if V.link_probe_cmd(GB.CFG, NODE, p) == cmds[0])
            r = self.results[peer]
            ok = r.pop(0) if len(r) > 1 else r[0]
            return [{"output": PING_OK if ok else PING_DEAD}]
        if cmds[0] == "configure" and self.heal_on == "bounce":
            self.results[node] = [True]
        return [{}]

    def sh(self, node, script, timeout=120, check=True):
        self.calls.append(("sh", node, script))
        if "Etba-" in script:      # the recorded line, for this peer's end of the link
            eth = next(ln["peer_eth"] for ln in LINKS if ln["peer"] == node)
            return ETBA_STALE.replace("eth8", eth) if node in self.stale else ""
        if script == "pgrep -x Etba":
            return str(self.pid.get(node, 100))
        if script == "pkill -x Etba":
            self.pid[node] = self.pid.get(node, 100) + 1
            if self.heal_on == "etba":
                self.results[node] = [True]
        return ""


BL = {"fabric_poll_s": 0, "cli_up_timeout_s": 5, "link_probe_wait_s": 3}
PEERS = sorted({ln["peer"] for ln in LINKS if ln["peer"] in GB.CFG})


def clock():
    t = [0.0]
    return (lambda: t[0]), (lambda s: t.__setitem__(0, t[0] + max(s, 1)))


def test_repair_links_all_up_touches_nothing():
    lab = ProbeLab({p: [True] for p in PEERS})
    now, sleep = clock()
    r = V.repair_links(lab, lab, GB.DOC, GB.CFG, NODE, LINKS, BL, sleep=sleep, now=now)
    assert r["ok"] and r["tried"] == [] and not any(c[0] == "sh" for c in lab.calls)


def test_repair_links_stale_peer_gets_an_etba_restart():
    bad = PEERS[0]
    lab = ProbeLab({p: [p != bad] for p in PEERS}, stale={bad})
    now, sleep = clock()
    r = V.repair_links(lab, lab, GB.DOC, GB.CFG, NODE, LINKS, BL, sleep=sleep, now=now)
    assert r["ok"] and r["tried"] == [(bad, "etba")] and r["stale"] == {bad: [next(
        ln["peer_eth"] for ln in LINKS if ln["peer"] == bad)]}
    assert ("sh", bad, "pkill -x Etba") in lab.calls
    assert not any(c[1] != bad and c[2] == "pkill -x Etba" for c in lab.calls if c[0] == "sh")


def test_repair_links_waits_for_a_slow_link_without_repair():
    bad = PEERS[0]
    lab = ProbeLab({p: ([False, True] if p == bad else [True]) for p in PEERS})
    now, sleep = clock()
    r = V.repair_links(lab, lab, GB.DOC, GB.CFG, NODE, LINKS, BL, sleep=sleep, now=now)
    assert r["ok"] and r["tried"] == []


def test_repair_links_bounce_then_etba_without_the_log_signature():
    bad = PEERS[0]
    lab = ProbeLab({p: [p != bad] for p in PEERS}, heal_on="bounce")
    now, sleep = clock()
    r = V.repair_links(lab, lab, GB.DOC, GB.CFG, NODE, LINKS, BL, sleep=sleep, now=now)
    assert r["ok"] and r["tried"] == [(bad, "bounce")]
    cfg = next(c for c in lab.calls if c[0] == "cli" and c[1] == bad and c[2][0] == "configure")
    assert "   shutdown" in cfg[2] and "   no shutdown" in cfg[2] and cfg[2][-1] == "end"


def test_repair_links_still_dead_fails():
    bad = PEERS[0]
    lab = ProbeLab({p: [p != bad] for p in PEERS}, stale={bad}, heal_on="never")
    now, sleep = clock()
    r = V.repair_links(lab, lab, GB.DOC, GB.CFG, NODE, LINKS, BL, sleep=sleep, now=now)
    assert not r["ok"] and r["dead"] == [bad] and r["tried"] == [(bad, "etba")]


def test_restore_node_fails_when_the_dataplane_is_dead(fake, tmp_path, monkeypatch):
    fake()
    monkeypatch.setattr(V, "repair_links", lambda *a, **k: {"ok": False, "dead": ["DC1-POD01-S1"], "tried": [("DC1-POD01-S1", "etba")]})
    r = V.restore_node(GB.DOC, GB.CFG, NODE, tmp_path)
    assert not r["ok"] and "dataplane over the recreated links not back" in r["error"]


def test_restore_node_waits_for_the_repaired_peers_sessions_too(fake, tmp_path, monkeypatch):
    lab = fake()
    monkeypatch.setattr(V, "repair_links", lambda *a, **k: {"ok": True, "dead": [], "tried": [("DC1-POD01-S1", "etba")]})
    assert V.restore_node(GB.DOC, GB.CFG, NODE, tmp_path)["ok"]
    assert ["fabric", [NODE, "DC1-POD01-S1"]] in lab.calls


def test_node_checks_for_several_nodes():
    from lab.fullab import bringup as U
    present, _ = U.fabric_checks(GB.CFG, GB.DOC)
    pl = V.with_link_peer(present, GB.DOC)
    both = {c["id"] for c in V.node_checks(pl, GB.CFG, [NODE, "DC1-POD01-S1"])}
    assert {c["id"] for c in V.node_checks(pl, GB.CFG, NODE)} < both
    assert any(c.startswith("DC1-SS1A:") for c in both)          # the spine's other sessions are checked as well


# ---------------------------------------------------------------- drain syntax, warm path

def test_drain_lines_follow_the_eos_maintenance_mode_tree():
    """Seen in the lab: `profile bgp X` under `unit System` is not a unit command (EOS fell back to the parent mode and entered the
    profile, so `quiesce` was "% Invalid input at line 9"). The profile attaches to System's built-in BGP group."""
    add = V.drain_lines(LAB, "drain_add", PLAN, "DC1-POD01-S1")
    u = add.index("   unit System")
    assert add[u + 1:] == ["      quiesce"]                                   # nothing but quiesce inside the unit
    g = add.index("group bgp AllBgpNeighborVrf-default")
    assert add[g + 1] == "   maintenance profile bgp LAB-DRAIN" and g < u
    assert add.index("   profile bgp LAB-DRAIN") < add.index("      initiator route-map LAB-DRAIN inout") < g
    rm = V.drain_lines(LAB, "drain_remove", PLAN, "DC1-POD01-S1")
    assert "   no maintenance profile bgp LAB-DRAIN" in rm and rm[:3] == ["maintenance", "   unit System", "      no quiesce"]
    assert rm[-3:] == ["no route-map LAB-DRAIN", "maintenance", "   no unit System"]   #


class PingDocker:
    def __init__(self, outs):
        self.outs, self.ran = list(outs), []

    def sh(self, node, script, timeout=120, check=True):
        self.ran.append((node, script))
        return self.outs.pop(0) if len(self.outs) > 1 else self.outs[0]


def _clk():
    t = [0.0]
    return (lambda: t[0]), (lambda s: t.__setitem__(0, t[0] + max(s, 1)))


def test_warm_path_until_a_whole_burst_is_answered():
    n = LAB["warm_pings"]
    dk = PingDocker([f"{n} packets transmitted, {n - 3} received", f"{n} packets transmitted, {n} received"])
    now, sleep = _clk()
    w = V.warm_path(dk, PLAN, LAB, now, sleep)
    assert w["ok"] and w["tries"] == 2
    assert all(x[0] == PLAN["host_a"]["name"] and PLAN["host_b"]["ip"] in x[1] for x in dk.ran)
    now, sleep = _clk()
    w = V.warm_path(PingDocker([f"{n} packets transmitted, 0 received"]), PLAN, dict(LAB, warm_timeout_s=3), now, sleep)
    assert not w["ok"] and "0 received" in w["last"]


def test_row_without_a_warm_path_fails_and_stops():
    ev = good_ev("FAIL-1")
    ev["warm"] = {"ok": False, "tries": 9, "s": 61, "last": "10 packets transmitted, 0 received"}
    ok, lines = res("FAIL-1", ev)
    assert not ok and any("CAUSE FAIL-1: FAIL-1 path host A -> host B warm before the meter" in ln for ln in lines)
    del ev["warm"]
    assert not res("FAIL-1", ev)[0]


# ---------------------------------------------------------------- restore window: BGP convergence + loss

import json as _json  # noqa: E402

CONV = _json.loads((ROOT / "tests/fixtures/fullab/failover/show_bgp_convergence_notinit.json").read_text())["reply"]


def conv_doc(state, est, total, pending=None, disabled=0):
    d = copy.deepcopy(CONV)
    s = d["vrfs"]["default"]["status"]
    s["convergenceState"] = state
    s["peers"].update(totalPeers=total, establishedPeers=est, disabledPeers=disabled,
                      pendingPeers=total - est if pending is None else pending)
    return d


def test_lab_yml_has_the_restore_window_keys():
    assert LAB["convergence_poll_s"] > 0 and LAB["convergence_grace_s"] >= 0
    assert LAB["restore_limit_key"] == "failover_max_loss_ms"            # restore window limit
    assert LAB["convergence_states"]["converged"] and "notInitialized" not in LAB["convergence_states"]["converged"]
    assert LAB["convergence_cmd"] == "show bgp convergence"


def test_plan_carries_restore_limit_and_convergence_time():
    assert PLAN["limits"]["restore"] == {"key": "failover_max_loss_ms", "ms": 1000}
    assert PLAN["convergence_time_s"] == 300
    assert PLAN0["convergence_time_s"] is None                          # not in the design JSON: no default


def test_conv_status_reads_the_recorded_ceos_reply():
    s = V.conv_status(CONV)
    assert s == {"state": "notInitialized", "established": 0, "total": 1, "pending": 1, "disabled": 0,
                 "timer": False, "timeout_s": 300.0, "slow_peer_s": 90.0, "outstanding_eors": 0, "outstanding_keepalives": 0,
                 "af_wait": {"v4u": True}, "not_converged": {"192.0.2.2": "idle"}}


def test_conv_status_refuses_a_reply_without_the_status_block():
    for bad in ({}, {"vrfs": {}}, {"vrfs": {"default": {"config": {}}}}, {"vrfs": {"default": {"status": {"peers": {}}}}}):
        with pytest.raises(ValueError):
            V.conv_status(bad)


def samples(*xs):
    return [{"t": t, **V.conv_status(conv_doc(*a))} if a else {"t": t, "error": "TransportError: down"} for t, *a in xs]


def test_conv_summary_converged_and_all_established():
    sm = V.conv_summary(samples((5,), (40, "notInitialized", 0, 16), (60, "pending", 10, 16), (95, "pending", 16, 16),
                                (120, "converged", 16, 16)), LAB)
    assert sm["outcome"] == "converged" and sm["end_s"] == 120 and sm["all_established_s"] == 95
    assert [x["state"] for x in sm["transitions"]] == ["notInitialized", "pending", "converged"]
    assert sm["read_errors"] == 1 and sm["samples"] == 4 and sm["af_wait"] == {"v4u": True}


def test_conv_summary_timer_expired_and_never_all_established():
    st = LAB["convergence_states"]["timer_expired"][0]
    sm = V.conv_summary(samples((40, "pending", 3, 16), (340, st, 15, 16)), LAB)
    assert sm["outcome"] == "timer expired" and sm["end_s"] == 340 and sm["all_established_s"] is None


def test_conv_summary_unknown_state_is_not_converged():
    sm = V.conv_summary(samples((40, "somethingNew", 16, 16)), LAB)
    assert sm["outcome"] == "not converged (last state somethingNew)" and sm["end_s"] is None
    assert V.conv_summary([], LAB)["outcome"] == "no reading" and V.conv_summary(samples((1,)), LAB)["samples"] == 0


def test_conv_final():
    assert V.conv_final("converged", LAB) and V.conv_final(LAB["convergence_states"]["timer_expired"][0], LAB)
    assert not V.conv_final("pending", LAB) and not V.conv_final("notInitialized", LAB) and not V.conv_final(None, LAB)


def test_watch_polls_until_final_and_keeps_raw_replies():
    clock = {"t": 0.0}
    seq = [RuntimeError("down"), conv_doc("notInitialized", 0, 2), conv_doc("pending", 2, 2), conv_doc("pending", 2, 2),
           conv_doc("converged", 2, 2), conv_doc("converged", 2, 2)]

    def read():
        x = seq.pop(0)
        if isinstance(x, Exception):
            raise x
        return x
    w = V.ConvergenceWatch(read, LAB["convergence_poll_s"], LAB, now=lambda: clock["t"],
                           sleep=lambda s: clock.__setitem__("t", clock["t"] + s))
    w.restored.set()
    rec = w.run(bound_s=10_000)
    assert rec["summary"]["outcome"] == "converged" and len(seq) == 1
    assert [r["state"] for r in rec["raw"]] == ["notInitialized", "pending", "converged"]      # first + each change
    assert rec["raw"][0]["reply"] == conv_doc("notInitialized", 0, 2)


def test_watch_bounded_after_the_restore():
    clock = {"t": 0.0}
    n = {"reads": 0}

    def read():
        n["reads"] += 1
        return conv_doc("pending", 1, 2)
    w = V.ConvergenceWatch(read, 5, LAB, now=lambda: clock["t"], sleep=lambda s: clock.__setitem__("t", clock["t"] + s))
    w.restored.set()
    rec = w.run(bound_s=30)
    assert rec["summary"]["outcome"].startswith("not converged") and clock["t"] <= 35 and n["reads"] >= 6


def test_watch_without_a_bound_stops_at_the_restore():
    w = V.ConvergenceWatch(lambda: conv_doc("pending", 1, 2), 5, LAB, now=lambda: 0.0, sleep=lambda s: None)
    w.restored.set()
    assert w.run(bound_s=None)["summary"]["samples"] == 1


def conv_rec(outcome="converged"):
    sm = V.conv_summary(samples((40, "pending", 2, 16), (100, "pending", 16, 16), (130, "converged", 16, 16)), LAB)
    if outcome != "converged":
        sm = V.conv_summary(samples((40, "pending", 2, 16), (340, LAB["convergence_states"]["timer_expired"][0], 16, 16)), LAB)
    return {"summary": sm, "raw": [], "text": "BGP convergence state : Converged"}


def good_restore_ev(rid, rloss=0, conv=True):
    ev = good_ev(rid)
    ev["restore"]["meter"] = {"ok": True, "loss_ms": rloss, "missing": rloss // 100, "transmitted": 3000,
                              "longest_gap_ms": rloss, "resumed": True}
    if not conv:
        del ev["restore"]["convergence"]
    return ev


PLAN_R = PLAN


@pytest.mark.parametrize("rid", V.ROWS)
def test_restore_window_good_rows_pass_and_record(rid):
    ok, lines = res(rid, good_restore_ev(rid), PLAN_R)
    assert ok, lines
    assert f"SUMMARY: PASS {rid} loss during the restore <= failover_max_loss_ms (1000 ms): 0 ms" in "\n".join(lines)
    rec = [ln for ln in lines if f"{rid} BGP convergence on the restarted" in ln]
    assert len(rec) == 1 and rec[0].startswith("SUMMARY: RECORD") and "converged at 130 s" in rec[0]
    assert "all sessions Established at 100 s" in rec[0]


def test_restore_window_loss_over_the_limit_fails():
    ok, lines = res("FAIL-1", good_restore_ev("FAIL-1", rloss=203_000), PLAN_R)       # lab: 203 s lost here
    assert not ok and any(ln.startswith("CAUSE FAIL-1: FAIL-1 loss during the restore <= failover_max_loss_ms")
                          for ln in lines)
    assert any("BGP convergence on the restarted" in ln and ln.startswith("SUMMARY: RECORD") for ln in lines)


@pytest.mark.parametrize("drop", ["meter", "ok", "loss"])
def test_restore_window_missing_meter_fails_closed(drop):
    ev = good_restore_ev("FAIL-3")
    if drop == "meter":
        del ev["restore"]["meter"]
    elif drop == "ok":
        ev["restore"]["meter"] = {"ok": False, "why": "no ping statistics line"}
    else:
        del ev["restore"]["meter"]["loss_ms"]
    ok, lines = res("FAIL-3", ev, PLAN_R)
    assert not ok and any("FAIL FAIL-3 loss during the restore" in ln for ln in lines)


def test_restore_window_missing_limit_fails_closed():
    ok, lines = res("FAIL-1", good_restore_ev("FAIL-1"), PLAN0)                # no bgp_convergence_time
    assert not ok and any("FAIL FAIL-1 bgp_convergence_time in the design JSON" in ln for ln in lines)
    p = copy.deepcopy(PLAN_R)
    p["limits"]["restore"]["ms"] = None
    ok, lines = res("FAIL-1", good_restore_ev("FAIL-1"), p)
    assert not ok and any("FAIL FAIL-1 restore loss limit failover_max_loss_ms" in ln for ln in lines)
    p = copy.deepcopy(PLAN_R)
    del p["limits"]["restore"]                                                  # plan.json of the old code
    assert not res("FAIL-1", good_restore_ev("FAIL-1"), p)[0]


def test_restore_window_missing_convergence_reading_fails_closed():
    ok, lines = res("FAIL-1", good_restore_ev("FAIL-1", conv=False), PLAN_R)
    assert not ok and any("FAIL FAIL-1 BGP convergence read from the restarted switch" in ln for ln in lines)
    ev = good_restore_ev("FAIL-1")
    ev["restore"]["convergence"] = {"summary": V.conv_summary(samples((5,), (10,)), LAB), "raw": []}
    assert not res("FAIL-1", ev, PLAN_R)[0]


def test_restore_window_timer_expired_is_recorded_not_judged():
    ev = good_restore_ev("FAIL-3")
    ev["restore"]["convergence"] = conv_rec("expired")
    ok, lines = res("FAIL-3", ev, PLAN_R)
    rec = next(ln for ln in lines if "BGP convergence on the restarted" in ln)
    assert ok and "timer expired at 340 s" in rec and "(bgp_convergence_time 300 s)" in rec


def test_raw_convergence_lines_for_the_run_log():
    rec = {"raw": [{"t": 40, "state": "notInitialized", "reply": CONV}], "text": "BGP convergence state : Not Initiated"}
    out = V.raw_lines("FAIL-1", "DC1-POD01-S2", rec)
    assert out[0].startswith("RAW FAIL-1 DC1-POD01-S2 show bgp convergence | json at 40 s: {\"vrfs\"")
    assert out[-1] == "RAW FAIL-1 DC1-POD01-S2 show bgp convergence (text): BGP convergence state : Not Initiated"


# ---------------------------------------------------------------- single-container check

class FakeT:
    """CliTransport stub for preproof: replies in order (an Exception item raises: the switch still booting)."""

    def __init__(self, replies, text="BGP convergence state : Converged"):
        self.replies, self.text, self.calls = list(replies), text, []

    def run(self, node, cmds, fmt="json"):
        self.calls.append((node, cmds, fmt))
        if fmt == "text":
            return [{"output": self.text}]
        x = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(x, Exception):
            raise x
        return [x]


def run_preproof(tmp_path, replies, design=None, rc=0):
    sh = []
    clock = {"t": 0.0}
    d = tmp_path / "design.json"
    d.write_text(_json.dumps(DESIGN if design is None else design))
    rec = V.preproof("fullabpp-ceos", d, tmp_path / "o", LAB, transport=FakeT(replies),
                     sh=lambda argv, to: sh.append(argv) or {"argv": " ".join(argv), "rc": rc, "err": ""},
                     now=lambda: clock["t"], sleep=lambda s: clock.__setitem__("t", clock["t"] + s))
    return rec, sh


def test_preproof_restarts_and_reads_convergence_with_the_row_poller(tmp_path):
    from lab.eos_transport import TransportError
    rec, sh = run_preproof(tmp_path, [TransportError("booting"), conv_doc("notInitialized", 0, 1),
                                      conv_doc("pending", 1, 1), conv_doc("converged", 1, 1)])
    assert sh == [["docker", "restart", "-t", str(LAB["stop_timeout_s"]), "fullabpp-ceos"]]
    lines = rec["lines"]
    assert "RESULT preproof: PASS" in lines
    assert any(ln.startswith("SUMMARY: RECORD preproof BGP convergence on fullabpp-ceos") and "converged at" in ln
               for ln in lines)
    assert sum(ln.startswith("RAW preproof fullabpp-ceos show bgp convergence | json") for ln in lines) == 3
    assert (tmp_path / "o" / "preproof.json").exists()


def test_preproof_fails_without_a_reading(tmp_path):
    from lab.eos_transport import TransportError
    rec, _ = run_preproof(tmp_path, [TransportError("never up")])
    assert "RESULT preproof: FAIL" in rec["lines"]
    assert any(ln.startswith("CAUSE preproof:") for ln in rec["lines"])


def test_preproof_bounded_by_the_design_timer(tmp_path):
    rec, _ = run_preproof(tmp_path, [conv_doc("notInitialized", 0, 1)])          # one idle neighbor: never final
    assert "RESULT preproof: PASS" in rec["lines"]                               # a state was read after the restart
    assert rec["convergence"]["summary"]["transitions"][-1]["t"] <= 300 + LAB["convergence_grace_s"]


def test_preproof_fails_on_restart_error_or_missing_timer(tmp_path):
    rec, _ = run_preproof(tmp_path, [conv_doc("converged", 1, 1)], rc=1)
    assert "RESULT preproof: FAIL" in rec["lines"]
    rec, _ = run_preproof(tmp_path, [conv_doc("converged", 1, 1)], design={"failover_max_loss_ms": 1000})
    assert "RESULT preproof: FAIL" in rec["lines"] and any("bgp_convergence_time" in ln for ln in rec["lines"])


def test_preproof_cli_needs_its_arguments(capsys):
    with pytest.raises(SystemExit):
        V.main(["preproof", "--out", "/tmp/x"])


def test_watch_with_a_missing_lab_key_gives_a_cause_not_a_dead_thread():
    """R7: a lab yml without convergence_states made the poller thread die (KeyError) and the row crash."""
    lab = {k: v for k, v in LAB.items() if k != "convergence_states"}
    w = V.ConvergenceWatch(lambda: conv_doc("pending", 1, 2), 5, lab, now=lambda: 0.0, sleep=lambda s: None)
    w.start(None)
    rec = w.finish(True, 5)
    assert rec["summary"]["outcome"] == "no reading" and "KeyError" in rec["error"] and "convergence_states" in rec["error"]
    ev = good_ev("FAIL-1")
    ev["restore"]["convergence"] = rec
    ok, lines = res("FAIL-1", ev)
    assert not ok and any(ln.startswith("CAUSE FAIL-1: FAIL-1 BGP convergence read from the restarted switch")
                          and "KeyError" in ln for ln in lines)


def test_preproof_with_a_missing_lab_key_fails_with_a_cause(tmp_path):
    lab = {k: v for k, v in LAB.items() if k != "convergence_states"}
    d = tmp_path / "design.json"
    d.write_text(_json.dumps(DESIGN))
    rec = V.preproof("c", d, tmp_path / "o", lab, transport=FakeT([conv_doc("converged", 1, 1)]),
                     sh=lambda argv, to: {"argv": " ".join(argv), "rc": 0, "err": ""}, now=lambda: 0.0,
                     sleep=lambda s: None)
    assert "RESULT preproof: FAIL" in rec["lines"] and any(ln.startswith("CAUSE preproof:") and "convergence_states"
                                                           in ln for ln in rec["lines"])
