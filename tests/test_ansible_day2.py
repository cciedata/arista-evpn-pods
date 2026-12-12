"""Static checks for the Ansible day-2 push (ansible/day2-push.yml). Each rule has a negative control on a mutated
in-memory copy. The syntax check skips only when ansible or the collections are not installed."""
from __future__ import annotations

import copy
import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
ANSIBLE = ROOT / "ansible"
PLAY = ANSIBLE / "day2-push.yml"
TASKS = ANSIBLE / "roles/day2_push/tasks/main.yml"
DEFAULTS = ANSIBLE / "roles/day2_push/defaults/main.yml"
FILTER = ANSIBLE / "roles/day2_push/filter_plugins/day2_load.py"
MAINT_TASKS = ANSIBLE / "roles/day2_push/tasks/maintenance.yml"
EOS_CMD = "arista.eos.eos_command"
HAVE_ANSIBLE = importlib.util.find_spec("ansible") is not None and shutil.which("ansible-playbook") is not None


def load(p: Path):
    return yaml.safe_load(p.read_text())


def walk(tasks: list[dict]):
    for t in tasks:
        yield t
        for key in ("block", "rescue", "always"):
            if key in t:
                yield from walk(t[key])


def eos_tasks(tasks):
    return [t for t in walk(tasks) if EOS_CMD in t]


def task_named(tasks, name):
    return next(t for t in walk(tasks) if t.get("name") == name)


# ---- rules (return a list of problems) ----
def httpapi_problems(play: dict, tasks: list[dict]) -> list[str]:
    bad = []
    if play.get("connection") != "ansible.netcommon.httpapi":
        bad.append("play connection is not httpapi")
    if play.get("vars", {}).get("ansible_network_os") != "arista.eos.eos":
        bad.append("ansible_network_os not arista.eos.eos")
    for t in eos_tasks(tasks):
        if any(k in t for k in ("connection", "delegate_to")) or "ansible_connection" in str(t.get("vars", "")):
            bad.append(f"{t['name']}: overrides connection")
    return bad


def confirm_problems(tasks: list[dict]) -> list[str]:
    confirms = [t for t in eos_tasks(tasks) if "commit" in str(t[EOS_CMD]["commands"]) and "timer" not in str(t[EOS_CMD]["commands"])]
    if len(confirms) != 1:
        return [f"expected 1 confirm task, found {len(confirms)}"]
    return [] if "day2_verify_ok" in str(confirms[0].get("when", "")) else ["confirm not conditional on verify"]


def rescue_problems(tasks: list[dict]) -> list[str]:
    outer = next((t for t in tasks if "block" in t and "rescue" in t), None)
    if outer is None:
        return ["no block/rescue"]
    aborts = [t for t in eos_tasks(outer["rescue"]) if "abort" in str(t[EOS_CMD]["commands"])]
    if not aborts:
        return ["rescue has no abort"]
    if not any(t.get("register") for t in aborts):
        return ["abort outcome not registered"]
    return [] if any("fail" in "".join(t) for t in outer["rescue"] if "ansible.builtin.fail" in t) else ["rescue does not fail the host"]


def wave_problems(play: dict) -> list[str]:
    bad = []
    if "day2_waves" not in str(play.get("serial", "")):
        bad.append("serial not from day2_waves")
    if play.get("max_fail_percentage") != 0:
        bad.append("max_fail_percentage not 0")
    if "any_errors_fatal" in play:
        bad.append("any_errors_fatal present (would abort pushes already started in the batch)")
    return bad


def hardcode_problems(tasks: list[dict], defaults: dict) -> list[str]:
    bad = [k for k in ("day2_intended_config", "day2_session_prefix", "day2_commit_timer") if k in defaults]
    text = yaml.safe_dump(tasks)
    for var in ("day2_session", "day2_commit_timer"):
        if var not in text:
            bad.append(f"{var} unused")
    if "now(utc=true)" not in text or "random" not in text:
        bad.append("session name lacks UTC timestamp or random suffix")
    for t in eos_tasks(tasks):
        for c in t[EOS_CMD]["commands"] if isinstance(t[EOS_CMD]["commands"], list) else []:
            s = c if isinstance(c, str) else c.get("command", "")
            if ("configure session " in s or "commit timer " in s) and "{{" not in s:
                bad.append(f"hardcoded: {s}")
    return bad


