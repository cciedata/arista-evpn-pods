"""Offline tests of the ISP route limit live check.

Build: the cEOS ISP config is the real edge_config render with the lab design values, peer addresses mapped onto
the lab. Verdicts: every assertion passes on the expected-shape fixture and fails on its own negative fixture.
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from lab.checks import isp_limits as L  # noqa: E402

FX = ROOT / "tests/fixtures/isp_limits"
LAB = L.load_lab(ROOT / "lab/checks/isp_limits_lab.yml")
I1, I2 = LAB["lab"]["frr_ips"][:2]
REGEX = LAB["lab"]["warning_log_regex"]


def fx(name: str) -> dict:
    return json.loads((FX / name).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    out = tmp_path_factory.mktemp("isp")
    plan = L.build(LAB, out)
    return out, plan


@pytest.fixture(scope="module")
def lim(built):
    return built[1]["limits"]


# ---------------------------------------------------------------- build

def test_limits_come_from_the_lab_override(built):
    out, plan = built
    ov = LAB["design_override"]
    assert plan["limits"]["max_routes"] == ov["isp_max_routes"]
    assert plan["limits"]["warning_percent"] == ov["isp_max_routes_warning_percent"]
    assert plan["limits"]["max_accepted"] == ov["isp_max_accepted_routes"]
    cfg = (out / "ceos-isp.cfg").read_text()
    for ip in (I1, I2):
        assert (f"   neighbor {ip} maximum-routes {ov['isp_max_routes']} warning-limit "
                f"{ov['isp_max_routes_warning_percent']} percent") in cfg
        assert f"   neighbor {ip} maximum-accepted-routes {ov['isp_max_accepted_routes']}" in cfg
        assert f"      neighbor {ip} activate" in cfg


def test_isp_config_is_the_rendered_policy(built):
    out, _ = built
    rendered = (out / "rendered.cfg").read_text().splitlines()
    cfg = (out / "ceos-isp.cfg").read_text().splitlines()
    peers = L.extract_isp("\n".join(rendered), LAB["isp_routers"])["peers"]
    for line in cfg:
        if " neighbor " in line or line.startswith("router bgp"):
            continue
        assert line in rendered, f"not from the render: {line!r}"     # prefix lists, route maps, router-id
    for p, ip in zip(peers, (I1, I2)):
        for a in p["attrs"]:
            assert f"   neighbor {ip} {a}" in cfg
        assert p["rendered_ip"] not in "\n".join(cfg)
    assert "route-map " + peers[0]["route_map_in"] + " permit 1" in cfg


def test_frr_peers_use_the_rendered_asns(built):
    out, plan = built
    f1, f2 = (out / "frr-1/frr.conf").read_text(), (out / "frr-2/frr.conf").read_text()
    assert f"router bgp {plan['peers'][0]['remote_as']}" in f1 and f"remote-as {plan['asn']}" in f1
    assert f"router bgp {plan['peers'][1]['remote_as']}" in f2 and "set as-path prepend" in f2
    assert "set as-path prepend" not in f1
    assert "network 0.0.0.0/0" in f1 and "default-originate" not in f1


def test_a_different_override_changes_the_render():
    lab = copy.deepcopy(LAB)
    lab["design_override"].update(isp_max_routes=400, isp_max_routes_warning_percent=60)
    ext = L.extract_isp(L.render(lab), lab["isp_routers"])
    assert ext["peers"][0]["max_routes"] == 400 and ext["peers"][0]["warning_percent"] == 60


def test_phase_counts_cross_the_limits(lim):
    assert lim["extra_a"] + 1 < lim["warning_count"] < lim["extra_b"] + 1 < lim["max_routes"] < lim["extra_c"] + 1


def test_override_refuses_unknown_field():
    data = json.loads((ROOT / LAB["fixture"]).read_text())["data"]
    with pytest.raises(ValueError, match="not in the fixture"):
        L.override_design(data, {"isp_max_routez": 1})


def test_limits_refuse_values_too_small_for_phases():
    with pytest.raises(ValueError, match="too small"):
        L.limits({"max_routes": 4, "warning_percent": 50, "max_accepted": 1})


def test_extract_refuses_render_without_enough_isp_peers(built):
    out, _ = built
    text = (out / "rendered.cfg").read_text()
    with pytest.raises(ValueError, match="ISP routers"):
        L.extract_isp(text, 9)


def test_extra_prefix_pool_exhaustion():
    assert len(L.extra_prefixes(LAB["lab"]["extra_prefix_pool"], 3)) == 3
    with pytest.raises(ValueError, match="fewer"):
        L.extra_prefixes("198.19.0.0/23", 3)


# ---------------------------------------------------------------- verdicts

def _run(phase: str, case: dict, lim: dict):
    if phase == "a":
        return L.check_a(case["summary"], case["route"], I1, lim)
    if phase == "d":
        return L.check_d(case["route_down"], case["route_back"], I1, I2)
    if phase == "b":
        return L.check_b(case["summary"], case["new_log"], I1, lim, REGEX, case["base_hits"])
    return L.check_c(case["first"], case["held"], I1, lim)


@pytest.mark.parametrize("phase", "adbc")
def test_phase_passes_on_fixture(phase, lim):
    rows = _run(phase, fx(f"phase_{phase}.json")["pass"], lim)
    assert rows and all(ok for _, ok, _ in rows), [r for r in rows if not r[1]]


NEG = [(p, name) for p in "adbc" for name in fx(f"phase_{p}.json")["negatives"]]


@pytest.mark.parametrize("phase,name", NEG, ids=[n for _, n in NEG])
def test_each_assertion_fails_on_its_negative(phase, name, lim):
    rows = {n: ok for n, ok, _ in _run(phase, fx(f"phase_{phase}.json")["negatives"][name], lim)}
    assert name in rows and rows[name] is False


def test_every_assertion_has_a_negative(lim):
    for p in "adbc":
        names = {n for n, _, _ in _run(p, fx(f"phase_{p}.json")["pass"], lim)}
        assert names == set(fx(f"phase_{p}.json")["negatives"]), p


def test_c_session_back_within_hold_fails(lim):
    case = fx("phase_c.json")["negatives_extra"]["c re-established within the hold"]
    (name, ok, detail), = _run("c", case, lim)
    assert not ok and "after hold=Established" in detail


# ---------------------------------------------------------------- BGP agent start after the config push

class FakeEapi:
    """`show ip bgp summary` answers: CommandError (the live 'BGP inactive' reply: eAPI 1000, 'could not run
    command', data errors ['BGP inactive']) for the first `inactive` calls, then the given replies in turn."""

    def __init__(self, inactive: int, replies: list[dict]):
        self.inactive, self.replies, self.calls = inactive, list(replies), 0

    def run(self, node, cmds, fmt="json"):
        from lab.eos_transport import CommandError
        assert cmds == ["show ip bgp summary"]
        self.calls += 1
        if self.calls <= self.inactive:
            raise CommandError(1000, "CLI command 2 of 2 'show ip bgp summary' failed: could not run command", 1,
                               "show ip bgp summary")
        return [self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]]


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _summ(s1, s2):
    return {"vrfs": {"default": {"peers": {I1: {"peerState": s1}, I2: {"peerState": s2}}}}}


