"""Offline tests for lab/day2/push.py with a scripted fake transport."""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from lab.day2.push import push_config
from lab.eos_transport import CommandError, TransportError

CFG = ("hostname leaf1\n!\nmanagement api http-commands\n   no shutdown\ninterface Loopback0\n"
       "   ip address 10.0.0.1/32\n\n\n")
NAME = "S1-20260102030405-ab12"
LIST = ("run", ["show configuration sessions"])
LOAD = [f"configure session {NAME}", "rollback clean-config", "hostname leaf1", "!", "management api http-commands",
        "   no shutdown", "interface Loopback0", "   ip address 10.0.0.1/32", "end"]
DIFF_CMD = f"show session-config named {NAME} diffs"
ABORT = ("run", [f"configure session {NAME} abort"])
TIMER_CALL = ("run", [f"configure session {NAME}", "commit timer 00:05:00"])
CONFIRM = ("run", [f"configure session {NAME} commit"])
SAVE = ("run", ["copy running-config startup-config"])     # EOS-documented save (Arista quick start guides)
STARTUP_DIFF = ("text", "show running-config diffs")        # empty = startup equals running (ANTA VerifyRunningConfigDiffs)
TAIL = {"maxSavedSessions": 1, "maxOpenSessions": 5, "mergeOnCommit": False, "saveToStartupConfigOnCommit": False}
EMPTY = {"sessions": {}, **TAIL}  # live cEOS 4.36.2F: no sessions / after confirm or expiry
LOADED = {"sessions": {"p1": {"state": "pending", "commitUser": "", "description": "", "instances": {}}}, **TAIL}
TIMER = {"sessions": {"p4": {"state": "committed", "completedTime": 1793162998.9369, "commitUser": "probe",
                             "description": "", "instances": {}}},
         **TAIL, "commitTimerSessionName": "p4", "commitTimerExpireTime": 1793163088.936853}
# `show maintenance | json` replies, raw cEOS 4.36.2F (shapes.txt boot1 and the final unit state)
MAINT_CMD = ("run", ["show maintenance"])
MAINT_ACTIVE = {"units": {"System": {"state": "active", "adminState": "active", "stateChangeTime": 1793594312.53,
                                     "onBootMaintenance": False, "intfsViolatingTrafficThreshold": False,
                                     "aggInBpsRate": 0, "aggOutBpsRate": 0}}, "interfaces": {}, "vrfs": {}}
MAINT_ONBOOT = {"units": {"System": {"state": "underMaintenance", "adminState": "underMaintenance",
                                     "stateChangeTime": 1793594238.291414, "onBootMaintenance": True,
                                     "intfsViolatingTrafficThreshold": False, "aggInBpsRate": 0, "aggOutBpsRate": 0}},
                "interfaces": {}, "vrfs": {}}
DIFF = "--- system:/running-config\n+++ session:/x\n@@ -1 +1 @@\n-hostname old\n+hostname leaf1\n"


class FakeTransport:
    """fail_on: command prefix that raises CommandError (abort and listing excepted unless in fail_all)."""

    def __init__(self, diff=DIFF, fail_on=None, table=None, fail_all=(), startup_diff="", maint=None):
        self.calls, self.diff, self.fail_on = [], diff, fail_on
        self.maint = MAINT_ACTIVE if maint is None else maint
        self.table, self.fail_all, self.startup_diff = table or EMPTY, set(fail_all), startup_diff

    def run(self, node, cmds, fmt="json"):
        self.calls.append(("run", list(cmds)))
        for c in cmds:
            if isinstance(c, dict):  # multi-line input command (RCF code block)
                continue
            if c in self.fail_all or (self.fail_on and c.startswith(self.fail_on)):
                raise CommandError(1002, "invalid command", 1, c)
        if cmds == ["show configuration sessions"]:
            return [self.table]
        if cmds == ["show maintenance"]:
            return [self.maint]
        return [{} for _ in cmds]

    def eos_text(self, node, cmd):
        self.calls.append(("text", cmd))
        if cmd in self.fail_all:
            raise CommandError(1002, "invalid command", 1, cmd)
        return 0, self.startup_diff if cmd == STARTUP_DIFF[1] else self.diff


