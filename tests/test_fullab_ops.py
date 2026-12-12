"""Offline tests of lab/fullab/ops.py (lab OPS-1..OPS-4) against a fake EOS behind docker exec Cli.

The fake keeps a running config, configure sessions (load, diff, commit timer, confirm, abort) and rolls back an
unconfirmed session when its timer runs out on the shared fake clock, as EOS does (lab/day2/push.py flow)."""
import difflib
import json
from pathlib import Path

import pytest
import yaml

from lab.fullab import ops as O

LAB = O.load_lab()


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def norm(lines):
    return [ln.rstrip() for ln in lines if ln.strip() and not ln.strip().startswith("!") and ln.strip().lower() != "end"]


# `show maintenance | json` of an active cEOS 4.36.2F switch (raw, tests/fixtures/ceos-4.36.2F-maintenance-boot.txt
# [active]): no units; the Day-2 push guard reads it before loading
MAINT_ACTIVE = {"units": {}, "interfaces": {}, "vrfs": {}, "warnings": ["Maintenance Mode is disabled."]}


class FakeEOS:
    """One cEOS per node: running config + sessions; exec(container, argv, timeout) as docker exec Cli."""

    def __init__(self, configs: dict, clock: Clock, prefix="clab-fullab-"):
        self.run = {n: norm(c.splitlines()) for n, c in configs.items()}
        self.startup = {n: list(v) for n, v in self.run.items()}   # booted from its startup-config
        self.sess = {n: {} for n in configs}           # name -> {"lines", "state"}
        self.timer = {n: None for n in configs}        # (session, expiry, previous running)
        self.clock, self.prefix, self.scripts = clock, prefix, []
        self.link_up = {n: True for n in configs}
        self.reject_comments = True
        self.rejected = {"no aaa root"}
        self.unsupported = {"storm-control broadcast level pps 5000"}   # as cEOS 4.36.2F answered; line numbers ASSUMED from two lab runs

    def _expire(self, n):
        tm = self.timer[n]
        if tm and self.clock.now() >= tm[1]:
            self.run[n] = tm[2]
            self.sess[n].pop(tm[0], None)
            self.timer[n] = None

    def execf(self, container, argv, timeout):
        n = container[len(self.prefix):]
        script = argv[-1]
        self.scripts.append((n, script))
        self._expire(n)
        lines = script.split("\n")
        first = lines[0].strip()
        if first.startswith("configure") and self.reject_comments:
            k = 0
            for ln in lines:
                if ln.strip().startswith("!"):
                    continue                            # ASSUMED: Cli does not count comment lines (two lab runs: both 'line 3')
                k += 1
                if ln.strip() in self.rejected:
                    return 0, f"% Invalid input at line {k}", ""
        if first == "show configuration sessions | json":
            tm = self.timer[n]
            doc = {"sessions": {k: {"state": v["state"]} for k, v in self.sess[n].items()},
                   "commitTimerSessionName": tm[0] if tm else ""}
            return 0, json.dumps(doc), ""
        if first == "show maintenance | json":
            return 0, json.dumps(MAINT_ACTIVE), ""
        if first == "show running-config":
            return 0, "! Command: show running-config\n" + "\n".join(self.run[n]) + "\nend\n", ""
        if first == "copy running-config startup-config":
            self.startup[n] = list(self.run[n])
            return 0, "Copy completed successfully.", ""
        if first == "show running-config diffs":
            d = difflib.unified_diff(self.startup[n], self.run[n], "flash:/startup-config", "system:/running-config",
                                     lineterm="", n=1)
            return 0, "\n".join(d), ""
        if first.startswith("show session-config named ") and first.endswith(" diffs"):
            name = first.split()[3]
            d = difflib.unified_diff(self.run[n], self.sess[n][name]["lines"], "system:/running-config",
                                     f"session:/{name}-session-config", lineterm="", n=1)
            return 0, "\n".join(d), ""
        if first.startswith("show interfaces ") and first.endswith("| json"):
            i = first.split()[2]
            st = "up" if self.link_up[n] and f"interface {i}" in self.run[n] and not self._shut(n, i) else "down"
            return 0, json.dumps({"interfaces": {i: {"lineProtocolStatus": st}}}), ""
        if first.startswith("configure session "):
            w = first.split()
            name = w[2]
            if len(w) == 4 and w[3] == "commit":
                tm = self.timer[n]
                if tm and tm[0] == name:
                    self.timer[n] = None
                    self.sess[n].pop(name, None)
                return 0, "", ""
            if len(w) == 4 and w[3] == "abort":
                self.sess[n].pop(name, None)
                return 0, "", ""
            if len(lines) > 1 and lines[1].strip() == "rollback clean-config":
                errs = [f"% Unavailable command (not supported on this hardware platform) at line {k}"
                        for k, ln in enumerate(lines, 1) if ln.strip() in self.unsupported]   # every line counted
                end = lines[-1].strip()
                body = norm([ln for ln in lines[2:] if ln.strip() not in self.unsupported and ln.strip() != "abort"])
                if end != "abort":
                    self.sess[n][name] = {"lines": body, "state": "pending"}
                return 0, "\n".join(errs), ""
            if len(lines) == 2 and lines[1].strip().startswith("commit timer "):
                h, m, s = (int(x) for x in lines[1].split()[2].split(":"))
                prev = list(self.run[n])
                self.run[n] = list(self.sess[n][name]["lines"])
                self.sess[n][name]["state"] = "completed"
                self.timer[n] = (name, self.clock.now() + h * 3600 + m * 60 + s, prev)
                return 0, "", ""
            return 0, "% Invalid input", ""
        if first == "configure":                        # manual change: interface X / description Y
            body = [ln.strip() for ln in lines[1:] if ln.strip() != "end"]
            hdr, cmd = body[0], body[1]
            i = self.run[n].index(hdr)
            j = i + 1
            while j < len(self.run[n]) and self.run[n][j].startswith(" "):
                if self.run[n][j].strip().startswith(cmd.split()[0] + " "):
                    del self.run[n][j]
                    break
                j += 1
            self.run[n].insert(i + 1, "   " + cmd)
            return 0, "", ""
        return 0, "% Invalid input (fake)", ""

    def _shut(self, n, i):
        r = self.run[n]
        k = r.index(f"interface {i}")
        j = k + 1
        while j < len(r) and r[j].startswith(" "):
            if r[j].strip() == "shutdown":
                return True
            j += 1
        return False


