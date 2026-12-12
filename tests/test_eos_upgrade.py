"""Offline tests for the EOS upgrade and drain playbooks (ansible/eos-upgrade.yml, ansible/drain.yml).

ansible-core is not needed: the pure logic lives in the roles' filter plugins and is imported from their files; the
task files are checked by static rules, each with a negative control on a mutated copy. The syntax check runs only
when ansible-playbook is installed."""
from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
ANSIBLE = ROOT / "ansible"
UP_ROLE = ANSIBLE / "roles" / "eos_upgrade"
DR_ROLE = ANSIBLE / "roles" / "eos_drain"
HAVE_ANSIBLE = importlib.util.find_spec("ansible") is not None and shutil.which("ansible-playbook") is not None
SHA = "ab" * 64


def plugin(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem + "_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def up():
    return plugin(UP_ROLE / "filter_plugins" / "eos_upgrade.py")


def dr():
    return plugin(DR_ROLE / "filter_plugins" / "eos_drain.py")


def load(p: Path):
    return yaml.safe_load(p.read_text())


def walk(tasks):
    for t in tasks or []:
        yield t
        for k in ("block", "rescue", "always"):
            yield from walk(t.get(k))


# ---------------------------------------------------------------- real cEOS 4.36.2F captures
CAPTURES = ROOT / "tests" / "fixtures" / "ceos-4.36.2F-maintenance-boot.txt"


def captures() -> dict:
    """{(state, command): text} from the capture file (### [state] command headers)."""
    import re as _re
    out, key = {}, None
    for line in CAPTURES.read_text().splitlines():
        m = _re.match(r"^### \[(\w+)\] (.+)$", line)
        if m:
            key = (m.group(1), m.group(2).strip())
            out[key] = []
        elif key:
            out[key].append(line)
    return {k: "\n".join(v).strip() + "\n" for k, v in out.items()}


def cap(state: str, cmd: str):
    """A captured reply; JSON commands are parsed (the play reads them with output: json)."""
    import json as _json
    text = captures()[(state, cmd)]
    return _json.loads(text) if cmd.endswith("| json") else text


def changing(kind: str) -> dict:
    """The drained capture with System in a transition state; maintenanceModeEnter is in the captured history."""
    import copy as _copy
    d = _copy.deepcopy(cap("drained", "show maintenance | json"))
    d["units"]["System"]["state"] = kind
    return d


# ---------------------------------------------------------------- step 1: image check
def test_sha512_is_read_from_verify_output():
    m = up()
    real = cap("boot", "verify /sha512 flash:startup-config")
    assert real.startswith("verify /sha512 (flash:startup-config) = ")
    assert m.sha512_from_verify(real) == real.split("= ")[1].strip()
    assert m.sha512_from_verify(f"verify /sha512 (flash:EOS-x.swi) = {SHA.upper()}\n") == SHA
    assert m.sha512_from_verify("% Error verifying flash:EOS-x.swi (No such file or directory)") is None
    assert m.sha512_from_verify(f"{SHA}\n{'cd' * 64}") is None          # two digests: ambiguous, never a match


def test_image_check_passes_only_a_present_image_with_the_design_checksum():
    m = up()
    ok = m.image_problems(image="EOS-x.swi", sha512=SHA, verify_text=f"verify /sha512 (flash:EOS-x.swi) = {SHA}",
                          version="4.36.1F", target_version="4.36.2F")
    assert ok == []
    bad = m.image_problems(image="EOS-x.swi", sha512=SHA, verify_text=f"= {'cd' * 64}", version="4.36.1F",
                           target_version="4.36.2F")
    assert any("checksum" in p for p in bad)
    gone = m.image_problems(image="EOS-x.swi", sha512=SHA, verify_text="% Error: No such file", version="4.36.1F",
                            target_version="4.36.2F")
    assert any("not on flash" in p for p in gone)


def test_image_check_refuses_missing_design_values():
    m = up()
    for kw in ({"image": ""}, {"sha512": ""}, {"sha512": "abc"}, {"target_version": ""}, {"image": "../x.swi"}):
        args = dict(image="EOS-x.swi", sha512=SHA, verify_text=f"= {SHA}", version="4.36.1F", target_version="4.36.2F")
        args.update(kw)
        assert m.image_problems(**args), kw


def test_already_on_target_version_is_reported_not_failed():
    m = up()
    assert m.on_target("4.36.2F", "4.36.2F") is True
    assert m.on_target("4.36.2F-12345.4362F (engineering build)", "4.36.2F") is False
    assert m.on_target("4.36.1F", "4.36.2F") is False


# ---------------------------------------------------------------- step 2: drain / undrain
OK_HEALTH = {h: [] for h in ("dc1-pod01-s1", "dc1-pod01-s2", "dc1-pod01-s3", "dc1-pod01-l1", "dc1-pod01-l2")}
HOSTS = {
    "dc1-pod01-s1": {"pod": "dc1-pod01", "role": "pod_spine", "pair": ""},
    "dc1-pod01-s2": {"pod": "dc1-pod01", "role": "pod_spine", "pair": ""},
    "dc1-pod01-s3": {"pod": "dc1-pod01", "role": "pod_spine", "pair": ""},
    "dc1-pod01-l1": {"pod": "dc1-pod01", "role": "leaf", "pair": "dc1-pod01-lp1"},
    "dc1-pod01-l2": {"pod": "dc1-pod01", "role": "leaf", "pair": "dc1-pod01-lp1"},
    "dc1-pod02-s1": {"pod": "dc1-pod02", "role": "pod_spine", "pair": ""},
}


def test_guard_peers_are_the_pair_partner_and_the_same_pod_spines():
    m = dr()
    assert m.guard_peers("dc1-pod01-l1", HOSTS) == ["dc1-pod01-l2"]
    assert m.guard_peers("dc1-pod01-s1", HOSTS) == ["dc1-pod01-s2", "dc1-pod01-s3"]


def test_guard_refuses_a_drained_pair_partner():
    m = dr()
    assert m.drain_guard("dc1-pod01-l1", HOSTS, {"dc1-pod01-l2": "drained"}, 1, OK_HEALTH)
    assert m.drain_guard("dc1-pod01-l1", HOSTS, {"dc1-pod01-l2": "changing"}, 1, OK_HEALTH)
    assert m.drain_guard("dc1-pod01-l1", HOSTS, {"dc1-pod01-l2": "unknown"}, 1, OK_HEALTH)   # unreadable = refuse
    assert m.drain_guard("dc1-pod01-l1", HOSTS, {"dc1-pod01-l2": "active"}, 1, OK_HEALTH) == []


def test_guard_caps_drained_spines_per_pod_at_the_design_count():
    m = dr()
    st = {"dc1-pod01-s2": "drained", "dc1-pod01-s3": "active"}
    assert m.drain_guard("dc1-pod01-s1", HOSTS, st, 1, OK_HEALTH)            # 1 drained + this one > 1
    assert m.drain_guard("dc1-pod01-s1", HOSTS, st, 2, OK_HEALTH) == []      # 2 allowed
    assert m.drain_guard("dc1-pod01-s1", HOSTS, {"dc1-pod01-s2": "active", "dc1-pod01-s3": "active"}, 1, OK_HEALTH) == []
    assert m.drain_guard("dc1-pod01-s1", HOSTS, st, None, OK_HEALTH)         # no design value: refuse
    assert m.drain_guard("dc1-pod01-s1", HOSTS, st, 0, OK_HEALTH)


def test_guard_refuses_a_host_without_pod_or_role():
    m = dr()
    hosts = dict(HOSTS, x={"pod": "", "role": "leaf", "pair": ""})
    assert m.drain_guard("x", hosts, {}, 1)


# ---- drain role task structure
def names(tasks):
    return [t.get("name") for t in walk(tasks)]


def drain_order_problems(tasks) -> list[str]:
    """Guard before the drain push; the push is a configure session that commits; a drain that does not finish is
    undrained and fails the host."""
    n, bad = names(tasks), []
    need = ["Refuse when draining would break the pair or spine rule", "Drain through a configure session",
            "Wait until unit System is Under maintenance"]
    for x in need:
        if x not in n:
            bad.append(f"missing task {x!r}")
    if bad:
        return bad
    if not n.index(need[0]) < n.index(need[1]) < n.index(need[2]):
        bad.append("guard, push, wait out of order")
    push = next(t for t in walk(tasks) if t.get("name") == need[1])
    cmds = str(push.get("ansible.builtin.uri", {}).get("body", {}).get("params", {}).get("cmds", ""))
    if "configure session" not in cmds or "'commit'" not in cmds:
        bad.append("drain push is not a committed configure session")
    blk = next((t for t in tasks if "block" in t and need[2] in names(t["block"])), None)
    if blk is None or "rescue" not in blk:
        bad.append("wait has no rescue")
    else:
        r = str(blk["rescue"])
        if "eos_undrain" not in r and "undrain" not in r:
            bad.append("rescue does not undrain")
        if "ansible.builtin.fail" not in r:
            bad.append("rescue does not fail the host")
    return bad


def test_drain_tasks_guard_push_wait_and_undrain_on_timeout():
    assert drain_order_problems(load(DR_ROLE / "tasks" / "drain.yml")) == []


def test_drain_order_rule_catches_mutations():
    import copy
    t = load(DR_ROLE / "tasks" / "drain.yml")
    m1 = [x for x in copy.deepcopy(t) if x.get("name") != "Refuse when draining would break the pair or spine rule"]
    assert drain_order_problems(m1)
    m2 = copy.deepcopy(t)
    for x in m2:
        x.pop("rescue", None)
    assert drain_order_problems(m2)


def test_undrain_tasks_wait_for_active_and_check_the_marker_is_gone():
    t = load(DR_ROLE / "tasks" / "undrain.yml")
    n = names(t)
    assert "Undrain through a configure session" in n
    assert n.index("Undrain through a configure session") < n.index("Wait until unit System is Not Under maintenance")
    assert "Fail when a drain line is left in the running config" in n


def test_drain_role_has_no_design_defaults():
    d = load(DR_ROLE / "defaults" / "main.yml") or {}
    for k in ("eos_drain_asn", "eos_drain_timeout_s", "eos_drain_poll_s", "eos_drain_max_spines",
              "eos_drain_session_prefix"):
        assert k not in d, k
    text = "".join(yaml.safe_dump(load(p)) for p in (DR_ROLE / "tasks").glob("*.yml"))   # task content, no comments
    for literal in ("LAB-DRAIN", "quiesce", "65", "180"):
        assert literal not in text, literal                    # lines and values come from the lab file / Infrahub


def play_problems(play: dict, hosts_var: str) -> list[str]:
    bad = []
    if play.get("connection") != "ansible.netcommon.httpapi":
        bad.append("not httpapi")
    if play.get("max_fail_percentage") != 0 or play.get("any_errors_fatal") is not True:
        bad.append("does not stop at the first failure")
    if hosts_var not in str(play.get("hosts")):
        bad.append("hosts not from a variable")
    return bad


def test_drain_play_one_switch_at_a_time_and_stops_on_failure():
    play = load(ANSIBLE / "drain.yml")[0]
    assert play["serial"] == 1
    assert play_problems(play, "eos_drain_hosts_pattern") == []
    assert play["roles"] == ["eos_drain"]


def test_play_rule_catches_mutations():
    play = load(ANSIBLE / "drain.yml")[0]
    assert play_problems(dict(play, max_fail_percentage=10), "eos_drain_hosts_pattern")
    assert play_problems({k: v for k, v in play.items() if k != "any_errors_fatal"}, "eos_drain_hosts_pattern")
    assert play_problems(dict(play, hosts="all"), "eos_drain_hosts_pattern")


# ---------------------------------------------------------------- step 3: upgrade + reload
def test_boot_config_must_point_at_the_design_image():
    m = up()
    real = cap("boot", "show boot-config | json")
    assert real["softwareImage"] == "(not set)"
    assert m.boot_problems(real, "EOS-x.swi")                          # cEOS capture: not set, refuses
    assert m.boot_problems({"softwareImage": "flash:/EOS-x.swi"}, "EOS-x.swi") == []
    assert m.boot_problems({"softwareImage": "flash:EOS-x.swi"}, "EOS-x.swi") == []
    assert m.boot_problems({"softwareImage": "flash:/EOS-old.swi"}, "EOS-x.swi")
    assert m.boot_problems({}, "EOS-x.swi")


def test_reload_steps_in_order():
    t = load(UP_ROLE / "tasks" / "upgrade.yml")
    n = names(t)
    order = ["Set boot system to the design image", "Save the config (boot system and the drain lines)",
             "Check the boot-config", "Reload", "Wait until the eAPI port closes (reload started)",
             "Wait until the eAPI port opens again", "Wait until eAPI answers with the target version"]
    assert all(x in n for x in order), [x for x in order if x not in n]
    assert [n.index(x) for x in order] == sorted(n.index(x) for x in order)
    wait = next(x for x in walk(t) if x.get("name") == order[-1])
    assert "eos_upgrade_reload_timeout_s" in str(wait.get("retries")) and "eos_upgrade_target_version" in str(wait.get("until"))


# ---------------------------------------------------------------- step 4: verify
def summ(peers: dict, vrf="default"):
    return {"vrfs": {vrf: {"peers": {ip: {"peerState": st, "prefixReceived": n} for ip, (st, n) in peers.items()}}}}


def test_bgp_sessions_all_established_and_none_lost():
    m = up()
    pre = [summ({"10.0.0.1": ("Established", 5), "10.0.0.2": ("Established", 5)})]
    assert m.bgp_problems(pre, pre) == []
    down = [summ({"10.0.0.1": ("Established", 5), "10.0.0.2": ("Active", 0)})]
    assert any("10.0.0.2" in p for p in m.bgp_problems(pre, down))
    lost = [summ({"10.0.0.1": ("Established", 5)})]
    assert any("missing" in p for p in m.bgp_problems(pre, lost))
    assert m.bgp_problems(pre, [{"no": "vrfs"}])                      # unreadable reply never passes


def test_bgp_session_in_another_vrf_counts():
    m = up()
    pre = [summ({"10.1.0.1": ("Established", 1)}, vrf="TRANSIT")]
    assert m.bgp_problems(pre, [summ({"10.1.0.1": ("Idle", 0)}, vrf="TRANSIT")])


def test_evpn_route_count_back_to_the_pre_upgrade_count():
    m = up()
    pre = summ({"10.0.0.1": ("Established", 84), "10.0.0.2": ("Established", 86)})
    assert m.evpn_received(pre) == 170
    assert m.evpn_problems(pre, summ({"10.0.0.1": ("Established", 84), "10.0.0.2": ("Established", 86)})) == []
    assert m.evpn_problems(pre, summ({"10.0.0.1": ("Established", 84), "10.0.0.2": ("Established", 80)}))
    assert m.evpn_problems(pre, {"vrfs": {}})                           # zero after, 170 before
    assert m.evpn_problems({"vrfs": {}}, {"vrfs": {}})                  # no routes before: nothing to compare, refuse


ALERT = {"labels": {"alertname": "bgp_session_down", "source": "dc1-pod01-s1", "peer": "10.0.0.2"}, "state": "firing"}


def test_no_new_firing_alerts():
    m = up()
    pre = {"status": "success", "data": {"alerts": [ALERT]}}
    assert m.new_alerts(pre, pre) == []
    new = {"labels": dict(ALERT["labels"], peer="10.0.0.3"), "state": "firing"}
    post = {"status": "success", "data": {"alerts": [ALERT, new]}}
    assert len(m.new_alerts(pre, post)) == 1
    pend = {"labels": dict(ALERT["labels"], peer="10.0.0.4"), "state": "pending"}
    assert m.new_alerts(pre, {"status": "success", "data": {"alerts": [ALERT, pend]}}) == []
    assert m.new_alerts(pre, {"status": "error"})                      # unreadable = a problem


def test_startup_equals_running_ignores_only_the_header_comments():
    m = up()
    run = "! Command: show running-config\n! device: s1 (cEOS, EOS-4.36.2F)\n!\nhostname s1\nboot system flash:x.swi\n"
    st = "! Startup-config last modified at Sun Nov  1 18:00:00 2026 by admin\n! device: s1 (cEOS, EOS-4.36.2F)\n!\nhostname s1\nboot system flash:x.swi\n"
    assert m.config_diff(run, st) == []
    assert m.config_diff(run, st.replace("hostname s1", "hostname s9"))
    assert m.config_diff(run, "")


def test_verify_commands_are_the_lab_check_commands():
    v = load(UP_ROLE / "vars" / "main.yml")
    src = (ROOT / "lab" / "checks" / "eos_checks.py").read_text()
    cmds = [c["command"] for c in v["eos_upgrade_bgp_commands"]]
    assert all(c in src for c in cmds)
    assert cmds[v["eos_upgrade_evpn_index"]] == "show bgp evpn summary"


def verify_problems(tasks) -> list[str]:
    """Every wait is bounded by the design verify timeout and followed by a fail on its result."""
    bad, ts = [], list(walk(tasks))
    waits = [t for t in ts if "until" in t]
    if len(waits) < 2:
        return ["expected a BGP/EVPN wait and an alerts wait"]
    for w in waits:
        if "eos_upgrade_verify_timeout_s" not in str(w.get("retries")):
            bad.append(f"{w['name']}: not bounded by eos_upgrade_verify_timeout_s")
        reg = w.get("register")
        if not any("ansible.builtin.fail" in t and f"{reg} is failed" in str(t.get("when")) for t in ts):
            bad.append(f"{w['name']}: no fail on {reg}")
    return bad


def test_verify_waits_are_bounded_and_fail_the_host():
    assert verify_problems(load(UP_ROLE / "tasks" / "verify.yml")) == []


def test_verify_rule_catches_mutations():
    import copy
    t = load(UP_ROLE / "tasks" / "verify.yml")
    m1 = copy.deepcopy(t)
    m1[0]["retries"] = 3
    assert verify_problems(m1)
    m2 = [x for x in copy.deepcopy(t) if x.get("name") != "Fail when a new alert is firing"]
    assert verify_problems(m2)


def test_snapshot_refuses_an_unhealthy_start_and_save_check_compares_startup_to_running():
    snap = names(load(UP_ROLE / "tasks" / "snapshot.yml"))
    assert "Refuse when the pre-upgrade state is not healthy" in snap
    sc = load(UP_ROLE / "tasks" / "save_check.yml")
    assert names(sc)[0] == "Save the undrained config"
    assert "eos_config_diff" in str(sc) and "show running-config diffs" in str(sc[-1])   #


# ---------------------------------------------------------------- step 5: pod-by-pod order, stop on failure
ROLE_ORDER = ["leaf", "pod_spine"]


def test_guard_for_super_spines_groups_by_the_site_given_as_pod():
    m = dr()
    hosts = {"ss1a": {"pod": "dc1", "role": "super_spine", "pair": ""},
             "ss1b": {"pod": "dc1", "role": "super_spine", "pair": ""},
             "ss2a": {"pod": "dc2", "role": "super_spine", "pair": ""}}
    assert m.guard_peers("ss1a", hosts) == ["ss1b"]
    assert m.drain_guard("ss1a", hosts, {"ss1b": "drained"}, 1)
    assert m.drain_guard("ss2a", hosts, {"ss1b": "drained"}, 1) == []


def test_order_is_pod_by_pod_then_role_then_name():
    m = up()
    hosts = {k: v for k, v in HOSTS.items()}
    got = m.upgrade_order(hosts, ["dc1-pod02", "dc1-pod01"], ROLE_ORDER)
    assert got == ["dc1-pod02-s1", "dc1-pod01-l1", "dc1-pod01-l2", "dc1-pod01-s1", "dc1-pod01-s2", "dc1-pod01-s3"]


def test_order_refuses_unknown_pod_or_role_and_an_empty_run():
    m = up()
    with pytest.raises(ValueError, match="pod"):
        m.upgrade_order(HOSTS, ["dc1-pod09"], ROLE_ORDER)
    with pytest.raises(ValueError, match="role"):
        m.upgrade_order(HOSTS, ["dc1-pod01"], ["leaf"])          # pod_spine of pod01 has no place in the order
    with pytest.raises(ValueError):
        m.upgrade_order(HOSTS, [], ROLE_ORDER)
    with pytest.raises(ValueError, match="twice"):
        m.upgrade_order(HOSTS, ["dc1-pod01", "dc1-pod01"], ROLE_ORDER)


def upgrade_play_problems(plays) -> list[str]:
    bad = []
    if len(plays) != 2:
        return ["expected an order play and an upgrade play"]
    order, upg = plays
    if "add_host" not in str(order) or "eos_upgrade_order" not in str(order):
        bad.append("order play does not build the ordered group")
    if upg.get("serial") != 1:
        bad.append("upgrade play is not one switch at a time")
    bad += play_problems(upg, "eos_upgrade_ordered")
    return bad


def test_upgrade_play_orders_then_runs_one_switch_at_a_time_and_stops():
    assert upgrade_play_problems(load(ANSIBLE / "eos-upgrade.yml")) == []


def test_upgrade_play_rule_catches_mutations():
    import copy
    p = load(ANSIBLE / "eos-upgrade.yml")
    m1 = copy.deepcopy(p)
    m1[1]["serial"] = 2
    assert upgrade_play_problems(m1)
    m2 = copy.deepcopy(p)
    m2[1]["max_fail_percentage"] = 50
    assert upgrade_play_problems(m2)
    assert upgrade_play_problems(p[1:])


def test_upgrade_role_sequence():
    """image check, snapshot, drain, upgrade, verify, undrain, save check; dry run stops before the drain;
    a switch already on the target is skipped; a failure after the drain leaves it drained and fails the host."""
    t = load(UP_ROLE / "tasks" / "main.yml")
    flat = [str(x) for x in walk(t)]
    def at(s):
        return next(i for i, x in enumerate(flat) if s in x)
    seq = ["image_check.yml", "'Snapshot before the drain'", "tasks_from': 'drain'", "upgrade.yml", "verify.yml",
           "tasks_from': 'undrain'", "'Save and compare startup with running'"]
    idx = [at(s) for s in seq]
    assert idx == sorted(idx), idx
    assert at("eos_upgrade_on_target") < at("'Snapshot before the drain'")
    assert at("eos_upgrade_dry_run") < at("tasks_from': 'drain'")
    blk = next(x for x in t if "block" in x and "upgrade.yml" in str(x["block"]))
    assert "rescue" in blk and "left drained" in str(blk["rescue"]) and "ansible.builtin.fail" in str(blk["rescue"])


def test_upgrade_role_reads_maintenance_with_its_own_filter_name():
    """eos_drain's plugins are not loaded before include_role, so main.yml must use the upgrade role's filter."""
    m = up()
    assert m.upgrade_maintenance_state(cap("drained", "show maintenance | json")) == "drained"
    assert m.upgrade_maintenance_state(cap("active", "show maintenance | json")) == "active"
    text = (UP_ROLE / "tasks" / "main.yml").read_text()
    assert "eos_upgrade_maintenance_state" in text and "| eos_maintenance_state" not in text


# ---------------------------------------------------------------- inventory (built from Infrahub by lab/upgrade/inventory.py)
REQUIRED = ("eos_upgrade_image_name", "eos_upgrade_image_sha512", "eos_upgrade_target_version",
            "eos_upgrade_reload_timeout_s", "eos_upgrade_verify_timeout_s", "eos_upgrade_poll_s",
            "eos_upgrade_role_order", "eos_upgrade_alert_device_label", "eos_drain_session_prefix",
            "eos_drain_timeout_s", "eos_drain_traffic_timeout_s", "eos_drain_poll_s", "eos_drain_max_spines",
            "eos_drain_profile_name", "eos_drain_prepend_count")
PER_HOST = ("ansible_host", "eos_upgrade_prometheus_url", "eos_pod", "eos_role", "eos_pair", "eos_drain_asn",
            "eos_drain_neighbours", "eos_drain_own_prefixes")


def design_attrs() -> set:
    d = load(ROOT / "schemas" / "design.yml")
    return {a["name"] for n in d["nodes"] for a in n.get("attributes", []) + n.get("relationships", [])}


def role_inputs() -> set:
    """Every eos_upgrade_* / eos_drain_* variable the role tasks read that no task sets or registers."""
    import re
    globals()["re"] = re
    text = "".join(f.read_text() for r in (UP_ROLE, DR_ROLE) for f in (r / "tasks").glob("*.yml"))
    text += (ANSIBLE / "eos-upgrade.yml").read_text()
    used = set(re.findall(r"\b(eos_(?:upgrade|drain)_[a-z0-9_]+)\b", text))
    made = set()
    for r in (UP_ROLE, DR_ROLE):
        for f in list((r / "tasks").glob("*.yml")):
            for t in walk(load(f)):
                made |= set((t.get("ansible.builtin.set_fact") or {}).keys())
                made |= set((t.get("vars") or {}).keys())
                if t.get("register"):
                    made.add(t["register"])
        for sub in ("defaults", "vars"):
            f = r / sub / "main.yml"
            if f.exists():
                made |= set(load(f) or {})
    for t in walk(load(ANSIBLE / "eos-upgrade.yml")[0]["tasks"]):
        made |= set((t.get("ansible.builtin.set_fact") or {}).keys())
    made |= {"eos_upgrade_pods", "eos_upgrade_ordered", "eos_drain_hosts_pattern", "eos_upgrade_dry_run"}
    filters = set()
    for r in (UP_ROLE, DR_ROLE):
        for f in (r / "filter_plugins").glob("*.py"):
            filters |= set(re.findall(r'"(eos_[a-z0-9_]+)":', f.read_text()))
    return {u for u in used - made - filters if not u.endswith("_")}


def test_builder_output_carries_every_role_input():
    from lab.upgrade import inventory as I
    from tests.test_upgrade_inventory import URLS, design_row as drow, edges
    inv = I.build(edges(), drow(), prometheus_urls=URLS)
    sw = inv["all"]["children"]["switches"]
    have = set(sw["vars"]) | set(next(iter(sw["hosts"].values())))
    assert set(REQUIRED) <= set(sw["vars"]) and all(set(PER_HOST) <= set(h) for h in sw["hosts"].values())
    assert role_inputs() - have == set()


def test_role_input_rule_catches_an_input_the_builder_does_not_give():
    import copy
    from lab.upgrade import inventory as I
    from tests.test_upgrade_inventory import URLS, design_row as drow, edges
    inv = I.build(edges(), drow(), prometheus_urls=URLS)
    v = copy.deepcopy(inv["all"]["children"]["switches"]["vars"])
    v.pop("eos_drain_prepend_count")
    have = set(v) | set(PER_HOST)
    assert "eos_drain_prepend_count" in role_inputs() - have


def test_no_hand_typed_upgrade_inventory():
    assert not (ANSIBLE / "inventory.upgrade.example.yml").exists()


# ---------------------------------------------------------------- review fixes
def test_guard_refuses_a_paired_switch_whose_partner_is_not_in_the_inventory():
    m = dr()
    hosts = {"l1": {"pod": "p", "role": "leaf", "pair": "lp1"}}
    assert m.drain_guard("l1", hosts, {}, 1)


def test_bgp_problems_reports_a_reply_count_mismatch_instead_of_raising():
    m = up()
    pre = [summ({"10.0.0.1": ("Established", 1)})] * 3
    assert m.bgp_problems(pre, [])


def render(expr: str, ctx: dict):
    """Evaluate a playbook Jinja expression with plain jinja2 plus the roles' filters and Ansible's extract filter."""
    import ast
    import jinja2
    env = jinja2.Environment()
    env.filters.update(up().FilterModule().filters())
    env.filters.update(dr().FilterModule().filters())
    env.filters["extract"] = lambda k, d: d[k]
    out = env.from_string(expr).render(**ctx).strip()
    return ast.literal_eval(out)


def test_order_play_expression_renders_the_run_order_and_skips_non_switch_hosts():
    play = load(ANSIBLE / "eos-upgrade.yml")[0]
    expr = play["tasks"][0]["ansible.builtin.set_fact"]["eos_upgrade_run"]
    hv = {h: {"eos_pod": v["pod"], "eos_role": v["role"], "eos_pair": v["pair"], "eos_upgrade_role_order": ROLE_ORDER}
          for h, v in HOSTS.items()}
    hv["monitoring-1"] = {"ansible_host": "192.0.2.30"}                 # a non-switch host listed first
    ctx = {"groups": {"all": ["monitoring-1", *HOSTS]}, "hostvars": hv, "eos_upgrade_pods": ["dc1-pod01"]}
    assert render(expr, ctx) == ["dc1-pod01-l1", "dc1-pod01-l2", "dc1-pod01-s1", "dc1-pod01-s2", "dc1-pod01-s3"]


def test_controller_tasks_run_with_a_local_connection():
    bad = [x.get("name") for f in (UP_ROLE / "tasks").glob("*.yml") for x in walk(load(f))
           if x.get("delegate_to") == "localhost" and x.get("connection") != "local"]
    assert bad == []


def test_every_new_design_attribute_is_used_by_a_playbook_input():
    from lab.upgrade import inventory as I
    attrs = {a for a in design_attrs() if a.startswith(("upgrade_", "drain_profile", "drain_as_path"))}
    assert attrs - set(I.DESIGN_VARS.values()) - {"upgrade_image_sha512"} == set()


# ---------------------------------------------------------------- R4: maintenance state from the captures (BLOCK)
def test_maintenance_state_from_the_real_captures():
    m = dr()
    assert m.maintenance_state(cap("active", "show maintenance | json")) == "active"     # empty units + warning
    assert m.maintenance_state(cap("drained", "show maintenance | json")) == "drained"   # underMaintenance
    assert m.maintenance_state(changing("maintenanceModeEnter")) == "changing"
    assert m.maintenance_state(changing("maintenanceModeExit")) == "changing"
    assert m.maintenance_state(changing("active")) == "active"


def test_maintenance_state_unknown_on_anything_else():
    m = dr()
    assert m.maintenance_state(None) == "unknown"
    assert m.maintenance_state({}) == "unknown"
    assert m.maintenance_state({"units": {}, "warnings": []}) == "unknown"           # empty units, no disabled warning
    assert m.maintenance_state({"units": {}, "warnings": ["something else"]}) == "unknown"
    assert m.maintenance_state(changing("someNewState")) == "unknown"
    assert m.maintenance_state(cap("active", "show maintenance")) == "unknown"        # text reply is not read
    other = cap("drained", "show maintenance | json")
    other = {"units": {"Other": other["units"]["System"]}}
    assert m.maintenance_state(other) == "unknown"                                    # System missing, units not empty


def test_maintenance_reads_are_json():
    for f in list((DR_ROLE / "tasks").glob("*.yml")) + list((UP_ROLE / "tasks").glob("*.yml")):
        for t in walk(load(f)):
            for c in (t.get("arista.eos.eos_command") or {}).get("commands") or []:
                if isinstance(c, dict) and str(c.get("command", "")).startswith("show maintenance"):
                    assert c.get("output") == "json", (f.name, t.get("name"))


# ---------------------------------------------------------------- R4: spine guard unknown / changing (FIX 6)
def test_spine_guard_refuses_an_unknown_peer_even_under_the_cap():
    m = dr()
    st = {"dc1-pod01-s2": "unknown", "dc1-pod01-s3": "active"}
    assert m.drain_guard("dc1-pod01-s1", HOSTS, st, 3, OK_HEALTH)       # cap 3 would allow it by count
    assert m.drain_guard("dc1-pod01-s1", HOSTS, dict(st, **{"dc1-pod01-s2": "active"}), 3, OK_HEALTH) == []


def test_spine_guard_counts_a_changing_peer_as_in_maintenance():
    m = dr()
    st = {"dc1-pod01-s2": "changing", "dc1-pod01-s3": "active"}
    assert m.drain_guard("dc1-pod01-s1", HOSTS, st, 1, OK_HEALTH)
    assert m.drain_guard("dc1-pod01-s1", HOSTS, dict(st, **{"dc1-pod01-s2": "active"}), 1, OK_HEALTH) == []


# ---------------------------------------------------------------- R4: guard bypass (FIX 7)
def guard_task_problems(tasks) -> list[str]:
    """The guard assert must test the guard result, not a constant."""
    t = next((x for x in walk(tasks) if x.get("name") == "Refuse when draining would break the pair or spine rule"), None)
    if t is None:
        return ["no guard task"]
    a = t.get("ansible.builtin.assert") or {}
    that = a.get("that")
    that = that if isinstance(that, list) else [that]
    bad = []
    if not any("eos_drain_guard_bad" in str(x) and "length == 0" in str(x) for x in that):
        bad.append("guard assert does not test eos_drain_guard_bad")
    if "eos_drain_guard" not in str(t.get("vars", {}).get("eos_drain_guard_bad", "")):
        bad.append("eos_drain_guard_bad is not the guard filter's result")
    if any(k in t for k in ("when", "ignore_errors", "failed_when")):
        bad.append("guard can be skipped")
    return bad


def test_drain_task_cannot_bypass_its_guard():
    assert guard_task_problems(load(DR_ROLE / "tasks" / "drain.yml")) == []


def test_guard_bypass_rule_catches_the_r4_mutation():
    import copy
    t = load(DR_ROLE / "tasks" / "drain.yml")
    for mutate in (lambda g: g["ansible.builtin.assert"].update(that=True),
                   lambda g: g.update(when="false"),
                   lambda g: g.update(ignore_errors=True),
                   lambda g: g["vars"].update(eos_drain_guard_bad=[])):
        m = copy.deepcopy(t)
        g = next(x for x in walk(m) if x.get("name") == "Refuse when draining would break the pair or spine rule")
        mutate(g)
        assert guard_task_problems(m), mutate


# ---------------------------------------------------------------- drain profile from Infrahub
def design_row() -> dict:
    for doc in yaml.safe_load_all((ROOT / "objects" / "07-design.yml").read_text()):
        for row in (doc or {}).get("spec", {}).get("data", []):
            if row.get("name") == "global":
                return row
    raise AssertionError("no global FabricDesign row")


def test_drain_lines_with_the_lab_values_are_exactly_the_lab_lines():
    """Same EOS 4.36.2F syntax as the lab FAIL-2 row (parser-checked there); only name and prepend vary."""
    m = dr()
    lab = yaml.safe_load((ROOT / "lab/fullab/failover_lab.yml").read_text())
    assert m.drain_lines("drain", 65101, lab["drain_marker"], 2) == [ln.format(asn=65101) for ln in lab["drain_add"]]
    assert m.drain_lines("undrain", 65101, lab["drain_marker"], 2) == lab["drain_remove"]


def test_drain_lines_take_name_and_prepend_count_from_the_design():
    m = dr()
    add = m.drain_lines("drain", 65101, "UPG-X", 3)
    assert "   set as-path prepend 65101 65101 65101" in add and "   profile bgp UPG-X" in add
    assert add.index("maintenance") < add.index("   unit System")      # unit System only under maintenance
    for bad in (("drain", "", "UPG-X", 2), ("drain", 65101, "", 2), ("drain", 65101, "UPG X", 2),
                ("drain", 65101, "UPG-X", 0), ("drain", 65101, "UPG-X", None), ("sideways", 65101, "UPG-X", 2)):
        with pytest.raises(ValueError):
            m.drain_lines(*bad)


def test_design_drain_profile_is_set_and_not_the_lab_only_profile():
    row = design_row()
    lab = yaml.safe_load((ROOT / "lab/fullab/failover_lab.yml").read_text())
    assert row["drain_profile_name"] and row["drain_profile_name"] != lab["drain_marker"]
    assert isinstance(row["drain_as_path_prepend_count"], int) and row["drain_as_path_prepend_count"] >= 1


def test_drain_role_reads_no_lab_file():
    text = (DR_ROLE / "filter_plugins" / "eos_drain.py").read_text()
    assert "failover_lab" not in text and "lab/fullab" not in text


# ---------------------------------------------------------------- traffic has left (as lab FAIL-2), health, alerts
def route_doc(routes: dict) -> dict:
    """`show ip route` shape (vrfs.default.routes.<prefix>.routeType / vias[].interface), as in the lab replies."""
    return {"vrfs": {"default": {"routes": {p: {"routeType": t, "vias": [{"interface": i} for i in ifs]}
                                            for p, (t, ifs) in routes.items()}}}}


def test_traffic_left_when_no_learned_route_uses_a_link_to_the_drained_switch():
    m = dr()
    avoid, own = ["Ethernet49/1"], ["10.0.0.11/32"]
    ok = route_doc({"10.0.0.12/32": ("eBGP", ["Ethernet50/1", "Ethernet51/1"]),
                    "10.0.0.11/32": ("eBGP", ["Ethernet49/1"]),                 # the drained switch's own loopback
                    "10.1.0.0/31": ("connected", ["Ethernet49/1"])})            # the link itself
    assert m.traffic_left(ok, avoid, own) == []
    still = route_doc({"10.0.0.12/32": ("eBGP", ["Ethernet49/1", "Et50/1"])})
    assert m.traffic_left(still, avoid, own)
    assert m.traffic_left({"no": "vrfs"}, avoid, own)                           # unreadable never passes
    assert m.traffic_left(route_doc({}), avoid, own)                             # no learned route at all: refuse
    assert m.traffic_left(ok, [], own)                                           # no link known: refuse


def test_lab_routes_reply_shape_is_read():
    import json
    m = dr()
    doc = json.loads((ROOT / "tests/fixtures/checks/real/DC1-POD01-L1/routes.json").read_text())
    assert m.traffic_left(doc, ["Ethernet-none"], []) == []


def test_peer_health_is_all_sessions_established():
    m = dr()
    good = [summ({"10.0.0.1": ("Established", 3)})] * 3
    assert m.peer_health(good) == []
    assert m.peer_health([summ({"10.0.0.1": ("Active", 0)}), *good[1:]])
    assert m.peer_health([{"no": "vrfs"}, *good[1:]])
    assert m.peer_health([])


def test_guard_refuses_an_active_but_unhealthy_partner_or_spine_peer():
    m = dr()
    st = {"dc1-pod01-l2": "active"}
    assert m.drain_guard("dc1-pod01-l1", HOSTS, st, 1, {"dc1-pod01-l2": []}) == []
    assert m.drain_guard("dc1-pod01-l1", HOSTS, st, 1, {"dc1-pod01-l2": ["session 10.0.0.1 is Active"]})
    assert m.drain_guard("dc1-pod01-l1", HOSTS, st, 1, {})                       # health not read: refuse
    sp = {"dc1-pod01-s2": "active", "dc1-pod01-s3": "active"}
    assert m.drain_guard("dc1-pod01-s1", HOSTS, sp, 2, {"dc1-pod01-s2": [], "dc1-pod01-s3": ["down"]})


def test_firing_alerts_for_the_switch_or_its_partner_refuse():
    m = up()
    def doc(*al):
        return {"status": "success", "data": {"alerts": list(al)}}
    a = {"labels": {"alertname": "x", "source": "dc1-pod01-l2"}, "state": "firing"}
    assert m.firing_for(doc(a), ["dc1-pod01-l1", "dc1-pod01-l2"], "source")
    assert m.firing_for(doc(a), ["dc1-pod01-s1"], "source") == []
    assert m.firing_for(doc(dict(a, state="pending")), ["dc1-pod01-l2"], "source") == []
    assert m.firing_for({"status": "error"}, ["dc1-pod01-l1"], "source")
    assert m.firing_for(doc(a), ["dc1-pod01-l2"], "")                           # label name unset: refuse


# ---- wiring: traffic poll after the drain, health in the guard, firing alerts refuse
def wiring_problems(drain: list, state: list, snap: list, main: list) -> list[str]:
    bad = []
    d = list(walk(drain))
    tl = next((t for t in d if "eos_traffic_left" in str(t.get("until", ""))), None)
    if tl is None:
        bad.append("no traffic-left poll")
    else:
        if "eos_drain_traffic_timeout_s" not in str(tl.get("retries")):
            bad.append("traffic poll not bounded by the design timeout")
        if "eos_drain_neighbours" not in str(tl.get("loop")):
            bad.append("traffic poll does not loop over the neighbours")
        blk = next(t for t in drain if "block" in t and tl in list(walk(t["block"])))
        if "rescue" not in blk:
            bad.append("traffic poll failure is not undrained")
    if not any("eos_peer_health" in str(t) for t in walk(state)):
        bad.append("guard peers' health not read")
    g = next((t for t in d if t.get("name") == "Refuse when draining would break the pair or spine rule"), {})
    if "'health'" not in str(g.get("vars", "")):
        bad.append("guard does not get the health")
    sn = next((t for t in walk(snap) if t.get("name") == "Refuse when the pre-upgrade state is not healthy"), {})
    if "eos_firing_for" not in str(sn.get("ansible.builtin.assert", {}).get("that")):
        bad.append("pre-check does not refuse firing alerts")
    if any("ansible.builtin.pause" in t for t in walk(main)):
        bad.append("fixed pause instead of the traffic poll")
    return bad


def wiring_files():
    return (load(DR_ROLE / "tasks" / "drain.yml"), load(DR_ROLE / "tasks" / "state.yml"),
            load(UP_ROLE / "tasks" / "snapshot.yml"), load(UP_ROLE / "tasks" / "main.yml"))


def test_drain_waits_for_traffic_guard_reads_health_precheck_refuses_alerts():
    assert wiring_problems(*wiring_files()) == []


def test_wiring_rule_catches_mutations():
    import copy
    base = wiring_files()
    m = copy.deepcopy(base)
    for t in walk(m[0]):
        t.pop("until", None) if "eos_traffic_left" in str(t.get("until", "")) else None
    assert wiring_problems(*m)
    m = copy.deepcopy(base)
    g = next(t for t in walk(m[0]) if t.get("name") == "Refuse when draining would break the pair or spine rule")
    g["vars"]["eos_drain_guard_bad"] = g["vars"]["eos_drain_guard_bad"].replace("'health'", "'x'")
    assert wiring_problems(*m)
    m = copy.deepcopy(base)
    sn = next(t for t in walk(m[2]) if t.get("name") == "Refuse when the pre-upgrade state is not healthy")
    sn["ansible.builtin.assert"]["that"] = [x for x in sn["ansible.builtin.assert"]["that"] if "eos_firing_for" not in x]
    assert wiring_problems(*m)
    m = copy.deepcopy(base)
    m[3].append({"name": "w", "ansible.builtin.pause": {"seconds": 10}})
    assert wiring_problems(*m)


def test_partner_expression_names_only_the_same_pair():
    import jinja2
    t = next(x for x in load(UP_ROLE / "tasks" / "snapshot.yml") if x.get("name") == "Name the pair partners of the switch")
    expr = t["ansible.builtin.set_fact"]["eos_upgrade_partners"]
    hv = {h: {"eos_pair": v["pair"]} for h, v in HOSTS.items()}
    ctx = {"groups": {"all": list(HOSTS)}, "hostvars": hv, "inventory_hostname": "dc1-pod01-l1", "eos_pair": "dc1-pod01-lp1"}
    import ast
    assert ast.literal_eval(jinja2.Template(expr).render(**ctx).strip()) == ["dc1-pod01-l2"]
    ctx.update(inventory_hostname="dc1-pod01-s1", eos_pair="")
    assert ast.literal_eval(jinja2.Template(expr).render(**ctx).strip()) == []


# ---- reload refused fails at once, no literal timeout; a re-run verifies a switch already on target
def test_reload_task_fails_on_a_refused_reload_and_has_no_literal_timeout():
    t = next(x for x in load(UP_ROLE / "tasks" / "upgrade.yml") if x.get("name") == "Reload")
    fw = str(t.get("failed_when"))
    assert "status" in fw and "json.error" in fw
    assert "timeout" not in t["ansible.builtin.uri"] or "eos_upgrade" in str(t["ansible.builtin.uri"]["timeout"])


def test_a_switch_already_on_target_is_verified_before_it_is_skipped():
    n = names(load(UP_ROLE / "tasks" / "main.yml"))
    assert n.index("Verify a switch already on the target version") < n.index("Skip a switch already on the target version")


def test_on_target_verify_does_not_write_to_the_switch():
    """A switch the run skips must not get copy running-config startup-config."""
    t = load(UP_ROLE / "tasks" / "main.yml")
    blk = next(x for x in t if x.get("name") == "Verify a switch already on the target version")
    assert "copy running-config" not in str(blk)
    inc = [i for i in walk(blk["block"]) if "save_check.yml" in str(i)]
    assert all((i.get("vars") or {}).get("eos_upgrade_save") is False for i in inc)
    sc = load(UP_ROLE / "tasks" / "save_check.yml")
    save = next(i for i in sc if "copy running-config" in str(i))
    assert "eos_upgrade_save" in str(save.get("when"))