def kw(**over):
    d = dict(session_name="S1", commit_timer="00:05:00", verify=lambda n: True, dry_run=False,
             clock=lambda: datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC), token=lambda: "ab12")
    d.update(over)
    return d


def test_pushed_exact_sequence():
    t = FakeTransport()
    verified = []
    r = push_config(t, "leaf1", CFG, **kw(verify=lambda n: verified.append(n) or True))
    assert r.status == "pushed" and r.session == NAME and r.diff.startswith("--- ")
    assert verified == ["leaf1"]
    assert t.calls == [LIST, MAINT_CMD, ("run", LOAD), ("text", DIFF_CMD), TIMER_CALL, CONFIRM, SAVE, STARTUP_DIFF]


def test_confirmed_push_saves_startup_then_checks_startup_equals_running():
    # lab finding: a confirmed push left startup-config old, so a reload brought old storm-control back (DC2-POD01-L8).
    t = FakeTransport()
    r = push_config(t, "leaf1", CFG, **kw())
    assert r.status == "pushed"
    i = t.calls.index(CONFIRM)
    assert t.calls[i + 1:] == [SAVE, STARTUP_DIFF]


def test_save_failure_is_failed_not_pushed():
    t = FakeTransport(fail_all=["copy running-config startup-config"])
    r = push_config(t, "leaf1", CFG, **kw())
    assert r.status == "failed" and "confirmed" in r.message and "startup-config" in r.message
    assert "rolled back" not in r.message and STARTUP_DIFF not in t.calls


def test_startup_differing_from_running_after_save_is_failed():
    t = FakeTransport(startup_diff="--- flash:/startup-config\n+++ system:/running-config\n+storm-control x\n")
    r = push_config(t, "leaf1", CFG, **kw())
    assert r.status == "failed" and "startup-config differs from running-config" in r.message
    assert "+storm-control x" in r.message


def test_startup_check_unreadable_is_failed():
    t = FakeTransport(fail_all=["show running-config diffs"])
    r = push_config(t, "leaf1", CFG, **kw())
    assert r.status == "failed" and "could not compare" in r.message


def test_session_name_unique_per_push():
    a = push_config(FakeTransport(), "n", CFG, **kw(token=lambda: "aaaa"))
    b = push_config(FakeTransport(), "n", CFG, **kw(token=lambda: "bbbb"))
    assert a.session != b.session


def test_default_name_has_prefix_timestamp_hex():
    import re
    r = push_config(FakeTransport(), "n", CFG, session_name="S1", commit_timer="00:05:00",
                    verify=lambda n: True, dry_run=True)
    assert re.fullmatch(r"S1-\d{14}-[0-9a-f]{4}", r.session)


def test_no_change_aborts():
    t = FakeTransport(diff="  \n")
    r = push_config(t, "leaf1", CFG, **kw())
    assert r.status == "no-change" and "aborted" in r.message
    assert t.calls == [LIST, MAINT_CMD, ("run", LOAD), ("text", DIFF_CMD), ABORT]


def test_dry_run_aborts_and_returns_diff():
    t = FakeTransport()
    r = push_config(t, "leaf1", CFG, **kw(dry_run=True))
    assert r.status == "dry-run" and "+hostname leaf1" in r.diff
    assert t.calls == [LIST, MAINT_CMD, ("run", LOAD), ("text", DIFF_CMD), ABORT]


def test_abort_failure_is_reported_not_claimed():
    t = FakeTransport(diff="", fail_all=[f"configure session {NAME} abort"])
    r = push_config(t, "leaf1", CFG, **kw())
    assert r.status == "no-change" and "ABORT FAILED" in r.message and "aborted" not in r.message.replace(
        "ABORT FAILED", "")


