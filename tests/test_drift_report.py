"""Nightly drift report (lab/day2/drift.py): render every device from Infrahub, dry-run it against
the running config through the OPS-4 code path (lab/day2/push.py push_config, dry_run, via nornir_run.make_push_one),
report per switch, push the counts to the Pushgateway; the systemd units come from FabricDesign.drift_report.
Offline: scripted transports, renders and openers; every design value is a sentinel of tests/test_monitoring.py."""
from __future__ import annotations

import json
import urllib.error

import pytest

from lab.day2 import drift
from lab.day2.push import PushResult
from lab.eos_transport import TransportError
from monitoring.design import monitoring_addresses, parse_design
from tests.test_monitoring import OOB, SENTINEL, node, reply_for

CFG = ("hostname {n}\n!\nmanagement api http-commands\n   no shutdown\ninterface Loopback0\n   description intended\n"
       "   ip address 10.0.0.1/32\nend\n")
DRIFT_DIFF = ("--- system:/running-config\n+++ session:/x\n@@ -5,3 +5,3 @@ interface Loopback0\n"
              "-   description manual\n+   description intended\n")
EMPTY = {"sessions": {}, "maxSavedSessions": 1, "maxOpenSessions": 5}


@pytest.fixture(scope="module")
def d():
    return parse_design(reply_for(SENTINEL, OOB))


# `show maintenance | json` of an active cEOS 4.36.2F switch (raw, tests/fixtures/ceos-4.36.2F-maintenance-boot.txt
# [active]): no units; the Day-2 push guard reads it before loading
MAINT_ACTIVE = {"units": {}, "interfaces": {}, "vrfs": {}, "warnings": ["Maintenance Mode is disabled."]}


class Fabric:
    """A fake eAPI fabric: per node a session diff, or down (every call raises)."""

    def __init__(self, diffs: dict[str, str], down=()):
        self.diffs, self.down, self.calls = diffs, set(down), []

    def run(self, node, cmds, fmt="json"):
        self.calls.append((node, [c if isinstance(c, str) else c["cmd"] for c in cmds]))
        if node in self.down:
            raise TransportError(f"{node}: connection refused")
        if cmds == ["show configuration sessions"]:
            return [EMPTY]
        if cmds == ["show maintenance"]:
            return [MAINT_ACTIVE]
        return [{} for _ in cmds]

    def eos_text(self, node, cmd):
        self.calls.append((node, [cmd]))
        if node in self.down:
            raise TransportError(f"{node}: connection refused")
        return 0, self.diffs.get(node, "")


def run(tmp_path, d, fabric, renders, nodes=("A", "B", "C")):
    def render(n):
        r = renders.get(n, CFG.format(n=n))
        if isinstance(r, Exception):
            raise r
        return r
    return drift.drift_run(list(nodes), render, fabric, session_prefix="qday2", commit_timer="00:01:00",
                           workers=d["drift_report"]["max_workers"], intended_dir=tmp_path / "intended")


def test_no_change_drift_and_unknown_per_switch(tmp_path, d):
    rows = run(tmp_path, d, Fabric({"B": DRIFT_DIFF}, down={"C"}), {})
    by = {r["device"]: r for r in rows}
    assert [r["device"] for r in rows] == ["A", "B", "C"]
    assert by["A"]["status"] == "no_change" and by["A"]["changes"] == []
    assert by["B"]["status"] == "drift"
    assert by["B"]["changes"] == [{"section": "interface Loopback0", "sign": "-", "line": "description manual"},
                                  {"section": "interface Loopback0", "sign": "+", "line": "description intended"}]
    assert by["C"]["status"] == "unknown" and "connection refused" in by["C"]["detail"]  # fail closed


def test_render_failure_and_refusal_are_unknown_never_no_change(tmp_path, d):  # fail closed
    renders = {"A": RuntimeError("render leaf_config A rc 1"), "B": "hostname B\nend\n"}  # B: no eAPI block -> refused
    by = {r["device"]: r for r in run(tmp_path, d, Fabric({}), renders)}
    assert by["A"]["status"] == "unknown" and "render" in by["A"]["detail"]
    assert by["B"]["status"] == "unknown" and by["B"]["push_status"] == "refused"
    assert by["C"]["status"] == "no_change"


def test_vault_marker_without_vault_is_unknown(tmp_path, d):  # fail closed: never diffs a config with the marker
    by = {r["device"]: r for r in run(tmp_path, d, Fabric({}), {"A": CFG.format(n="A") + "__VAULT_INCLUDE_AAA_SECRETS__\n"})}
    assert by["A"]["status"] == "unknown"