def test_bgp_ready_waits_out_bgp_inactive_then_established():
    fake, clk = FakeEapi(2, [_summ("Active", "Connect"), _summ("Established", "Established")]), Clock()
    r = L.wait_bgp_ready(fake, [I1, I2], LAB["lab"], now=clk.now, sleep=clk.sleep)
    assert r["ok"] and fake.calls == 4
    assert r["inactive_replies"] == 2 and r["ready_s"] == 2 * LAB["lab"]["poll_s"]
    assert r["established_s"] == 3 * LAB["lab"]["poll_s"]


def test_bgp_ready_fails_when_bgp_stays_inactive():
    fake, clk = FakeEapi(10 ** 6, [_summ("Established", "Established")]), Clock()
    r = L.wait_bgp_ready(fake, [I1, I2], LAB["lab"], now=clk.now, sleep=clk.sleep)
    assert not r["ok"] and r["ready_s"] is None and "could not run command" in r["detail"]


def test_bgp_ready_fails_when_a_peer_never_establishes():
    fake, clk = FakeEapi(1, [_summ("Established", "Active")]), Clock()
    r = L.wait_bgp_ready(fake, [I1, I2], LAB["lab"], now=clk.now, sleep=clk.sleep)
    assert not r["ok"] and r["ready_s"] is not None and r["established_s"] is None and I2 in r["detail"]