def test_verify_fails_does_not_confirm():
    t = FakeTransport()
    r = push_config(t, "leaf1", CFG, **kw(verify=lambda n: False))
    assert r.status == "rolled-back-pending" and "rolls back" in r.message
    assert t.calls[-1] == TIMER_CALL and CONFIRM not in t.calls


def test_verify_raises_does_not_confirm():
    def boom(n):
        raise RuntimeError("x")
    t = FakeTransport()
    assert push_config(t, "leaf1", CFG, **kw(verify=boom)).status == "rolled-back-pending"
    assert CONFIRM not in t.calls


@pytest.mark.parametrize("name", ["", "bad name", "a;b", "x/y"])
def test_bad_session_name_refused(name):
    t = FakeTransport()
    assert push_config(t, "leaf1", CFG, **kw(session_name=name)).status == "refused"
    assert t.calls == []


@pytest.mark.parametrize("timer", ["", "5", "00:05", "00:61:00", "aa:bb:cc", "00:05:00; reload", "00:00:00", "0:00:00"])
def test_bad_timer_refused(timer):
    t = FakeTransport()
    assert push_config(t, "leaf1", CFG, **kw(commit_timer=timer)).status == "refused"
    assert t.calls == []


def test_session_control_lines_refused():
    # A session-control line inside the config is refused; a single final 'end' is the file terminator (allowed).
    for bad in ("end\nhostname again\n", "abort\n", "commit\n"):
        t = FakeTransport()
        assert push_config(t, "leaf1", CFG + bad, **kw()).status == "refused"
        assert t.calls == []


def test_missing_management_api_refused():
    t = FakeTransport()
    r = push_config(t, "leaf1", "hostname leaf1\n", **kw())
    assert r.status == "refused" and "http-commands" in r.message
    assert t.calls == []


def test_pending_timer_session_refuses_before_load():
    t = FakeTransport(table=TIMER)
    r = push_config(t, "leaf1", CFG, **kw())
    assert r.status == "refused" and "p4" in r.message
    assert t.calls == [LIST]


def test_idle_sessions_do_not_block():
    t = FakeTransport(table=LOADED)
    assert push_config(t, "leaf1", CFG, **kw(dry_run=True)).status == "dry-run"


def test_session_listing_failure_stops_before_load():
    t = FakeTransport(fail_all=["show configuration sessions"])
    r = push_config(t, "leaf1", CFG, **kw())
    assert r.status == "failed" and t.calls == [LIST]


def test_command_error_mid_session_aborts():
    t = FakeTransport(fail_on="interface Loopback0")
    r = push_config(t, "leaf1", CFG, **kw())
    assert r.status == "failed" and "aborted" in r.message
    assert t.calls[-1] == ABORT
    assert not any(c[0] == "text" for c in t.calls)


def test_commit_timer_error_reports_observed_state_and_aborts_pending():
    class T(FakeTransport):
        def run(self, node, cmds, fmt="json"):
            if cmds == [f"configure session {NAME}", "commit timer 00:05:00"]:
                self.calls.append(("run", list(cmds)))
                raise TransportError("timeout")
            r = super().run(node, cmds, fmt)
            if cmds == ["show configuration sessions"] and len(self.calls) > 3:
                return [{"sessions": {NAME: {"state": "pending"}}, **TAIL}]
            return r
    t = T()
    r = push_config(t, "leaf1", CFG, **kw())
    assert r.status == "failed" and "observed pending (uncommitted)" in r.message and "aborted" in r.message
    assert t.calls[-1] == ABORT