SAVE_CMD = "copy running-config startup-config"     # EOS-documented save (Arista quick start guides)
STARTUP_DIFF_CMD = "show running-config diffs"       # empty = startup equals running (ANTA VerifyRunningConfigDiffs)


def _cmds(t: dict) -> list[str]:
    c = t[EOS_CMD]["commands"]
    return [x if isinstance(x, str) else x.get("command", "") for x in (c if isinstance(c, list) else [c])]


def save_problems(tasks: list[dict]) -> list[str]:
    """A confirmed push saves startup-config, then fails the host unless startup equals running (lab finding:
    a confirmed push left the old startup-config, a reload brought the old config back)."""
    seq = list(walk(tasks))
    eos = [t for t in seq if EOS_CMD in t]
    confirm = [i for i, t in enumerate(seq) if t in eos and any(c.endswith(" commit") for c in _cmds(t))]
    saves = [i for i, t in enumerate(seq) if t in eos and SAVE_CMD in _cmds(t)]
    reads = [i for i, t in enumerate(seq) if t in eos and STARTUP_DIFF_CMD in _cmds(t)]
    if len(saves) != 1:
        return [f"expected 1 save task, found {len(saves)}"]
    bad = []
    if not confirm or saves[0] < confirm[-1]:
        bad.append("save does not come after the confirm")
    if "day2_verify_ok" not in str(seq[saves[0]].get("when", "")):
        bad.append("save not conditional on verify")
    if len(reads) != 1 or reads[0] < saves[0]:
        return bad + ["no startup-vs-running read after the save"]
    reg = seq[reads[0]].get("register")
    fails = [t for t in seq[reads[0]:] if "ansible.builtin.fail" in t and reg and reg in str(t.get("when", ""))]
    if not reg or not fails:
        bad.append("a startup-config that differs from running-config does not fail the host")
    return bad


# ---- tests ----
def test_files_parse() -> None:
    for p in (PLAY, TASKS, DEFAULTS, ANSIBLE / "requirements.yml", ANSIBLE / "inventory.day2.example.yml"):
        assert load(p) is not None, p


def test_every_eos_command_uses_httpapi() -> None:
    assert httpapi_problems(load(PLAY)[0], load(TASKS)) == []
    assert len(eos_tasks(load(TASKS))) >= 8


def test_httpapi_rule_catches_mutations() -> None:
    play, tasks = copy.deepcopy(load(PLAY)[0]), copy.deepcopy(load(TASKS))
    play["connection"] = "ansible.netcommon.network_cli"
    assert "play connection is not httpapi" in httpapi_problems(play, tasks)
    eos_tasks(tasks)[0]["connection"] = "local"
    assert any("overrides connection" in p for p in httpapi_problems(load(PLAY)[0], tasks))


def test_confirm_is_conditional_on_verify() -> None:
    assert confirm_problems(load(TASKS)) == []


def test_confirm_rule_catches_unconditional_confirm() -> None:
    tasks = copy.deepcopy(load(TASKS))
    del task_named(tasks, "Confirm call")["when"]
    assert confirm_problems(tasks) == ["confirm not conditional on verify"]


def test_rescue_aborts_and_reports() -> None:
    assert rescue_problems(load(TASKS)) == []


def test_rescue_rule_catches_missing_abort_and_unreported_outcome() -> None:
    tasks = copy.deepcopy(load(TASKS))
    outer = next(t for t in tasks if "rescue" in t and "block" in t)
    del outer["rescue"][0][EOS_CMD]
    outer["rescue"][0]["ansible.builtin.debug"] = {}
    assert rescue_problems(tasks) == ["rescue has no abort"]
    tasks = copy.deepcopy(load(TASKS))
    next(t for t in tasks if "rescue" in t and "block" in t)["rescue"][0].pop("register")
    assert rescue_problems(tasks) == ["abort outcome not registered"]


def test_confirmed_push_saves_startup_and_checks_it() -> None:
    assert save_problems(load(TASKS)) == []