def cfg(name, extra=""):
    return (f"hostname {name}\n!\ninterface Ethernet1\n   description up\n   no shutdown\n   mtu 9214\n   no switchport\n"
            f"   ipv6 enable\n!\ninterface Loopback0\n   description Router ID\n   ip address 10.0.0.1/32\n!\n{extra}"
            "management api http-commands\n   no shutdown\n!\nend\n")


def topo(nodes):
    return {"lab_name": "fullab", "nodes": [{"name": n, "kind": "arista_ceos", "groups": {"role": r}} for n, r in nodes.items()],
            "links": []}


def setup(nodes):
    clk = Clock()
    intended = {n: cfg(n) for n in nodes}
    eos = FakeEOS(intended, clk)
    t = O.SessionCli("clab-fullab-", list(nodes), timeout=30, execf=eos.execf)
    return clk, intended, eos, t


NODES = {"A-L1": "leaf", "A-L2": "leaf", "A-S1": "pod_spine", "SS1": "super_spine", "BL1": "border_leaf"}
P, T = "day2", "00:05:00"


def up(nodes):
    return True, []


# ---------------------------------------------------------------- design knobs

def test_design_knobs_read_and_missing_fails():
    assert O.design_knobs({"day2_session_prefix": "day2", "day2_commit_timer": "00:05:00"}) == ("day2", "00:05:00")
    with pytest.raises(ValueError, match="day2_commit_timer"):
        O.design_knobs({"day2_session_prefix": "day2"})
    with pytest.raises(ValueError, match="day2_session_prefix"):
        O.design_knobs({"day2_session_prefix": "", "day2_commit_timer": "00:05:00"})


def test_timer_must_outlast_verify_window():
    O.check_knobs(P, T, LAB)
    with pytest.raises(ValueError, match="must exceed"):
        O.check_knobs(P, "00:00:30", LAB)
    with pytest.raises(ValueError, match="session prefix"):
        O.check_knobs("bad prefix", T, LAB)


def test_main_without_design_key_fails_with_cause(tmp_path, capsys):
    d = tmp_path / "design.json"
    d.write_text(json.dumps({"day2_session_prefix": "day2"}))
    rc = O.main(["ops1", "--design", str(d), "--topology", str(tmp_path / "t.json"), "--configs-dir", str(tmp_path),
                 "--out", str(tmp_path / "o")])
    out = capsys.readouterr()
    assert rc == 2 and "RESULT OPS-1: FAIL" in out.out and "day2_commit_timer" in out.err