def test_commit_timer_error_and_check_fails_is_unknown():
    class T(FakeTransport):
        def run(self, node, cmds, fmt="json"):
            if cmds == [f"configure session {NAME}", "commit timer 00:05:00"]:
                self.calls.append(("run", list(cmds)))
                raise TransportError("timeout")
            if cmds == ["show configuration sessions"] and len(self.calls) > 3:
                self.calls.append(("run", list(cmds)))
                raise TransportError("down")
            return super().run(node, cmds, fmt)
    t = T()
    r = push_config(t, "leaf1", CFG, **kw())
    assert r.status == "unknown-check-session"
    assert "aborted" not in r.message and "rolled back" not in r.message
    assert ABORT not in t.calls


def test_confirm_error_reports_observed_state_never_claims_rollback():
    t = FakeTransport(fail_all=[f"configure session {NAME} commit"])
    r = push_config(t, "leaf1", CFG, **kw())
    assert r.status == "failed" and "confirm call failed" in r.message and "not listed" in r.message
    assert "rolled back" not in r.message


def test_confirm_error_and_check_fails_is_unknown():
    class T(FakeTransport):
        def run(self, node, cmds, fmt="json"):
            if cmds == [f"configure session {NAME} commit"]:
                self.calls.append(("run", list(cmds)))
                raise TransportError("timeout")
            if cmds == ["show configuration sessions"] and len(self.calls) > 3:
                self.calls.append(("run", list(cmds)))
                raise TransportError("down")
            return super().run(node, cmds, fmt)
    assert push_config(T(), "leaf1", CFG, **kw()).status == "unknown-check-session"


def _timer_fail_transport(table_after):
    class T(FakeTransport):
        def run(self, node, cmds, fmt="json"):
            if cmds == [f"configure session {NAME}", "commit timer 00:05:00"]:
                self.calls.append(("run", list(cmds)))
                raise TransportError("timeout")
            if cmds == ["show configuration sessions"] and len(self.calls) > 3:
                self.calls.append(("run", list(cmds)))
                if table_after is None:
                    raise TransportError("down")
                return [table_after]
            return super().run(node, cmds, fmt)
    return T()


def test_timer_running_after_failed_call_is_seen_not_aborted():
    live = {"sessions": {NAME: {"state": "committed", "commitUser": "x", "instances": {}}}, **TAIL,
            "commitTimerSessionName": NAME, "commitTimerExpireTime": 1.0}
    t = _timer_fail_transport(live)
    r = push_config(t, "leaf1", CFG, **kw())
    assert r.status == "failed" and "commit timer running" in r.message and "rolls back at expiry" in r.message
    assert ABORT not in t.calls


def test_timer_gone_after_failed_call_reports_not_listed():
    r = push_config(_timer_fail_transport(EMPTY), "leaf1", CFG, **kw())
    assert r.status == "failed" and "not listed" in r.message


def test_other_sessions_timer_does_not_count_as_ours():
    # negative control for the old fail-open check: a committed entry alone (no top-level key) never means timer
    from lab.day2 import push as mod
    assert mod._timer_session(TIMER) == "p4"
    assert mod._timer_session(LOADED) == "" and mod._timer_session(EMPTY) == ""
    committed_no_key = {"sessions": TIMER["sessions"], **TAIL}
    assert mod._timer_session(committed_no_key) == ""


def test_final_end_terminator_is_accepted_but_inner_end_is_refused():
    from lab.day2.push import intended_lines
    cfg = "hostname X\nmanagement api http-commands\n   no shutdown\nend\n"
    assert intended_lines(cfg)[-1] == "   no shutdown"
    assert "end" in [ln.strip() for ln in intended_lines("hostname X\nend\nhostname Y\n")]


def test_final_end_negative_control():
    # Without the terminator rule, a running-config copy (ends with 'end') would be refused as session control.
    lines = [ln.rstrip() for ln in "hostname X\nend\n".splitlines() if ln.strip()]
    assert lines[-1] == "end"


RCF_CFG = (CFG + "router general\n   control-functions\n      code\n         function F() {\n"
           "            return true;\n         }\n         EOF\n!\nrouter bfd\n   multihop interval 300\n")