def test_every_status_other_than_dry_run_and_no_change_is_unknown():
    for s in ("failed", "refused", "unknown-check-session", "rolled-back-pending", "pushed", "not-started", "x"):
        assert drift.classify(PushResult("n", s, message="m"))["status"] == "unknown", s
    done = {"session": "s1", "message": "session s1 aborted"}
    assert drift.classify(PushResult("n", "no-change", **done))["status"] == "no_change"
    assert drift.classify(PushResult("n", "dry-run", diff=DRIFT_DIFF, **done))["status"] == "drift"
    # a dry-run without a diff (should not happen) is not a clean switch
    assert drift.classify(PushResult("n", "dry-run", diff="", **done))["status"] == "unknown"


def test_read_only_never_commits(tmp_path, d):
    f = Fabric({"A": DRIFT_DIFF, "B": DRIFT_DIFF})
    run(tmp_path, d, f, {})
    sent = [c for _, cmds in f.calls for c in cmds]
    assert any(c.startswith("configure session qday2-") for c in sent)
    assert all(c.endswith(" abort") for c in sent if c.startswith("configure session ") and len(c.split()) == 4)
    assert not any("commit" in c for c in sent)


def test_read_only_guard_refuses_a_commit():  # negative control for the guard itself
    g = drift.ReadOnly(Fabric({}))
    with pytest.raises(TransportError, match="read-only"):
        g.run("A", ["configure session x", "commit timer 00:01:00"])
    with pytest.raises(TransportError, match="read-only"):
        g.run("A", ["configure session x commit"])
    with pytest.raises(TransportError, match="read-only"):
        g.run("A", ["write memory"])
    assert g.run("A", ["show configuration sessions"]) == [EMPTY]


def test_report_summary_and_counts(tmp_path, d):
    rows = run(tmp_path, d, Fabric({"B": DRIFT_DIFF}, down={"C"}), {})
    rep = drift.report(rows, site="QS1")
    assert rep["counts"] == {"no_change": 1, "drift": 1, "unknown": 1}
    text = drift.summary_text(rep)
    assert "drift 1" in text and "unknown 1" in text and "no_change 1" in text
    assert "B" in text and "- description manual" in text and "C" in text
    json.dumps(rep)  # serialisable


def test_metrics_come_from_the_design(d):
    rep = drift.report([{"device": "A", "status": "drift"}, {"device": "B", "status": "unknown"}], site="QS1")
    body = drift.exposition(rep, d)
    e = d["drift_report"]
    assert f'{e["metric"]}{{{e["status_label"]}="drift"}} 1' in body
    assert f'{e["metric"]}{{{e["status_label"]}="unknown"}} 1' in body
    assert f'{e["metric"]}{{{e["status_label"]}="no_change"}} 0' in body  # every status, also at zero


def test_push_url_is_the_pushgateway_slot(d):
    url = drift.push_url(d, "QS1")
    host = monitoring_addresses(d, "QS1")["pushgateway"]
    assert url == f"http://{host}:{d['drift_report']['listen_port']}/metrics/job/{d['drift_report']['job_name']}"


class Opener:
    def __init__(self, fail=False):
        self.fail, self.reqs = fail, []

    def open(self, req, timeout):
        self.reqs.append((req, timeout))
        if self.fail:
            raise urllib.error.URLError("refused")
        class R:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
        return R()


def test_push_metrics_put_and_failure(d):
    o = Opener()
    drift.push_metrics("http://h:1/metrics/job/j", "x 1\n", "13s", opener=o)
    req, timeout = o.reqs[0]
    assert req.get_method() == "PUT" and timeout == 13 and req.data == b"x 1\n"
    with pytest.raises(drift.DriftError, match="push"):
        drift.push_metrics("http://h:1/metrics/job/j", "x 1\n", "13s", opener=Opener(fail=True))


def test_transform_from_the_device_groups():
    defs = [{"targets": "qleaf-targets", "transformation": "qleaf_config"},
            {"targets": "qspine-targets", "transformation": "qspine_config"}]
    assert drift.transform_for("A", ["all", "qleaf-targets"], defs) == "qleaf_config"
    with pytest.raises(drift.DriftError, match="no artifact"):
        drift.transform_for("A", ["all"], defs)
    with pytest.raises(drift.DriftError, match="more than one"):
        drift.transform_for("A", ["qleaf-targets", "qspine-targets"], defs)