# ---------------------------------------------------------------- pure helpers

def test_waves_by_role_with_canary_and_all_nodes():
    w = O.plan_waves(topo(NODES), LAB)
    assert w == [["A-L1"], ["A-L2"], ["BL1"], ["A-S1"], ["SS1"]]
    assert O.plan_waves(topo(NODES), LAB, ["SS1", "A-L2"]) == [["A-L2"], ["SS1"]]


def test_waves_refuse_unknown_role():
    with pytest.raises(ValueError, match="no wave"):
        O.plan_waves(topo({**NODES, "X": "firewall"}), LAB)


def test_shut_ifaces_and_uplinks():
    c = cfg("A-L1")
    assert O.uplinks(c) == ["Ethernet1"]
    s = O.shut_ifaces(c, ["Ethernet1"])
    blk = s.split("interface Ethernet1\n")[1].split("!")[0]
    assert "   shutdown" in blk and "no shutdown" not in blk
    with pytest.raises(ValueError):
        O.shut_ifaces(c, ["Ethernet9"])


def test_diff_changes_sections():
    d = "--- a\n+++ b\n@@ -1 +1 @@\n interface Loopback0\n-   description X\n+   description Router ID\n"
    assert O.diff_changes(d) == [("interface Loopback0", "-", "description X"),
                                 ("interface Loopback0", "+", "description Router ID")]


# ---------------------------------------------------------------- SessionCli

def test_session_cli_sends_a_session_as_one_script():
    clk, intended, eos, t = setup({"A-L1": "leaf"})
    t.run("A-L1", ["configure session s1", "rollback clean-config", "hostname X", "end"], "json")
    assert eos.scripts[-1] == ("A-L1", "configure session s1\nrollback clean-config\nhostname X\nend")
    assert eos.sess["A-L1"]["s1"]["lines"] == ["hostname X"]


def test_fake_rejects_a_pushed_running_config_like_the_lab():
    """The fake reproduces the lab: the probe's running config ('no aaa root' at line 3) pushed back fails."""
    from lab.day2.push import push_config
    clk = Clock()
    eos = FakeEOS({"ceos": "! Command: show running-config\n!\nno aaa root\n!\n" + cfg("PROBE-0")}, clk, prefix="")
    t = O.SessionCli("", ["ceos"], timeout=30, execf=eos.execf)
    r = push_config(t, "ceos", O.running(t, "ceos"), session_name=P, commit_timer=T, verify=lambda n: True, dry_run=False)
    assert r.status == "failed" and "Invalid input at line 3" in r.message


# ---------------------------------------------------------------- platform filter (cEOS rejects storm-control)

def leaf_with_storm(name):
    return cfg(name).replace("   description up\n", "   description up\n   storm-control broadcast level pps 5000\n")


def test_full_render_with_an_unsupported_line_fails_without_the_filter():
    from lab.day2.push import push_config
    clk, intended, eos, t = setup({"A-L1": "leaf"})
    r = push_config(t, "A-L1", leaf_with_storm("A-L1"), session_name=P, commit_timer=T, verify=lambda n: True, dry_run=False)
    assert r.status == "failed" and "Unavailable command" in r.message


def test_platform_filter_removes_only_the_lines_the_switch_rejects():
    clk, intended, eos, t = setup({"A-L1": "leaf", "SS1": "super_spine"})
    want = {"A-L1": leaf_with_storm("A-L1"), "SS1": intended["SS1"]}
    out, removed, other = O.platform_filter(t, want, P, 2)
    assert removed == {"A-L1": ["storm-control broadcast level pps 5000"]} and other == {}
    from lab.day2.push import intended_lines
    assert intended_lines(out["SS1"]) == intended_lines(want["SS1"])             # no recorded errors: full config
    assert "storm-control" not in out["A-L1"] and "description up" in out["A-L1"]
    assert all(eos.sess[n] == {} for n in eos.sess)          # probe sessions aborted, nothing pending
    assert "not supported on cEOS (lab): 1 line(s) on 1 switch(es)" in O.filter_summary(removed, other)