def test_rcf_code_block_is_one_command_with_input():
    #: EOS refuses `function F() {` sent as its own command; one input command instead.
    t = FakeTransport()
    assert push_config(t, "n1", RCF_CFG, **kw()).status == "pushed"
    load = t.calls[2][1]
    i = load.index("   control-functions")
    assert load[i + 1] == {"cmd": "code", "input": "function F() {\n   return true;\n}\nEOF\n"}
    assert load[i + 2:] == ["!", "router bfd", "   multihop interval 300", "end"]
    strs = [c.strip() for c in load if isinstance(c, str)]
    assert not any(c.startswith("function") or c in ("EOF", "code") for c in strs)


def test_rcf_code_block_without_eof_is_refused_before_load():
    t = FakeTransport()
    r = push_config(t, "n1", RCF_CFG.replace("         EOF\n", ""), **kw())
    assert r.status == "refused" and "no EOF" in r.message and t.calls == []


def test_rcf_body_line_named_like_session_control_is_not_refused():
    from lab.day2.push import load_commands
    cmds = load_commands(["code", "   exit", "EOF", "end"])
    assert cmds == [{"cmd": "code", "input": "exit\nEOF\n"}, "end"]


# ---- maintenance guard: a switch left drained (failed upgrade/drain, on-boot window) is never
# undrained by a Day-2 full replace; the push refuses it and loads nothing.
def _reads_only(t):
    return all(c in (LIST, MAINT_CMD) for c in t.calls)


@pytest.mark.parametrize("dry_run", [False, True])
def test_onboot_drained_switch_is_refused_and_nothing_loaded(dry_run):
    t = FakeTransport(maint=MAINT_ONBOOT)
    r = push_config(t, "leaf1", CFG, **kw(dry_run=dry_run))
    assert r.status == "refused", r
    assert "System" in r.message and "underMaintenance" in r.message and "on-boot" in r.message
    assert MAINT_CMD in t.calls and _reads_only(t)


def test_any_unit_not_active_is_refused_and_named():
    maint = {"units": {"System": {"state": "active"}, "U1": {"state": "maintenanceModeEnter"}}}
    t = FakeTransport(maint=maint)
    r = push_config(t, "leaf1", CFG, **kw())
    assert r.status == "refused" and "U1" in r.message and "maintenanceModeEnter" in r.message
    assert "System" not in r.message and _reads_only(t)


@pytest.mark.parametrize("maint", [MAINT_ACTIVE, {"units": {}, "interfaces": {}, "vrfs": {}}])
def test_active_or_no_units_pushes_after_the_guard(maint):
    t = FakeTransport(maint=maint)
    assert push_config(t, "leaf1", CFG, **kw()).status == "pushed"
    assert t.calls[:3] == [LIST, MAINT_CMD, ("run", LOAD)]


@pytest.mark.parametrize("bad", [{}, {"units": []}, {"units": {"System": "active"}}, {"units": {"System": {}}}, []])
def test_unreadable_maintenance_reply_loads_nothing(bad):
    t = FakeTransport(maint=bad)
    r = push_config(t, "leaf1", CFG, **kw())
    assert r.status in ("failed", "refused") and "maintenance" in r.message and _reads_only(t)


def test_maintenance_read_error_loads_nothing():
    t = FakeTransport(fail_all={"show maintenance"})
    r = push_config(t, "leaf1", CFG, **kw())
    assert r.status == "failed" and "maintenance" in r.message and _reads_only(t)


def test_maintenance_blockers_parser():
    from lab.day2.push import maintenance_blockers
    assert maintenance_blockers(MAINT_ACTIVE) == [] and maintenance_blockers({"units": {}}) == []
    assert maintenance_blockers(MAINT_ONBOOT) == ["unit System is underMaintenance (on-boot maintenance)"]
    for bad in ({}, {"units": None}, "text", None, {"units": {"System": {"state": 1}}}):
        assert maintenance_blockers(bad) is None, bad
