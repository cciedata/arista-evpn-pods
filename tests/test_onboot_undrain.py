"""On-boot maintenance in the upgrade/drain playbooks and the lab FAIL rows.

cEOS 4.36.2F (raw replies in tests/fixtures/ceos-4.36.2F-maintenance-onboot.txt): during on-boot
maintenance `show maintenance units System | json` has onBootMaintenance true, onBootExitTime <epoch> and the default
unit profile; `no quiesce` alone does NOT end it; `quiesce` then `no quiesce` under unit System does (state active,
onBootMaintenance false). the undrain after a verified upgrade ends an active on-boot maintenance with quiesce + no quiesce (plain
        configure: in a configure session the two lines cancel out); a stand-alone undrain refuses an on-boot switch
        unless asked (eos_drain_end_onboot), reporting the exit time. the "already on target" check tells on-boot maintenance apart from an operator drain. lab FAIL-1..3: after the restart the restore window (switch booting, on-boot drained) and the on-boot undrain
        window (quiesce + no quiesce until active) are each <= failover_max_loss_ms; onBootExitTime RECORDed; a
        missing reading fails; later rows run only after unit System is active.
Runs under pytest."""
from __future__ import annotations

import copy
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
DR = ROOT / "ansible" / "roles" / "eos_drain"
UP = ROOT / "ansible" / "roles" / "eos_upgrade"
CAPS = ROOT / "tests" / "fixtures" / "ceos-4.36.2F-maintenance-onboot.txt"
OLD = ROOT / "tests" / "fixtures" / "ceos-4.36.2F-maintenance-boot.txt"
END = ["maintenance", "   unit System", "      quiesce", "      no quiesce", "maintenance", "   no unit System"]  # tail