def test_platform_filter_leaves_other_errors_in_place():
    clk, intended, eos, t = setup({"A-L1": "leaf"})
    real = eos.execf

    def execf(c, argv, timeout):
        rc, out, err = real(c, argv, timeout)
        if "rollback clean-config" in argv[-1]:
            out += "\n% Invalid input at line 3"
        return rc, out, err
    t._exec = execf
    out, removed, other = O.platform_filter(t, {"A-L1": leaf_with_storm("A-L1")}, P, 1)
    assert other and "Invalid input at line 3" in other["A-L1"][0]


def test_ops1_with_unsupported_lines_after_the_filter():
    clk, intended, eos, t = setup(NODES)
    want = {n: (leaf_with_storm(n) if r == "leaf" else intended[n]) for n, r in NODES.items()}
    filtered, removed, other = O.platform_filter(t, want, P, 2)
    lines, ok, rec = O.ops1(t, filtered, O.plan_waves(topo(NODES), LAB), P, T, lambda n: True, up, 2, "seed")
    assert ok, lines
    assert sorted(removed) == ["A-L1", "A-L2"]


class FakeFab:
    def __init__(self, bad):
        self._bad = bad

    def bad(self, nodes):
        return [f"{n}:bgp-overlay FAIL" for n in nodes if n in self._bad]


def test_ops2_target_is_a_switch_with_every_session_established():
    assert O.established_pick(["DC2-POD01-L8", "DC2-POD01-L7"], FakeFab({"DC2-POD01-L8"})) == ("DC2-POD01-L7", ["DC2-POD01-L8"])
    with pytest.raises(ValueError, match="no candidate"):
        O.established_pick(["X"], FakeFab({"X"}))


# ---------------------------------------------------------------- OPS-1

def test_ops1_pushes_where_changed_then_no_change():
    clk, intended, eos, t = setup(NODES)
    lines, ok, rec = O.ops1(t, intended, O.plan_waves(topo(NODES), LAB), P, T, lambda n: True, up, 2, "seed")
    assert ok, lines
    assert rec["seeded"] == ["A-L1", "A-L2", "A-S1", "BL1", "SS1"]
    assert rec["push"]["pushed"] == rec["seeded"] and rec["repush"] == {"no-change": sorted(NODES)}
    assert all(eos.timer[n] is None for n in NODES) and all(eos.run[n] == norm(intended[n].splitlines()) for n in NODES)


def test_ops1_fails_when_repush_is_not_no_change():
    clk, intended, eos, t = setup(NODES)
    orig = O.push_all
    calls = []

    def push_all(*a, **k):
        r = orig(*a, **k)
        calls.append(1)
        if len(calls) == 3:                            # repush: a node drifts in between
            r.node_status["SS1"] = "pushed"
        return r
    O.push_all = push_all
    try:
        lines, ok, _ = O.ops1(t, intended, O.plan_waves(topo(NODES), LAB), P, T, lambda n: True, up, 2, "seed")
    finally:
        O.push_all = orig
    assert not ok and "RESULT OPS-1: FAIL" in lines[-1]


def test_ops1_fails_when_a_wave_verify_fails():
    clk, intended, eos, t = setup(NODES)
    lines, ok, rec = O.ops1(t, intended, O.plan_waves(topo(NODES), LAB), P, T, lambda n: n != "A-L2", up, 2, "seed")
    assert not ok and rec["push"].get("rolled-back-pending") == ["A-L2"] and rec["push"].get("not-started")
    assert "other ['A-L2', 'A-S1', 'BL1', 'SS1']" in lines[1]   # the failed node and the not-started ones are named


def test_ops1_fails_on_a_push_failure_even_when_sets_match():
    clk, intended, eos, t = setup(NODES)
    orig = O.push_all
    calls = []

    def push_all(*a, **k):
        r = orig(*a, **k)
        calls.append(1)
        if len(calls) == 2:                            # push: a not-seeded node fails (pushed set still == dry-run set)
            r.node_status["SS1"] = "failed"
        return r
    O.push_all = push_all
    try:
        nodes = {k: v for k, v in NODES.items() if k != "SS1"}
        waves = O.plan_waves(topo(nodes), LAB) + [["SS1"]]
        lines, ok, _ = O.ops1(t, intended, [w for w in waves], P, T, lambda n: True, up, 2, "seed")
    finally:
        O.push_all = orig
    assert not ok


# ---------------------------------------------------------------- OPS-2