def test_systemd_units_from_the_design(d):
    units = drift.systemd_units(d, workdir="/srv/qrepo", env_file="/etc/qdrift.env", python="/usr/bin/python3",
                                run_args=["--site", "QS1", "--out-dir", "/var/lib/qdrift"])
    e = d["drift_report"]
    timer, service = units[f"{e['unit_name']}.timer"], units[f"{e['unit_name']}.service"]
    assert f"OnCalendar={e['schedule']}" in timer and f"RandomizedDelaySec={e['randomized_delay']}" in timer
    assert "Persistent=true" in timer and f"Unit={e['unit_name']}.service" in timer
    assert "Type=oneshot" in service and f"TimeoutStartSec={e['run_timeout']}" in service
    assert "EnvironmentFile=/etc/qdrift.env" in service and "WorkingDirectory=/srv/qrepo" in service
    assert "ExecStart=/usr/bin/python3 -m lab.day2.drift run --site QS1 --out-dir /var/lib/qdrift" in service
    assert "Environment=PYTHONPATH=/srv/qrepo" in service


def test_systemd_units_refuse_a_newline_in_an_argument(d):  # negative control: no unit injection
    with pytest.raises(drift.DriftError):
        drift.systemd_units(d, workdir="/srv/q\nExecStartPre=/bin/sh", env_file="/e", python="/p", run_args=[])


def node_with_groups(name, groups, **kw):
    n = node(name, **kw)
    n["node"]["member_of_groups"] = {"edges": [{"node": {"name": {"value": g}}} for g in groups]}
    return n


def test_main_run_end_to_end(tmp_path, d, monkeypatch, capsys):
    p = d["monitoring_platform"]
    edges = [node_with_groups("QS-L1", ["qleaf-targets"], site="QS1", platform=p),
             node_with_groups("QS-L2", ["qleaf-targets"], site="QS1", addr="10.0.0.2/24", platform=p),
             node_with_groups("QS-L3", ["qleaf-targets"], site="QS1", addr="10.0.0.3/24", platform=p)]
    defs = [{"targets": "qleaf-targets", "transformation": "qleaf_config"}]
    f = Fabric({"QS-L2": DRIFT_DIFF}, down={"QS-L3"})
    o = Opener()
    rc = drift.run_site(d, {"day2_session_prefix": "qday2", "day2_commit_timer": "00:01:00"}, edges, defs, "QS1",
                        tmp_path / "out", render=lambda n, t: CFG.format(n=n), transport=f, opener=o)
    assert rc == 0
    rep = json.loads((tmp_path / "out" / drift.REPORT_FILE).read_text())
    assert rep["counts"] == {"no_change": 1, "drift": 1, "unknown": 1}
    assert (tmp_path / "out" / drift.SUMMARY_FILE).read_text().startswith("drift report")
    assert o.reqs and b'="unknown"} 1' in o.reqs[0][0].data
    rc = drift.run_site(d, {"day2_session_prefix": "qday2", "day2_commit_timer": "00:01:00"}, edges, defs, "QS1",
                        tmp_path / "out2", render=lambda n, t: CFG.format(n=n), transport=f, opener=Opener(fail=True))
    assert rc == 1 and (tmp_path / "out2" / drift.REPORT_FILE).is_file()  # report kept, push failure is an exit 1


def test_drift_query_carries_the_monitoring_fields_and_groups():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    strip = lambda t: [ln.strip() for ln in t.splitlines() if ln.strip() and not ln.lstrip().startswith(("#", "query"))]
    mon = strip((root / "queries" / "monitoring_devices.gql").read_text())
    dr = strip(drift.DEVICES_QUERY_FILE.read_text())
    assert [x for x in dr if "member_of_groups" not in x] == mon and any("member_of_groups" in x for x in dr)


class AbortFails(Fabric):
    """The session loads and diffs, but `configure session X abort` raises: the session may still be pending."""

    def run(self, node, cmds, fmt="json"):
        if any(isinstance(c, str) and c.startswith("configure session ") and c.endswith(" abort") for c in cmds):
            self.calls.append((node, list(cmds)))
            raise TransportError(f"{node}: abort timed out")
        return super().run(node, cmds, fmt)


def test_failed_abort_is_unknown_never_no_change_or_drift(tmp_path, d):  # fail closed
    by = {r["device"]: r for r in run(tmp_path, d, AbortFails({"B": DRIFT_DIFF}), {})}
    assert by["A"]["status"] == "unknown" and "ABORT FAILED" in by["A"]["detail"]  # was no_change
    assert by["B"]["status"] == "unknown" and "ABORT FAILED" in by["B"]["detail"]  # was drift
    assert by["B"]["changes"]  # the diff lines are still reported


def test_classify_needs_the_abort_confirmation():
    ok = drift.classify(PushResult("n", "no-change", session="s1", message="session s1 aborted"))
    assert ok["status"] == "no_change"
    for msg in ("ABORT FAILED, session s1 may still be pending", "", "session s2 aborted"):
        assert drift.classify(PushResult("n", "no-change", session="s1", message=msg))["status"] == "unknown", msg
        assert drift.classify(PushResult("n", "dry-run", diff=DRIFT_DIFF, session="s1",
                                         message=msg))["status"] == "unknown", msg
