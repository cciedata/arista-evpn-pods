"""No `unit System` stanza left after a maintenance ends.

cEOS 4.36.2F (raw replies in tests/fixtures/ceos-4.36.2F-maintenance-unitsys.txt; a lab bring-up saw it on 68 of 72 switches): after `maintenance / unit System /
quiesce` + `no quiesce` the running config keeps an empty `   unit System` stanza under `maintenance`, so running !=
render and the nightly drift report and Day-2 dry-runs flag every undrained switch. `maintenance / no unit System`
removes it (state stays active). Every line list that ends a maintenance with that pair ends with
`maintenance` / `   no unit System`: the playbook undrain (drain_lines undrain), the on-boot end (onboot_end_lines,
playbook and FAIL-1..3), and the FAIL-2 drain_remove. The upgrade's save_check (startup = running) runs after the
undrain, and the undrain itself fails on a `unit System` stanza left in the running config. Runs under pytest."""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
DR = ROOT / "ansible" / "roles" / "eos_drain"
UP = ROOT / "ansible" / "roles" / "eos_upgrade"
CAPS = ROOT / "tests" / "fixtures" / "ceos-4.36.2F-maintenance-unitsys.txt"
TAIL = ["maintenance", "   no unit System"]


def dr():
    spec = importlib.util.spec_from_file_location("eos_drain_unitsys_test", DR / "filter_plugins" / "eos_drain.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def caps() -> dict:
    out, key = {}, None
    for line in CAPS.read_text().splitlines():
        m = re.match(r"^### \[([\w-]+)\] (.+)$", line)
        if m:
            key = m.group(1)
            out[key] = []
        elif key:
            out[key].append(line)
    return {k: "\n".join(v) + "\n" for k, v in out.items()}


def tasks(p: Path):
    def walk(ts):
        for t in ts or []:
            yield t
            for k in ("block", "rescue", "always"):
                yield from walk(t.get(k))
    return list(walk(yaml.safe_load(p.read_text())))


def test_stanza_finder_on_the_recorded_replies():
    m, c = dr(), caps()
    assert m.unit_system_left(c["after-pair"]) == ["   unit System"]
    for k in ("rendered", "after-no-unit", "after-default"):
        assert m.unit_system_left(c[k]) == [], k
    assert m.unit_system_left("maintenance\n   unit System\n      quiesce\n") == ["   unit System"]
    assert m.unit_system_left("router bgp 1\n   unit System\n") == []          # only under maintenance
    assert "eos_unit_system_left" in m.FilterModule().filters()
    after = json.loads(c["after-e-units"])                          # state stays active, on-boot off
    assert m.onboot_info(after)["state"] == "off" and m.onboot_info(after)["unit_state"] == "active"


def test_every_pair_ending_removes_the_stanza():
    m = dr()
    assert m.onboot_end_lines("end") == ["maintenance", "   unit System", "      quiesce", "      no quiesce", *TAIL]
    und = m.drain_lines("undrain", 65101, "UPG-X", 2)
    assert und[:3] == ["maintenance", "   unit System", "      no quiesce"] and und[-2:] == TAIL
    assert "   no unit System" not in m.drain_lines("drain", 65101, "UPG-X", 2)
    lab = yaml.safe_load((ROOT / "lab" / "fullab" / "failover_lab.yml").read_text())
    assert lab["drain_remove"][-2:] == TAIL and m.drain_lines("undrain", 65101, lab["drain_marker"], 2) == \
        lab["drain_remove"]


def test_fail_rows_push_the_tail():
    import test_onboot_undrain as T
    from lab.fullab import failover as V
    c, t, mt = T.Clock(), T.FakeT(after=2), T.FakeMeter()
    rec = V.onboot_undrain(t, V.load_lab(), mt, T.summ(0), now=c.now, sleep=c.sleep)
    assert rec["ok"] and t.pushed[0][-3:] == [*TAIL, "end"]


def test_undrain_fails_on_a_stanza_left_and_upgrade_checks_startup_equals_running():
    ts = tasks(DR / "tasks" / "undrain.yml")
    names = [t.get("name") for t in ts]
    chk = next(t for t in ts if "eos_unit_system_left" in json.dumps(t))
    assert chk.get("ansible.builtin.fail") and "eos_undrain_running" in json.dumps(chk)
    assert names.index("Read the running config") < names.index(chk["name"])
    main = tasks(UP / "tasks" / "main.yml")
    mn = [t.get("name") for t in main]
    assert mn.index("Undrain") < mn.index("Save and compare startup with running")
    sc = json.dumps(yaml.safe_load((UP / "tasks" / "save_check.yml").read_text()))
    assert "show running-config diffs" in sc and "stdout[2]" in sc and "eos_config_diff" in sc  # both checks kept