def test_ops2_rolls_back_on_timer():
    clk, intended, eos, t = setup({"A-L1": "leaf"})
    before = list(eos.run["A-L1"])
    bad = O.shut_ifaces(intended["A-L1"], ["Ethernet1"])
    lines, ok, rec = O.ops2(t, "A-L1", bad, P, T, lambda n: False, lambda n: (True, []), LAB, clk.sleep, clk.now)
    assert ok, lines
    assert rec["status"] == "rolled-back-pending" and rec["applied"] and eos.run["A-L1"] == before
    assert clk.now() >= O.timer_s(T)


def test_ops2_fails_when_eos_does_not_roll_back():
    clk, intended, eos, t = setup({"A-L1": "leaf"})
    eos._expire = lambda n: None                       # timer never fires
    bad = O.shut_ifaces(intended["A-L1"], ["Ethernet1"])
    lines, ok, rec = O.ops2(t, "A-L1", bad, P, T, lambda n: False, lambda n: (True, []), LAB, clk.sleep, clk.now)
    assert not ok and rec["pending_after"] and not rec["same"]


def test_ops2_counts_only_the_timer_rollback_not_a_failed_confirm():
    clk, intended, eos, t = setup({"A-L1": "leaf"})
    real = eos.execf

    def execf(container, argv, timeout):
        if argv[-1].startswith("configure session ") and argv[-1].endswith(" commit"):
            return 0, "% confirm refused (fake)", ""     # confirm fails: push 'failed', the timer still rolls back
        return real(container, argv, timeout)
    t._exec = execf
    bad = O.shut_ifaces(intended["A-L1"], ["Ethernet1"])
    lines, ok, rec = O.ops2(t, "A-L1", bad, P, T, lambda n: True, lambda n: (True, []), LAB, clk.sleep, clk.now)
    assert rec["status"] == "failed" and rec["applied"] and rec["same"] and not ok


def test_ops2_fails_when_verify_passes():
    clk, intended, eos, t = setup({"A-L1": "leaf"})
    bad = O.shut_ifaces(intended["A-L1"], ["Ethernet1"])
    lines, ok, rec = O.ops2(t, "A-L1", bad, P, T, lambda n: True, lambda n: (True, []), LAB, clk.sleep, clk.now)
    assert not ok and rec["status"] == "pushed"


# ---------------------------------------------------------------- OPS-4

def test_ops4_flags_that_switch_and_that_line_then_corrects():
    clk, intended, eos, t = setup(NODES)
    lines, ok, rec = O.ops4(t, intended, sorted(NODES), "A-L1", "manual", P, T, lambda n: True, 2)
    assert ok, lines
    assert rec["flagged"] == ["A-L1"] and ("interface Loopback0", "-", "description manual") in rec["changes"]
    assert eos.run["A-L1"] == norm(intended["A-L1"].splitlines())


def test_ops4_fails_when_two_switches_drift():
    clk, intended, eos, t = setup(NODES)
    t.run("SS1", O.drift_cmds(intended["SS1"], "other")[1])
    lines, ok, rec = O.ops4(t, intended, sorted(NODES), "A-L1", "manual", P, T, lambda n: True, 2)
    assert not ok and rec["pre_drift"] == ["SS1"]


DIFF_NO_IFACE_LINE = ("--- system:/running-config\n+++ session:/day2-x-session-config\n@@ -247,2 +247,2 @@\n"
               "-   description ops-4 manual change\n+   description Router ID, BGP peering\n")   # shape seen in the lab (no 'interface' line)


def test_diff_section_from_the_config_when_eos_prints_no_header_line():
    cfgt = cfg("A-L1").replace("description Router ID", "description Router ID, BGP peering")
    assert O.diff_changes(DIFF_NO_IFACE_LINE, cfgt) == [("interface Loopback0", "-", "description ops-4 manual change"),
                                                 ("interface Loopback0", "+", "description Router ID, BGP peering")]
    assert O.diff_changes("@@ -1 +1 @@ interface Loopback0\n-   description x\n")[0][0] == "interface Loopback0"


def test_one_line_change_pair_counts_as_that_line():
    sec, rm = "interface Loopback0", "description ops-4 manual change"
    pair = [(sec, "-", rm), (sec, "+", "description Router ID, BGP peering")]
    assert O.one_line_change(pair, sec, rm)
    assert O.one_line_change([(sec, "-", rm)], sec, rm)
    assert not O.one_line_change(pair + [(sec, "+", "mtu 1500")], sec, rm)               # another line too
    assert not O.one_line_change([(sec, "-", rm), (sec, "+", "shutdown")], sec, rm)     # other keyword
    assert not O.one_line_change([(None, "-", rm)], sec, rm)                            # other section
    assert not O.one_line_change([], sec, rm)