def test_save_rule_catches_mutations() -> None:
    tasks = copy.deepcopy(load(TASKS))
    for t in walk(tasks):
        if EOS_CMD in t and SAVE_CMD in _cmds(t):
            t[EOS_CMD]["commands"] = ["show version"]
    assert save_problems(tasks) == ["expected 1 save task, found 0"]
    tasks = copy.deepcopy(load(TASKS))
    task_named(tasks, "Save the running-config to startup-config").pop("when")
    assert save_problems(tasks) == ["save not conditional on verify"]
    tasks = copy.deepcopy(load(TASKS))
    task_named(tasks, "Fail when startup-config differs from running-config")["when"] = "false"
    assert save_problems(tasks) == ["a startup-config that differs from running-config does not fail the host"]


def test_startup_diff_condition_renders() -> None:
    task = task_named(load(TASKS), "Fail when startup-config differs from running-config")
    env = _env()
    cond = task["when"]
    reg = task_named(load(TASKS), "Read the startup-config diff against running-config")["register"]
    assert env.compile_expression(cond)(**{reg: {"stdout": ["+storm-control broadcast level pps 5000\n"]}})
    assert not env.compile_expression(cond)(**{reg: {"stdout": ["  \n"]}})


def test_waves_stop_at_first_failing_batch() -> None:
    assert wave_problems(load(PLAY)[0]) == []


def test_wave_rule_catches_mutations() -> None:
    play = copy.deepcopy(load(PLAY)[0])
    play["serial"] = 5
    play["max_fail_percentage"] = 30
    play["any_errors_fatal"] = True
    assert len(wave_problems(play)) == 3


def test_no_hardcoded_session_name_or_timer() -> None:
    assert hardcode_problems(load(TASKS), load(DEFAULTS)) == []


def test_hardcode_rule_catches_mutations() -> None:
    tasks = copy.deepcopy(load(TASKS))
    task_named(tasks, "Commit timer call")[EOS_CMD]["commands"][1] = "commit timer 00:05:00"
    assert "hardcoded: commit timer 00:05:00" in hardcode_problems(tasks, load(DEFAULTS))
    assert "day2_commit_timer" in hardcode_problems(load(TASKS), {**load(DEFAULTS), "day2_commit_timer": "00:05:00"})


def test_zero_timer_is_refused_by_the_play() -> None:
    assert "not match('^0{1,2}:00:00$')" in TASKS.read_text()


def test_requirements_pin_both_collections() -> None:
    cols = {c["name"]: c["version"] for c in load(ANSIBLE / "requirements.yml")["collections"]}
    assert set(cols) == {"arista.eos", "ansible.netcommon"} and all(v[0].isdigit() for v in cols.values())


def test_example_inventory_has_no_secrets_and_doc_addresses_only() -> None:
    text = (ANSIBLE / "inventory.day2.example.yml").read_text()
    hosts = load(ANSIBLE / "inventory.day2.example.yml")["all"]["children"]["switches"]["hosts"]
    assert all(h["ansible_host"].startswith("192.0.2.") for h in hosts.values())
    assert "lookup('ansible.builtin.env'" in text


# ---- rendered-condition tests (jinja2 with the few Ansible tests/filters the conditions use) ----
OBSERVE = ANSIBLE / "roles/day2_push/tasks/observe.yml"


def _env():
    import json
    import re

    import jinja2
    env = jinja2.Environment()
    env.tests["match"] = lambda v, pat: re.match(pat, str(v)) is not None
    env.tests["search"] = lambda v, pat: re.search(pat, str(v)) is not None
    env.filters["regex_replace"] = lambda v, pat, rep: re.sub(pat, rep, str(v))
    env.filters["to_json"] = json.dumps
    env.filters["dict2items"] = lambda d: [{"key": k, "value": v} for k, v in d.items()]
    env.filters["bool"] = lambda v: v if isinstance(v, bool) else str(v).strip().lower() in ("true", "yes", "1")
    mod = _load_filter()
    env.filters["day2_load_commands"] = mod.day2_load_commands
    if hasattr(mod, "day2_maintenance_blockers"):
        env.filters["day2_maintenance_blockers"] = mod.day2_maintenance_blockers
    env.tests["mapping"] = lambda v: isinstance(v, dict)
    return env