# ---------------------------------------------------------------- diagnostics when the ISP peers stay down

DIAG_TEXT = {
    "show interfaces Ethernet1": "Ethernet1 is up, line protocol is up (connected)\n  Hardware is Ethernet, address is "
                                 "001c.7300.0001 (bia 001c.7300.0001)\n  Internet address is 172.29.251.10/24\n",
    "show ip interface brief": "Interface  IP Address        Status  Protocol  MTU\nEthernet1  172.29.251.10/24  up  up  1500\n",
    "show arp": f"Address         Age (sec)  Hardware Addr   Interface\n{I1}  0:00:05  0242.ac1d.fb15  Ethernet1\n",
    "show ip route": "Gateway of last resort is not set\n C        172.29.251.0/24 is directly connected, Ethernet1\n",
    f"ping {I1} repeat 2 timeout 1": "2 packets transmitted, 2 received, 0% packet loss, time 1001ms\n",
    f"show ip bgp neighbors {I1}": f"BGP neighbor is {I1}, remote AS 4201000600, external link\n  BGP state is Active\n"
                                   "  Last sent notification:Cease/administrative reset\n",
}


class FakeText:
    """Text replies per command; a command not in the table fails like an EOS CLI error."""

    def __init__(self, table):
        self.table, self.cmds = table, []

    def run(self, node, cmds, fmt="json"):
        from lab.eos_transport import CommandError
        assert fmt == "text" and len(cmds) == 1
        self.cmds.append(cmds[0])
        if cmds[0] not in self.table:
            raise CommandError(1002, f"CLI command 2 of 2 '{cmds[0]}' failed: invalid command", 1, cmds[0])
        return [{"output": self.table[cmds[0]]}]


def test_diagnose_runs_every_command_and_keeps_going_after_an_error():
    fake = FakeText(DIAG_TEXT)
    d = L.diagnose(fake, [I1, I2], LAB["lab"]["ceos_data_interface"])
    assert set(fake.cmds) == set(d) and f"ping {I2} repeat 2 timeout 1" in d and f"show ip bgp neighbors {I2}" in d
    assert d[f"ping {I2} repeat 2 timeout 1"].startswith("ERROR ")
    lines = L.diag_summary(d, [I1, I2], LAB["lab"]["ceos_data_interface"])
    text = "\n".join(lines)
    assert all(ln.startswith("SUMMARY: diag ") for ln in lines)
    assert "line protocol is up" in text and "001c.7300.0001" in text
    assert f"ping {I1}: 2/2" in text and f"ping {I2}: ERROR" in text
    assert f"arp {I1}: 0242.ac1d.fb15" in text and f"arp {I2}: none" in text
    assert f"bgp {I1}: BGP state is Active" in text


def test_verdict_lines():
    lines, ok = L.verdict([("x", True, "fine"), ("y", False, "bad")])
    assert not ok and lines[-1] == "RESULT: FAIL" and lines[1] == "SUMMARY: FAIL y: bad"
    assert L.verdict([])[1] is False
    assert L.verdict([("x", True, "fine")])[0][-1] == "RESULT: PASS"