def test_ops4_passes_on_a_diff_without_the_interface_line():
    clk, intended, eos, t = setup(NODES)
    real = eos.execf

    def execf(c, argv, timeout):                     # EOS prints the pair without the 'interface Loopback0' line
        rc, out, err = real(c, argv, timeout)
        if argv[-1].startswith("show session-config named ") and c.endswith("A-L1") and "ops-4 manual change" in out:
            return 0, DIFF_NO_IFACE_LINE.replace(", BGP peering", ""), ""
        return rc, out, err
    t._exec = execf
    lines, ok, rec = O.ops4(t, intended, sorted(NODES), "A-L1", "ops-4 manual change", P, T, lambda n: True, 2)
    assert ok, lines
    assert rec["changes"][0][0] == "interface Loopback0"


def test_ops4_push_errors_are_not_counted_as_drift():
    """Seen in the lab: every dry-run 'failed' (load error) was counted as drift; the row must name the errors and fail."""
    clk, intended, eos, t = setup(NODES)
    real = eos.execf

    def execf(c, argv, timeout):
        if argv[-1].startswith("configure session ") and "rollback clean-config" in argv[-1]:
            return 0, "% Invalid input at line 3", ""
        return real(c, argv, timeout)
    t._exec = execf
    lines, ok, rec = O.ops4(t, intended, sorted(NODES), "A-L1", "manual", P, T, lambda n: True, 2)
    assert not ok and rec["pre_drift"] == [] and rec["flagged"] == [] and "A-L1" in rec["errors"]
    assert "Invalid input" in lines[0]


def test_ops4_fails_when_the_diff_is_not_that_line():
    clk, intended, eos, t = setup(NODES)
    orig = O.diff_changes
    O.diff_changes = lambda d, c=None: [("hostname A-L1", "-", "hostname X")]
    try:
        lines, ok, rec = O.ops4(t, intended, sorted(NODES), "A-L1", "manual", P, T, lambda n: True, 2)
    finally:
        O.diff_changes = orig
    assert not ok


# ---------------------------------------------------------------- OPS-3 lab side

def leaf_cfg(name, vlans, svis, extra_vlan=None):
    """Leaf render shape of leaf_config.j2: vlan blocks, Port-Channel1 trunk, SVIs in VRF PROD."""
    vl = list(vlans) + ([extra_vlan] if extra_vlan else [])
    out = [f"hostname {name}", "!"] + [x for v in vl for x in (f"vlan {v}", f"   name {name}-{v}", "!")]
    out += ["interface Port-Channel1", "   switchport mode trunk", f"   switchport trunk allowed vlan {','.join(map(str, vl))}",
            "!", "interface Ethernet1", "   channel-group 1 mode active", "!"]
    for v, cidr in svis.items():
        out += [f"interface Vlan{v}", "   vrf PROD", f"   ip address virtual {cidr}", "!"]
    out += ["ip virtual-router mac-address 00:1c:73:00:00:99", "!", "end"]
    return "\n".join(out) + "\n"


def test_ops3_renders_check():
    base = {"P1-L1": leaf_cfg("P1-L1", [10], {10: "10.1.0.1/24"}), "P2-L1": leaf_cfg("P2-L1", [10], {10: "10.2.0.1/24"}),
            "SS1": cfg("SS1")}
    add = {"P1-L1": leaf_cfg("P1-L1", [10], {10: "10.1.0.1/24", 20: "10.1.5.1/24"}, 20),
           "P2-L1": leaf_cfg("P2-L1", [10], {10: "10.2.0.1/24", 20: "10.2.5.1/24"}, 20)}
    lines, ok, changed = O.ops3_renders(base, add, {k: base[k] for k in add}, 20)
    assert ok and changed == ["P1-L1", "P2-L1"], lines
    assert not O.ops3_renders(base, add, {"P1-L1": base["P1-L1"]}, 20)[1]                       # not re-rendered
    assert not O.ops3_renders(base, add, {**{k: base[k] for k in add}, "P2-L1": add["P2-L1"]}, 20)[1]   # not removed
    assert not O.ops3_renders(base, {k: base[k] for k in add}, {k: base[k] for k in add}, 20)[1]   # nothing changed
    assert not O.ops3_renders(base, add, {k: base[k] for k in add}, 21)[1]                      # wrong VLAN
    assert O.ops3_renders(base, add, {k: base[k] for k in add}, 20, {k: base[k] for k in add})[1]
    assert not O.ops3_renders(base, add, {k: base[k] for k in add}, 20, {"P1-L1": add["P1-L1"]})[1]  # lab != Infrahub before