def _load_filter():
    """The role's filter plugin module; a stand-in ansible.errors when ansible is not installed (CI)."""
    import sys
    import types
    try:  # the repo's own ansible/ folder is a namespace package named ansible, so test the real submodule
        import ansible.errors  # noqa: F401
    except ImportError:
        errs = types.ModuleType("ansible.errors")
        errs.AnsibleFilterError = type("AnsibleFilterError", (Exception,), {})
        sys.modules["ansible.errors"] = errs
    spec = importlib.util.spec_from_file_location("day2_load", FILTER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def checked(lines: list[str]) -> dict:
    """Facts after the role's conversion and check tasks, in role order."""
    ctx = facts(TASKS, "Turn each RCF code block into one command with multi-line input", {"day2_lines": lines})
    return facts(TASKS, "Check the intended config", ctx)


def _val(env, v, ctx):
    import ast
    if not isinstance(v, str):
        return v
    out = env.from_string(v).render(**ctx).strip()
    try:
        return ast.literal_eval(out)
    except (ValueError, SyntaxError):
        return {"True": True, "False": False}.get(out, out)


def facts(path: Path, name: str, ctx: dict) -> dict:
    env, ctx = _env(), dict(ctx)
    for t in load(path):
        if t.get("name") == name:
            for k, v in t["ansible.builtin.set_fact"].items():
                ctx[k] = _val(env, v, ctx)
    return ctx


def passes(task: dict, ctx: dict) -> bool:
    env = _env()
    conds = task["ansible.builtin.assert"]["that"]
    conds = [conds] if isinstance(conds, str) else conds
    return all(env.compile_expression(c)(**ctx) for c in conds)


def observed(reply, failed=False) -> dict:
    ctx = {"day2_obs": {"failed": failed, "stdout": [reply]}}
    ctx = facts(OBSERVE, "Check the shape of the session table reply", ctx)
    return facts(OBSERVE, "List sessions, uncommitted sessions and the session holding a commit timer", ctx)


def always_true(task: dict) -> dict:
    t = copy.deepcopy(task)
    t["ansible.builtin.assert"]["that"] = ["true"]
    return t


def test_unexpected_reply_shape_is_refused() -> None:
    task = task_named(load(TASKS), "Refuse when the session table is unreadable or has an unexpected shape")
    assert passes(task, observed({"sessions": {}}))
    for bad in ({"other": 1}, {"sessions": []}, [], "text", None):
        ctx = observed(bad)
        assert not passes(task, ctx), bad
        assert passes(always_true(task), ctx)                      # negative control: replacing the assert hides it
    assert not passes(task, observed({"sessions": {}}, failed=True))


# replies recorded from cEOS 4.36.2F
REPLY_NONE = {"sessions": {}, "maxSavedSessions": 1, "maxOpenSessions": 5, "mergeOnCommit": False,
              "saveToStartupConfigOnCommit": False}
REPLY_TIMER = {"sessions": {"p4": {"state": "committed", "completedTime": 1793163000.0, "commitUser": "probe",
                                   "description": "", "instances": {}}},
               "maxSavedSessions": 1, "maxOpenSessions": 5, "mergeOnCommit": False, "saveToStartupConfigOnCommit": False,
               "commitTimerSessionName": "p4", "commitTimerExpireTime": 1793163088.93}
REPLY_PENDING = {"sessions": {"p1": {"state": "pending", "commitUser": "", "description": "", "instances": {}}},
                 "maxSavedSessions": 1, "maxOpenSessions": 5, "mergeOnCommit": False, "saveToStartupConfigOnCommit": False}


def test_pending_timer_is_refused() -> None:
    task = task_named(load(TASKS), "Refuse when a session on the switch has a pending commit timer")
    for ok in (REPLY_NONE, REPLY_PENDING):                      # an uncommitted load is not a running timer
        assert passes(task, observed(ok))
    ctx = observed(REPLY_TIMER)
    assert ctx["day2_obs_pending"] == ["p4"]
    assert not passes(task, ctx)
    assert passes(always_true(task), ctx)                       # negative control: assert replaced by true
    # negative control: the old per-session condition would not have caught the recorded reply
    assert not any("timer" in str(k).lower() for e in REPLY_TIMER["sessions"].values() for k in e)


def test_uncommitted_session_is_recognised_from_state_pending() -> None:
    assert observed(REPLY_PENDING)["day2_obs_uncommitted"] == ["p1"]
    assert observed(REPLY_TIMER)["day2_obs_uncommitted"] == []
    assert observed(REPLY_NONE)["day2_obs_names"] == []


def test_missing_http_commands_block_is_refused() -> None:
    task = task_named(load(TASKS), "Refuse an intended config without a management api http-commands block")
    good = checked(["hostname x", "management api http-commands", "   no shutdown"])
    bad = checked(["hostname x", "management ssh"])
    assert passes(task, good) and not passes(task, bad)
    assert passes(always_true(task), bad)                          # negative control


def test_session_control_lines_and_empty_config_are_refused() -> None:
    task = task_named(load(TASKS), "Refuse an intended config that is empty or has session-control lines")
    for lines in ([], ["hostname x", " End "]):
        ctx = checked(lines)
        assert not passes(task, ctx) and passes(always_true(task), ctx)
    assert passes(task, checked(["hostname x"]))


def test_refusals_come_before_the_session_block() -> None:
    tasks = load(TASKS)
    names = [t["name"] for t in tasks]
    block = names.index("Push through a configure session")
    for n in names:
        if n.startswith("Refuse"):
            assert names.index(n) < block, n
    assert eos_tasks([t for t in tasks if "block" not in t]) == []          # no eAPI write or abort outside the block
    assert "day2_loaded" in str(next(t for t in tasks if "rescue" in t)["rescue"][0]["when"])


def test_commit_and_confirm_errors_are_observed_not_assumed() -> None:
    tasks = load(TASKS)
    for name in ("Commit with a timer", "Confirm the session"):
        rescue = next(t for t in walk(tasks) if t.get("name") == name)["rescue"]
        assert any("observe.yml" in str(t) for t in rescue), name
    assert "unknown-check-session" in TASKS.read_text() and "rolls back" not in TASKS.read_text()


def test_intended_config_never_leaks() -> None:
    def leaks(tasks):
        return [t["name"] for t in walk(tasks)
                if any(k in str(t) for k in ("day2_lines", "day2_cmds", "lookup(", "ansible_password")) and "block" not in t and t.get("no_log") is not True]
    tasks = load(TASKS)
    assert leaks(tasks) == []
    assert "ansible_failed_result }}" not in TASKS.read_text() and "invocation" not in TASKS.read_text()
    mutated = copy.deepcopy(tasks)
    task_named(mutated, "Load the intended config into a new session (full replace)").pop("no_log")
    assert leaks(mutated) == ["Load the intended config into a new session (full replace)"]


def test_trailing_whitespace_only_is_stripped() -> None:
    expr = task_named(load(TASKS), "Read the intended config on the controller")["ansible.builtin.set_fact"]["day2_lines"]
    assert "regex_replace', '\\s+$'" in expr and "trim" not in expr
    out = [__import__("re").sub(r"\s+$", "", x) for x in ["  indented  ", "", "   ", "x\t"]]
    assert [x for x in out if x] == ["  indented", "x"]


def _collections_installed() -> bool:
    if not HAVE_ANSIBLE:
        return False
    r = subprocess.run(["ansible-galaxy", "collection", "list"], capture_output=True, text=True)
    return "arista.eos" in r.stdout and "ansible.netcommon" in r.stdout


@pytest.mark.skipif(not _collections_installed(), reason="ansible or the arista.eos/ansible.netcommon collections are not installed")
def test_syntax_check_passes() -> None:
    r = subprocess.run(["ansible-playbook", "--syntax-check", "-i", "ansible/inventory.day2.example.yml", "ansible/day2-push.yml"],
                       cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


RCF_LINES = ["router general", "   control-functions", "      code", "         function F() {", "            exit",
             "         }", "         EOF", "management api http-commands", "   no shutdown"]


def test_rcf_code_block_is_one_input_command_and_its_body_is_not_session_control() -> None:
    # the body line "exit" belongs to the code block input, not to the session.
    task = task_named(load(TASKS), "Refuse an intended config that is empty or has session-control lines")
    ctx = checked(RCF_LINES)
    assert ctx["day2_cmds"][2] == {"cmd": "code", "input": "function F() {\n   exit\n}\nEOF\n"}
    assert passes(task, ctx)
    # negative control: the earlier check over the raw lines refuses the same config
    old = dict(ctx, day2_cfg_breakers=[ln.strip().lower() for ln in RCF_LINES if ln.strip().lower() == "exit"])
    assert not passes(task, old)


def test_rcf_code_block_without_eof_is_refused_by_the_filter() -> None:
    mod = _load_filter()
    with pytest.raises(Exception, match="no EOF"):
        mod.day2_load_commands(["code", "function F() {"])


def test_load_posts_the_converted_commands_to_eapi() -> None:
    t = task_named(load(TASKS), "Load the intended config into a new session (full replace)")
    cmds = t["ansible.builtin.uri"]["body"]["params"]["cmds"]
    assert "day2_cmds" in cmds and "day2_lines" not in cmds and "rollback clean-config" in cmds
    assert t["ansible.builtin.uri"]["url"].endswith("/command-api") and t.get("no_log") is True
    fail = task_named(load(TASKS), "Fail when eAPI refused a command of the load")
    assert "day2_load.json.error is defined" in fail["when"] and "!= 200" in fail["when"]


# ---- maintenance guard: same parser as lab/day2/push.py; replies raw cEOS 4.36.2F
MAINT_ACTIVE = {"units": {"System": {"state": "active", "adminState": "active", "onBootMaintenance": False}},
                "interfaces": {}, "vrfs": {}}
MAINT_ONBOOT = {"units": {"System": {"state": "underMaintenance", "adminState": "underMaintenance",
                                     "stateChangeTime": 1793594238.291414, "onBootMaintenance": True,
                                     "intfsViolatingTrafficThreshold": False, "aggInBpsRate": 0, "aggOutBpsRate": 0}},
                "interfaces": {}, "vrfs": {}}
MAINT_REFUSE = "Refuse when a maintenance unit is not active"


def maint_ctx(reply, failed=False) -> dict:
    ctx = {"day2_maint": {"failed": failed, "stdout": [reply] if reply is not None else []}}
    return facts(MAINT_TASKS, "List the maintenance units that are not active", ctx)


def test_maintenance_filter_is_the_python_path_parser() -> None:
    from lab.day2 import push
    assert _load_filter().maintenance_blockers is push.maintenance_blockers


def test_not_active_maintenance_unit_is_refused() -> None:
    task = task_named(load(TASKS), MAINT_REFUSE)
    for ok in (MAINT_ACTIVE, {"units": {}, "interfaces": {}, "vrfs": {}}):
        assert passes(task, maint_ctx(ok)), ok
    ctx = maint_ctx(MAINT_ONBOOT)
    assert ctx["day2_maint_blockers"] == ["unit System is underMaintenance (on-boot maintenance)"]
    assert not passes(task, ctx)
    assert passes(always_true(task), ctx)                       # negative control: assert replaced by true
    assert "day2_maint_blockers" in task["ansible.builtin.assert"]["fail_msg"]


def test_unreadable_maintenance_state_is_refused() -> None:
    task = task_named(load(TASKS), MAINT_REFUSE)
    for ctx in (maint_ctx({}), maint_ctx({"units": []}), maint_ctx("text"), maint_ctx(None),
                maint_ctx(MAINT_ACTIVE, failed=True)):
        assert ctx["day2_maint_blockers"] and not passes(task, ctx), ctx
    assert passes(always_true(task), maint_ctx({}))


def test_maintenance_is_read_before_the_session_block() -> None:
    tasks = load(TASKS)
    names = [t["name"] for t in tasks]
    inc = next(t for t in tasks if "maintenance.yml" in str(t.get("ansible.builtin.include_tasks", "")))
    assert names.index(inc["name"]) < names.index(MAINT_REFUSE) < names.index("Push through a configure session")
    read = eos_tasks(load(MAINT_TASKS))
    assert len(read) == 1 and read[0][EOS_CMD]["commands"] == [{"command": "show maintenance", "output": "json"}]
    assert read[0].get("ignore_errors") is True                 # a failed read is refused by the assert, not a crash