def plugin(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem + "_onboot_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def dr():
    return plugin(DR / "filter_plugins" / "eos_drain.py")


def caps(path=CAPS) -> dict:
    out, key = {}, None
    for line in path.read_text().splitlines():
        m = re.match(r"^### \[([\w-]+)\] (.+)$", line)
        if m:
            key = (m.group(1), m.group(2).strip())
            out[key] = []
        elif key:
            out[key].append(line)
    return {k: "\n".join(v) for k, v in out.items()}


def units(state):
    return json.loads(caps()[(state, "show maintenance units System | json")])


def tasks(p: Path):
    def walk(ts):
        for t in ts or []:
            yield t
            for k in ("block", "rescue", "always"):
                yield from walk(t.get(k))
    return list(walk(yaml.safe_load(p.read_text())))


# ---------------------------------------------------------------- parser

def test_onboot_info_from_the_captures():
    m = dr()
    on = m.onboot_info(units("undrain-boot1"))
    assert on["state"] == "onboot" and on["exit_time"] == 1793585549.7681527 and on["profile"] == "FABRIC-BOOT"
    assert on["unit_state"] == "underMaintenance" and on["exit_utc"] == "2026-11-02T02:12:29Z"
    assert m.onboot_info(units("undrain-after"))["state"] == "onboot"      # `no quiesce` alone does not end it
    off = m.onboot_info(units("exit-after-c"))
    assert off["state"] == "off" and off["unit_state"] == "active" and off["exit_time"] is None
    # the operator drain capture: underMaintenance, onBootMaintenance false -> not on-boot
    drained = json.loads(caps(OLD)[("drained", "show maintenance units System | json")])
    assert m.onboot_info(drained)["state"] == "off" and m.onboot_info(drained)["unit_state"] == "underMaintenance"
    # maintenance mode not configured: no unit, the disabled warning -> not on-boot
    active = json.loads(caps(OLD)[("active", "show maintenance units System | json")])
    assert m.onboot_info(active) == {"state": "off", "unit_state": "active", "exit_time": None, "exit_utc": None,
                                     "profile": None}


def test_every_real_reply_parses():
    """Every raw `show maintenance units System` reply of the two runs: each boot is on-boot (exit = boot + 2400 s), the
    lone `no quiesce` leaves it on-boot, the reply after try C (after B ended it; C removed the default unit profile,
    hence unitProfile Default) is off and active; the
    `show maintenance` summary of an on-boot boot reads as drained (underMaintenance)."""
    m = dr()
    c = caps()
    got = {k[0]: m.onboot_info(json.loads(v)) for k, v in c.items() if k[1] == "show maintenance units System | json"}
    assert sorted(got) == ["exit-after-c", "exit-boot1", "exit-boot2", "undrain-after", "undrain-boot1", "undrain-boot2"]
    for k, v in got.items():
        if k == "exit-after-c":
            assert v["state"] == "off" and v["unit_state"] == "active" and v["profile"] == "Default"
        else:
            u = json.loads(c[(k, "show maintenance units System | json")])["maintenanceUnits"]["System"]
            assert v["state"] == "onboot" and v["profile"] == "FABRIC-BOOT"
            assert round(v["exit_time"] - u["timeOfStateChange"]) == 2400
            assert m.maintenance_state(json.loads(c[(k, "show maintenance | json")])) == "drained"


@pytest.mark.parametrize("bad", [None, {}, "text", {"maintenanceUnits": {}}, {"maintenanceUnits": {}, "warnings": []},
                                 "no-flag", "flag-str", "no-exit", "exit-str", "no-state"])
def test_onboot_info_unknown_fails_closed(bad):
    m = dr()
    doc = copy.deepcopy(units("undrain-boot1"))
    s = doc["maintenanceUnits"]["System"]
    if bad == "no-flag":
        del s["onBootMaintenance"]
    elif bad == "flag-str":
        s["onBootMaintenance"] = "true"
    elif bad == "no-exit":
        del s["onBootExitTime"]
    elif bad == "exit-str":
        s["onBootExitTime"] = "soon"
    elif bad == "no-state":
        del s["state"]
    else:
        doc = bad
    assert m.onboot_info(doc)["state"] == "unknown"


def test_onboot_end_lines_are_quiesce_then_no_quiesce_under_unit_system():
    m = dr()
    assert m.onboot_end_lines("end") == END
    assert "no quiesce" not in "\n".join(m.drain_lines("undrain", 65101, "UPG-X", 2)).replace("      no quiesce", "")
    with pytest.raises(ValueError):
        m.onboot_end_lines("other")
    assert set(m.FilterModule().filters()) >= {"eos_onboot_info", "eos_onboot_end_lines"}


# ---------------------------------------------------------------- undrain

def test_undrain_ends_onboot_in_plain_configure_before_the_wait():
    ts = tasks(DR / "tasks" / "undrain.yml")
    names = [t.get("name") for t in ts]
    read = next(t for t in ts if "show maintenance units System" in json.dumps(t))
    end = next(t for t in ts if "eos_onboot_end_lines" in json.dumps(t))
    refuse = next(t for t in ts if t.get("ansible.builtin.fail") and "onBoot" not in json.dumps(t)
                  and "on-boot" in json.dumps(t))
    wait = names.index("Wait until unit System is Not Under maintenance")
    assert names.index(read["name"]) < names.index(refuse["name"]) < names.index(end["name"]) < wait
    body = json.dumps(end)
    assert "configure session" not in body and "'configure'" in body and "eos_onboot_info" in body
    assert "eos_drain_end_onboot" in json.dumps(end["when"]) and "eos_drain_end_onboot" in json.dumps(refuse["when"])
    assert "exit_utc" in json.dumps(refuse)
    # the end is pushed after the undrain session commit and is read again (state active) by the existing wait
    push = names.index("Undrain through a configure session")
    assert push < names.index(read["name"])


def test_end_onboot_is_off_by_default_and_on_only_after_a_verified_upgrade():
    defaults = yaml.safe_load((DR / "defaults" / "main.yml").read_text())
    assert defaults["eos_drain_end_onboot"] is False
    main = tasks(UP / "tasks" / "main.yml")
    names = [t.get("name") for t in main]
    und = next(t for t in main if t.get("name") == "Undrain")
    assert und["vars"]["eos_drain_end_onboot"] is True
    assert names.index("Upgrade and verify while drained") < names.index("Undrain")


# ---------------------------------------------------------------- on-target check

def test_on_target_check_tells_onboot_from_an_operator_drain():
    main = tasks(UP / "tasks" / "main.yml")
    read = next(t for t in main if "show maintenance units System" in json.dumps(t))
    onboot = next(t for t in main if t.get("ansible.builtin.fail") and "on-boot" in json.dumps(t))
    drained = next(t for t in main if (t.get("name") or "").startswith("Fail when a switch on the target version is "
                                                                         "still drained"))
    assert "eos_upgrade_on_target" in json.dumps(read["when"])
    msg = onboot["ansible.builtin.fail"]["msg"]
    assert "exit_utc" in msg and "undrain" not in msg.lower() and "drain.yml" not in msg
    assert "'onboot'" in json.dumps(onboot["when"])
    assert "'onboot'" in json.dumps(drained["when"])          # an on-boot switch is not told to undrain
    up = plugin(UP / "filter_plugins" / "eos_upgrade.py")
    assert up.upgrade_onboot_info(units("undrain-boot1"))["state"] == "onboot"
    assert "eos_upgrade_onboot_info" in up.FilterModule().filters()


# ---------------------------------------------------------------- lab rows

def lab_mod():
    from lab.fullab import failover as V
    return V


class FakeT:
    """run(cmds, fmt) of the victim: replies from the captures; the end lines switch the state after `after` reads."""
    def __init__(self, first="undrain-boot1", after=1, end_ok=True):
        self.state, self.after, self.end_ok, self.pushed, self.reads = first, after, end_ok, [], 0

    def __call__(self, cmds, fmt="json"):
        if cmds[0] == "configure":
            self.pushed.append(cmds)
            return [{}] * len(cmds)
        self.reads += 1
        if self.pushed and self.end_ok and self.reads > self.after:
            self.state = "exit-after-c"
        return [units(self.state)]


class FakeMeter:
    def __init__(self):
        self.started = self.stopped = 0

    def start(self):
        self.started += 1

    def stop(self):
        self.stopped += 1
        return "raw"


def summ(loss=0, ok=True):
    return lambda raw, t, r: {"ok": ok, "loss_ms": loss, "missing": loss // 100, "transmitted": 900,
                              "longest_gap_ms": loss, "resumed": True}


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_lab_keys():
    lab = lab_mod().load_lab()
    assert lab["onboot_cmd"] == "show maintenance units System"
    for k in ("onboot_poll_s", "onboot_end_timeout_s", "onboot_settle_s"):
        assert isinstance(lab[k], (int, float)) and lab[k] > 0


def test_onboot_undrain_records_exit_time_and_both_lines():
    V, c, t, mt = lab_mod(), Clock(), FakeT(after=2), FakeMeter()
    rec = V.onboot_undrain(t, V.load_lab(), mt, summ(200), now=c.now, sleep=c.sleep)
    assert rec["ok"] and rec["before"]["state"] == "onboot" and rec["before"]["exit_time"] == 1793585549.7681527
    assert t.pushed == [["configure", *END, "end"]] and mt.started == mt.stopped == 1
    assert rec["after"]["unit_state"] == "active" and rec["meter"]["loss_ms"] == 200 and rec["active_s"] >= 0


def test_onboot_undrain_fails_closed():
    V, lab = lab_mod(), lab_mod().load_lab()
    c = Clock()
    rec = V.onboot_undrain(FakeT(first="exit-after-c"), lab, FakeMeter(), summ(), now=c.now, sleep=c.sleep)
    assert not rec["ok"] and "not in on-boot maintenance" in rec["error"]          # on-boot did not start
    c = Clock()
    rec = V.onboot_undrain(FakeT(end_ok=False), lab, FakeMeter(), summ(), now=c.now, sleep=c.sleep)
    assert not rec["ok"] and "not active" in rec["error"]                          # never left it
    c = Clock()

    def broken(cmds, fmt="json"):
        raise RuntimeError("eAPI down")
    rec = V.onboot_undrain(broken, lab, FakeMeter(), summ(), now=c.now, sleep=c.sleep)
    assert not rec["ok"] and "unreadable" in rec["error"]


def good_ev(V, loss_undrain=200):
    ev = {"pre": {"ok": True, "s": 1, "bad": []}, "warm": {"ok": True, "tries": 1, "s": 1.0}, "victim": "DC1-POD01-S2",
          "locate": {}, "stopped": {"rc": 0},
          "meter": {"ok": True, "baseline_received": 50, "baseline_missing": 0, "loss_ms": 100, "missing": 1,
                    "transmitted": 600, "interval_ms": 100, "longest_gap_ms": 100, "resumed": True,
                    "unanswered_at_end": 0},
          "restore": {"ok": True, "reconverge_s": 900, "bad": [],
                      "meter": {"ok": True, "loss_ms": 0, "missing": 0, "transmitted": 9000, "longest_gap_ms": 100,
                                "resumed": True},
                      "convergence": {"summary": {"samples": 5, "read_errors": 0, "outcome": "converged", "end_s": 400,
                                                  "all_established_s": 900, "transitions": [], "af_wait": None,
                                                  "last": "converged"}},
                      "onboot": {"ok": True, "before": dr().onboot_info(units("undrain-boot1")),
                                 "after": dr().onboot_info(units("exit-after-c")), "active_s": 6.0,
                                 "meter": {"ok": True, "loss_ms": loss_undrain, "missing": loss_undrain // 100,
                                           "transmitted": 400, "longest_gap_ms": loss_undrain, "resumed": True}}}}
    return ev


PLAN_KEYS = {"failover_max_loss_ms": 1000, "drain_max_loss_ms": 0, "bgp_convergence_time": 300}


def plan(V):
    import test_fullab_failover as TG
    return TG.PLAN


def test_verdict_onboot_rows_pass_and_record():
    V = lab_mod()
    lines, ok = V.verdict(plan(V), {"FAIL-1": good_ev(V)})
    assert ok, [ln for ln in lines if "FAIL" in ln]
    assert any("PASS FAIL-1 on-boot maintenance after the restart" in ln for ln in lines)
    assert any("PASS FAIL-1 loss across the on-boot undrain <= failover_max_loss_ms" in ln for ln in lines)
    rec = next(ln for ln in lines if ln.startswith("SUMMARY: RECORD FAIL-1 on-boot windows"))
    assert "onBootExitTime 2026-11-02T02:12:29Z" in rec and "restore window loss 0 ms" in rec and "undrain 200 ms" in rec


@pytest.mark.parametrize("case", ["missing", "not-onboot", "undrain-loss", "no-meter", "not-active"])
def test_verdict_onboot_fails_closed(case):
    V = lab_mod()
    ev = good_ev(V)
    ob = ev["restore"]["onboot"]
    if case == "missing":
        del ev["restore"]["onboot"]
    elif case == "not-onboot":
        ev["restore"]["onboot"] = {"ok": False, "before": dr().onboot_info(units("exit-after-c")),
                                   "error": "unit System not in on-boot maintenance after the restart: off"}
    elif case == "undrain-loss":
        ob["meter"]["loss_ms"] = 1100
    elif case == "no-meter":
        del ob["meter"]
    elif case == "not-active":
        ob.update(ok=False, error="unit System not active 180 s after quiesce + no quiesce")
    lines, ok = V.verdict(plan(V), {"FAIL-1": ev})
    assert not ok and "RESULT FAIL-1: FAIL" in lines


def test_later_rows_wait_for_active():
    """run(): a row whose on-boot undrain did not reach active stops the later rows (fabric not back to normal)."""
    V = lab_mod()
    assert V.row_broken({"stopped": {"rc": 0}, "restore": {"ok": True, "onboot": {"ok": False}}})
    assert V.row_broken({"stopped": {"rc": 0}, "restore": {"ok": True}})
    assert V.row_broken({"stopped": {"rc": 0}, "restore": {"ok": False}})
    assert not V.row_broken({"stopped": {"rc": 0}, "restore": {"ok": True, "onboot": {"ok": True}}})
    assert not V.row_broken({"drain": {"ok": False}})                              # never stopped