def ops3_topo():
    t = topo({"P1-L1": "leaf", "P2-L1": "leaf", "SS1": "super_spine"})
    t["nodes"] += [{"name": "P1-H1", "kind": "linux", "groups": {"pod": "P1", "role": "test-host"}},
                   {"name": "P2-H1", "kind": "linux", "groups": {"pod": "P2", "role": "test-host"}}]
    t["links"] = [{"a": {"node": "P1-L1", "interface": "Ethernet1"}, "b": {"node": "P1-H1", "interface": "eth1"}},
                  {"a": {"node": "P2-L1", "interface": "Ethernet1"}, "b": {"node": "P2-H1", "interface": "eth1"}}]
    return t


def test_ops3_hosts_from_the_add_render():
    from lab.fullab import failure_domain as F
    add = {"P1-L1": leaf_cfg("P1-L1", [10], {10: "10.1.0.1/24", 20: "10.1.5.1/24"}, 20),
           "P2-L1": leaf_cfg("P2-L1", [10], {10: "10.2.0.1/24", 20: "10.2.5.1/24"}, 20)}
    h = O.ops3_hosts(ops3_topo(), add, 20, F.load_lab())
    assert [(x["name"], x["ip"], x["gw"], x["dev"], x["vrf"]) for x in h] == [
        ("P1-H1", "10.1.5.10", "10.1.5.1", "bond0.20", "PROD"), ("P2-H1", "10.2.5.10", "10.2.5.1", "bond0.20", "PROD")]
    with pytest.raises(ValueError, match="no SVI"):
        O.ops3_hosts(ops3_topo(), add, 30, F.load_lab())


class FakeDocker:
    def __init__(self, ping_ok=True):
        self.calls, self.ping_ok = [], ping_ok

    def sh(self, node, script, timeout=120, check=True):
        self.calls.append((node, script))
        if script.startswith("ping "):
            return "5 packets transmitted, 5 received" if self.ping_ok else "5 packets transmitted, 0 received"
        return ""


def ops3_case(ping_ok=True):
    from lab.fullab import failure_domain as F
    nodes = {"P1-L1": "leaf", "P2-L1": "leaf", "SS1": "super_spine"}
    clk = Clock()
    base = {n: cfg(n) for n in nodes}
    add = {**base, "P1-L1": cfg("P1-L1", "vlan 20\n!\n"), "P2-L1": cfg("P2-L1", "vlan 20\n!\n")}
    eos = FakeEOS(base, clk)
    t = O.SessionCli("clab-fullab-", list(nodes), timeout=30, execf=eos.execf)
    hosts = [{"name": "P1-H1", "iface": "eth1", "lacp": False, "bond": None, "vlan": 20, "dev": "eth1.20", "ip": "10.1.5.10",
              "prefixlen": 24, "gw": "10.1.5.1", "subnet": "10.1.5.0/24", "vrf": "PROD"},
             {"name": "P2-H1", "iface": "eth1", "lacp": False, "bond": None, "vlan": 20, "dev": "eth1.20", "ip": "10.2.5.10",
              "prefixlen": 24, "gw": "10.2.5.1", "subnet": "10.2.5.0/24", "vrf": "PROD"}]
    changed = ["P1-L1", "P2-L1"]
    waves = O.plan_waves(topo(nodes), LAB, changed)
    dk = FakeDocker(ping_ok)
    res = O.ops3(t, dk, base, add, changed, waves, hosts, P, T, lambda n: True, up, LAB, F.load_lab(), 2, clk.sleep, clk.now)
    return res, eos, base, dk


def test_ops3_add_to_changed_only_ping_delete_clean():
    (lines, ok, rec), eos, base, dk = ops3_case()
    assert ok, lines
    assert rec["add"] == {"pushed": ["P1-L1", "P2-L1"]} and rec["dry_del"] == {"no-change": ["P1-L1", "P2-L1", "SS1"]}
    assert all(eos.run[n] == norm(base[n].splitlines()) for n in base)
    assert ("P1-H1", "ip link del eth1.20") in dk.calls


def test_ops3_fails_without_ping():
    (lines, ok, rec), *_ = ops3_case(ping_ok=False)
    assert not ok and "FAIL" in lines[1]


# ---------------------------------------------------------------- single-cEOS check

PROBE_RUN = ("! Command: show running-config\n! device: PROBE-0 (cEOSLab, EOS-4.36.2F)\n!\nno aaa root\n!\n"
             "username probe privilege 15 role network-admin secret sha512 x\n!\nhostname PROBE-0\n!\n"
             "interface Ethernet1\n   description ops preproof data port\n   no switchport\n!\n"
             "interface Management0\n   ip address 172.29.250.10/24\n!\nmanagement api http-commands\n   no shutdown\n!\nend\n")
S1 = ("hostname S1\n!\n__VAULT_INCLUDE_AAA_SECRETS__\n!\nrouter general\n   control-functions\n      code unit u\n"
      "         function F() {\n           return true;\n         }\n         EOF\n!\ninterface Ethernet1/1\n   no shutdown\n!\n"
      "interface Loopback0\n   description Router ID\n!\nmanagement api http-commands\n   no shutdown\n!\nend\n")


def probe(tmp_path):
    clk = Clock()
    eos = FakeEOS({"ceos": PROBE_RUN}, clk, prefix="")
    t = O.SessionCli("", ["ceos"], timeout=30, execf=eos.execf)
    r = tmp_path / "S1.cfg"
    r.write_text(S1)
    return clk, eos, t, r, {**LAB, "preproof": {"uplink": "Ethernet1"}}


def test_preproof_on_one_ceos_pushes_the_render_not_the_running_config(tmp_path):
    clk, eos, t, r, lab = probe(tmp_path)
    rc = O.preproof("ceos", tmp_path, P, T, lab, t, clk.sleep, clk.now, render=r)
    doc = json.loads((tmp_path / "preproof.json").read_text())
    assert doc["base_push"] == "pushed" and doc["base_repush"] == "no-change", doc.get("base_message")
    assert doc["ops2"]["status"] == "rolled-back-pending" and doc["ops4"]["flagged"] == ["ceos"] and rc == 0
    assert "hostname S1" in eos.run["ceos"] and "interface Ethernet1" in eos.run["ceos"] and "no aaa root" not in eos.run["ceos"]
    assert not any(s.startswith("configure") and "no aaa root" in s for _, s in eos.scripts)


def test_preproof_without_render_fails(tmp_path):
    clk, eos, t, r, lab = probe(tmp_path)
    with pytest.raises(ValueError, match="--render"):
        O.preproof("ceos", tmp_path, P, T, lab, t, clk.sleep, clk.now)


def test_ops_lab_has_no_design_values():
    doc = yaml.safe_load(Path(O.LAB).read_text())
    flat = json.dumps(doc)
    assert "commit_timer" not in flat and "session_prefix" not in flat and "00:05:00" not in flat


# ---------------------------------------------------------------- lab finding: a reload after a confirmed push

def test_reload_after_a_confirmed_push_keeps_the_pushed_config():
    """DC2-POD01-L8 came back from a reload with its old storm-control: the push confirmed but never saved. Through the
    lab transport (docker exec Cli), a confirmed push now leaves startup-config equal to the pushed running-config."""
    from lab.day2.push import push_config
    clk, intended, eos, t = setup({"A-L1": "leaf"})
    new = leaf_with_storm("A-L1").replace("storm-control broadcast level pps 5000", "storm-control multicast level pps 7000")
    r = push_config(t, "A-L1", new, session_name=P, commit_timer=T, verify=lambda n: True, dry_run=False)
    assert r.status == "pushed", r.message
    eos.run["A-L1"] = list(eos.startup["A-L1"])                       # reload: running-config from startup-config
    assert "   storm-control multicast level pps 7000" in eos.run["A-L1"]
    # negative control: a switch that ignores the save is caught by the push's own startup check
    clk, intended, eos, t = setup({"A-L1": "leaf"})
    real = eos.execf
    eos.execf = lambda c, a, to: (0, "", "") if a[-1] == "copy running-config startup-config" else real(c, a, to)
    t._exec = eos.execf
    r = push_config(t, "A-L1", new, session_name=P, commit_timer=T, verify=lambda n: True, dry_run=False)
    assert r.status == "failed" and "startup-config differs from running-config" in r.message
    assert "+   storm-control multicast level pps 7000" in r.message
