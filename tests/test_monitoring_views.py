"""Offline tests for monitoring M4 (Grafana dashboards) and M5 (Prometheus alert rules).

Dashboards: valid JSON, deterministic bytes, every query uses only metrics the rendered gNMIc subscriptions produce,
the pod and device variables are present and used, values come from the design. Rules: a pure-Python check of the
rule file (structure, durations, brackets, label matchers, metric names) because promtool cannot run in this
container; the promtool unit tests (one crafted firing series and one healthy series per alert) are generated here
and run with promtool locally. The promtool tests below run only where promtool is installed.
Every check has a negative control on a planted fault.
"""
from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from monitoring import dashboards, render, rules
from monitoring.design import DesignError, parse_design
from tests import promtool_cases
from monitoring import probes
from tests.test_monitoring import OOB, SENTINEL, design_from_objects, reply_for

ROOT = Path(__file__).resolve().parent.parent
PROMTOOL_DIR = ROOT / "tests" / "promtool"
HAVE_PROMTOOL = shutil.which("promtool") is not None


@pytest.fixture(scope="module")
def sentinel():
    return parse_design(reply_for(SENTINEL, OOB))


@pytest.fixture(scope="module")
def real():
    return parse_design(reply_for(copy.deepcopy(design_from_objects()), {"S": "10.200.0.0/16"}))


def site(d: dict) -> str:
    return next(iter(d["site_oob_blocks"]))


# ---------------------------------------------------------------- independent metric check (from gnmic.yaml only)
def subscribed_prefixes(gnmic_yaml: str) -> list[str]:
    """Metric-name prefixes of the rendered subscriptions, computed from gnmic.yaml without the monitoring package."""
    g = yaml.safe_load(gnmic_yaml)
    prefix = list(g["outputs"].values())[0]["metric-prefix"]
    return [re.sub(r"[^a-zA-Z0-9_]+", "_", f"{prefix}_" + re.sub(r"\[[^\]]*\]", "", p).strip("/"))
            for s in g["subscriptions"].values() for p in s["paths"]]


KEYWORDS = {"by", "without", "on", "ignoring", "group_left", "group_right", "bool", "and", "or", "unless", "offset"}


def promql_metrics(expr: str) -> set[str]:
    """Metric names in a PromQL expression: identifiers outside strings, label matchers, ranges and grouping
    clauses that are not function names or keywords."""
    e = re.sub(r"\blabel_values\((.*),\s*\w+\)$", r"\1", expr.strip())  # Grafana: label_values(<series>, <label>)
    e = re.sub(r'"(?:[^"\\]|\\.)*"', '""', e)
    e = re.sub(r"\{[^{}]*\}", " ", e)
    e = re.sub(r"\[[^\]]*\]", " ", e)
    e = re.sub(r"\b(by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)", " ", e)
    e = re.sub(r"\$\w+", " ", e)
    names = set()
    for m in re.finditer(r"[A-Za-z_:][A-Za-z0-9_:]*", e):
        rest = e[m.end():].lstrip()
        if rest.startswith("(") or m.group(0) in KEYWORDS:
            continue
        names.add(m.group(0))
    return names


def unsubscribed(exprs: list[str], prefixes: list[str], extra: set[str] = frozenset()) -> list[str]:
    bad = set()
    for x in exprs:
        found = promql_metrics(x)
        if not found:
            bad.add(f"no metric in: {x}")
        bad |= {n for n in found if n not in extra and not any(n == p or n.startswith(p + "_") for p in prefixes)}
    return sorted(bad)


# Series that are not gNMIc output: Prometheus `up` and the blackbox probe result of the rendered probe jobs; probe_scope_problems checks that every probe_success query names exactly those jobs.
OTHER = {"up", probes.SUCCESS}


def drift_series(d: dict) -> set[str]:
    """Series of the nightly drift report in the Pushgateway: the count metric of FabricDesign
    drift_report and the Pushgateway's own push time; drift_scope_problems checks every query names the drift job."""
    return {d["drift_report"]["metric"], rules.PUSH_TIME}


def drift_scope_problems(exprs: list[str], d: dict) -> list[str]:
    job = f'job="{d["drift_report"]["job_name"]}"'
    return [x for x in exprs for name in drift_series(d) if x.count(name + "{") != len(re.findall(
        re.escape(name) + r"\{" + re.escape(job), x)) or x.count(name) != x.count(name + "{")]


def probe_scope_problems(exprs: list[str], d: dict) -> list[str]:
    want = probes.success_selector(d)
    return [x for x in exprs if probes.SUCCESS in x and x.count(probes.SUCCESS) != x.count(want)]


def evpn_scope_problems(exprs: list[str], d: dict) -> list[str]:
    """Every query of the EVPN count metric (MON-6) names the EVPN job."""
    e = d["monitoring_evpn_counts"]
    want = f'{e["metric"]}{{job="{e["job_name"]}"'
    return [x for x in exprs if e["metric"] in x and x.count(e["metric"]) != x.count(want)]


def panel_exprs(doc: dict) -> list[str]:
    return [t["expr"] for p in doc["panels"] for t in p["targets"]]


def test_metric_scan_flags_unsubscribed_metric(real):  # negative control
    pre = subscribed_prefixes(render.render_all(real, "S")["gnmic.yaml"])
    assert unsubscribed(["rate(fabric_interfaces_interface_state_counters_in_errors[5m])"], pre) == []
    assert unsubscribed(['fabric_lldp_neighbors_neighbor_state_id{source="x"}'], pre) == [
        "fabric_lldp_neighbors_neighbor_state_id"]
    assert unsubscribed(["fabric_interfaces_interface_state_countersx"], pre) == ["fabric_interfaces_interface_state_countersx"]
    assert unsubscribed(["up == 0"], pre) == ["up"] and unsubscribed(["up == 0"], pre, OTHER) == []
    assert unsubscribed(["vector(1)"], pre) == ["no metric in: vector(1)"]


# ---------------------------------------------------------------- dashboards
@pytest.mark.parametrize("which", ["real", "sentinel"])
def test_dashboards_valid_json_and_deterministic(which, request):
    d = request.getfixturevalue(which)
    a = render.render_all(d, site(d))
    b = render.render_all(copy.deepcopy(d), site(d))
    names = sorted(n for n in a if n.startswith("dashboard-"))
    assert len(names) == 3 and {n: a[n] for n in names} == {n: b[n] for n in names}
    uids = set()
    for n in names:
        doc = json.loads(a[n])
        assert n == f"dashboard-{doc['uid']}.json" and doc["uid"] not in uids
        uids.add(doc["uid"])
        ids = [p["id"] for p in doc["panels"]]
        assert ids and len(ids) == len(set(ids))
        for p in doc["panels"]:
            assert p["datasource"]["uid"] == d["grafana_datasource"]["uid"] and p["targets"]
            assert all(t["datasource"]["uid"] == d["grafana_datasource"]["uid"] for t in p["targets"])


@pytest.mark.parametrize("which", ["real", "sentinel"])
def test_dashboard_queries_use_only_subscribed_metrics(which, request):
    d = request.getfixturevalue(which)
    files = render.render_all(d, site(d))
    pre = subscribed_prefixes(files["gnmic.yaml"])
    for n in (n for n in files if n.startswith("dashboard-")):
        doc = json.loads(files[n])
        exprs = panel_exprs(doc) + [v["query"] for v in doc["templating"]["list"]]
        assert unsubscribed(exprs, pre, OTHER | {d["monitoring_evpn_counts"]["metric"]}) == [], n  # MON-6 exporter
        assert evpn_scope_problems(exprs, d) == [], n
        assert probe_scope_problems(exprs, d) == [], n


def variable_problems(doc: dict, var: str) -> list[str]:
    """The dashboard has a query variable `var` with a label_values query, and every panel query uses $var."""
    out = []
    v = [x for x in doc["templating"]["list"] if x["name"] == var]
    if len(v) != 1 or v[0]["type"] != "query" or not v[0]["query"].startswith("label_values("):
        out.append(f"{doc['uid']}: no query variable {var}")
    out += [f"{doc['uid']}: panel {p['title']!r} ignores ${var}" for p in doc["panels"]
            if not all(f"${var}" in t["expr"] for t in p["targets"])]
    return out


@pytest.mark.parametrize("which", ["real", "sentinel"])
def test_dashboard_variables_present_and_used(which, request):
    d = request.getfixturevalue(which)
    b = d["monitoring_dashboards"]
    dash = dashboards.dashboards(d)
    pod = dash[f"{b['uid_prefix']}-{b['pod_label']}"]
    dev = dash[f"{b['uid_prefix']}-{b['device_variable']}"]
    assert variable_problems(pod, b["pod_label"]) == []
    assert variable_problems(dev, b["device_variable"]) == []
    assert f", {b['pod_label']})" in pod["templating"]["list"][0]["query"]
    assert dev["templating"]["list"][0]["query"].endswith(", source)")  # gNMIc target label


def test_variable_rule_catches_missing_variable(sentinel):  # negative control
    b = sentinel["monitoring_dashboards"]
    pod = copy.deepcopy(dashboards.dashboards(sentinel)[f"{b['uid_prefix']}-{b['pod_label']}"])
    pod["panels"][0]["targets"][0]["expr"] = pod["panels"][0]["targets"][0]["expr"].replace(f"${b['pod_label']}", "x")
    assert len(variable_problems(pod, b["pod_label"])) == 1
    pod["templating"]["list"] = []
    assert f"no query variable {b['pod_label']}" in variable_problems(pod, b["pod_label"])[0]


def test_dashboard_values_come_from_design(sentinel):
    dash = dashboards.dashboards(sentinel)
    assert sorted(dash) == ["quid-dash-overview", "quid-dash-qdevice", "quid-dash-qpod"]
    o = dash["quid-dash-overview"]
    assert o["title"].startswith("Qtitle ") and o["tags"] == ["qtag"] and o["refresh"] == "31s"
    assert o["time"]["from"] == "now-7h"
    exprs = " ".join(panel_exprs(o))
    assert "topk(7, " in exprs and "count by (qrole, qpod)" in exprs and "!= 42" in exprs  # QTWO = 42
    assert 'qrole="qleafrole",qb_qn=~"qe1/1|qe2/1"' in exprs  # uplink and fabric port groups
    assert 'qrole="qspinerole",qb_qn=~"qe9/1"' in exprs  # fabric only
    assert "qprefix_qa_qb_state_qc_qin_errors" in exprs and "qprefix_qd_qe_qg_qlong_qstate" in exprs
    pod = dash["quid-dash-qpod"]
    assert 'qpod="$qpod"' in " ".join(panel_exprs(pod))
    dev = dash["quid-dash-qdevice"]
    assert "{{qshort}}" in dev["panels"][0]["targets"][0]["legendFormat"]  # label rename applied to the BGP key


# ---------------------------------------------------------------- design refusals
@pytest.mark.parametrize("mutate,why", [
    (lambda d: d["monitoring_metric_paths"]["if_in_errors"].update(path="/qz/qb[qn=*]/x"), "no subscription covers"),
    (lambda d: d["monitoring_metric_paths"]["if_oper_status"].update(up_state="QNONE"), "no code for 'QNONE'"),
    (lambda d: d["monitoring_metric_paths"]["if_in_errors"].update(path="/qa/qb[qx=*]/state/qc/e"), "share exactly one key"),
])
def test_metric_leaf_problems_fail(sentinel, mutate, why):  # negative controls
    bad = copy.deepcopy(SENTINEL)
    mutate(bad)
    d = parse_design(reply_for(bad, OOB))
    with pytest.raises(DesignError, match=why):
        render.render_all(d, "QS1")


@pytest.mark.parametrize("mutate,why", [
    (lambda d: d["monitoring_alerts"]["interface_errors"].pop("per_second"), "interface_errors: needs keys"),
    (lambda d: d["monitoring_alerts"]["bgp_session_down"].update({"for": "5 minutes"}), "not a duration"),
    (lambda d: d["monitoring_port_groups"].update(role_label="qnope"), "role_label 'qnope'"),
    (lambda d: d["monitoring_port_groups"]["fabric"].update(qx=["qmissing_ports"]), "qmissing_ports"),
    (lambda d: d["monitoring_dashboards"].update(pod_label="qnope"), "pod_label 'qnope'"),
    (lambda d: d["monitoring_dashboards"].update(top_n=0), "top_n"),
    (lambda d: d["monitoring_metric_paths"]["bgp_session_state"].pop("up_state"), "needs up_state"),
    (lambda d: d.pop("monitoring_alerts"), "monitoring_alerts: not set"),
])
def test_design_view_values_refused(mutate, why):  # negative controls
    bad = copy.deepcopy(SENTINEL)
    mutate(bad)
    with pytest.raises(DesignError, match=re.escape(why)):
        parse_design(reply_for(bad, OOB))


def test_port_list_attributes_are_in_the_query(real):
    q = (ROOT / "queries" / "monitoring_design.gql").read_text()
    assert real["port_lists"] and all(re.search(rf"\b{a}\b", q) for a in real["port_lists"])


# ---------------------------------------------------------------- rules: pure-Python check
DURATION = re.compile(r"^(\d+(ms|s|m|h|d|w|y))+$")
MATCHER = re.compile(r'^\s*[A-Za-z_][A-Za-z0-9_]*\s*(=|!=|=~|!~)\s*"(?:[^"\\]|\\.)*"\s*$')


def balanced(expr: str) -> bool:
    stack, pairs = [], {")": "(", "]": "[", "}": "{"}
    in_str = False
    prev = ""
    for c in expr:
        if c == '"' and prev != "\\":
            in_str = not in_str
        elif not in_str and c in "([{":
            stack.append(c)
        elif not in_str and c in ")]}":
            if not stack or stack.pop() != pairs[c]:
                return False
        prev = c
    return not stack and not in_str


def rule_problems(doc: dict, prefixes: list[str], extra: set[str] = frozenset()) -> list[str]:
    out = []
    groups = doc.get("groups")
    if not isinstance(groups, list) or not groups:
        return ["no groups"]
    seen = set()
    for g in groups:
        if not g.get("name") or not isinstance(g.get("rules"), list) or not g["rules"]:
            out.append("group without name or rules")
            continue
        for r in g["rules"]:
            n = r.get("alert")
            if not n or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", n) or n in seen:
                out.append(f"bad or duplicate alert name {n!r}")
            seen.add(n)
            if set(r) - {"alert", "expr", "for", "labels", "annotations", "keep_firing_for"}:
                out.append(f"{n}: unknown keys {sorted(set(r) - {'alert', 'expr', 'for', 'labels', 'annotations'})}")
            if not isinstance(r.get("for"), str) or not DURATION.match(r["for"]):
                out.append(f"{n}: for is not a duration")
            e = r.get("expr", "")
            if not isinstance(e, str) or not e or not balanced(e):
                out.append(f"{n}: expr empty or unbalanced")
                continue
            for rng in re.findall(r"\[([^\]]*)\]", re.sub(r'"(?:[^"\\]|\\.)*"', '""', e)):
                if not DURATION.match(rng):
                    out.append(f"{n}: range [{rng}] is not a duration")
            for body in re.findall(r"\{([^{}]*)\}", e):
                for m in re.split(r',(?=(?:[^"]*"[^"]*")*[^"]*$)', body):
                    if not MATCHER.match(m):
                        out.append(f"{n}: bad label matcher {m!r}")
            out += [f"{n}: {x}" for x in unsubscribed([e], prefixes, OTHER | extra)]
            if not all(isinstance(v, str) for v in {**r.get("labels", {}), **r.get("annotations", {})}.values()):
                out.append(f"{n}: label or annotation not a string")
    return out


@pytest.mark.parametrize("which", ["real", "sentinel"])
def test_rule_file_passes_the_python_check(which, request):
    d = request.getfixturevalue(which)
    files = render.render_all(d, site(d))
    doc = yaml.safe_load(files[rules.RULES_FILE])
    assert rule_problems(doc, subscribed_prefixes(files["gnmic.yaml"]), drift_series(d)) == []
    assert drift_scope_problems([r["expr"] for r in doc["groups"][0]["rules"]], d) == []
    assert [r["alert"] for r in doc["groups"][0]["rules"]] == list(rules.ALERTS)
    assert yaml.safe_load(files["prometheus.yml"])["rule_files"] == [rules.RULES_FILE]


@pytest.mark.parametrize("mutate,why", [
    (lambda r: r.update(expr=r["expr"] + ")"), "unbalanced"),
    (lambda r: r.update({"for": "5 minutes"}), "for is not a duration"),
    (lambda r: r.update(expr=r["expr"].replace("[", "[5 m", 1)), "is not a duration"),
    (lambda r: r.update(expr="fabric_lldp_x == 0"), "fabric_lldp_x"),
    (lambda r: r.update(expr='up{job=gnmic} == 0'), "bad label matcher"),
    (lambda r: r.update(alert="bgp_session_down"), "duplicate alert name"),
])
def test_rule_check_catches_planted_faults(real, mutate, why):  # negative controls
    files = render.render_all(real, "S")
    doc = yaml.safe_load(files[rules.RULES_FILE])
    target = next(r for r in doc["groups"][0]["rules"] if r["alert"] == "interface_errors")
    mutate(target)
    found = rule_problems(doc, subscribed_prefixes(files["gnmic.yaml"]), drift_series(real))
    assert any(why in f for f in found), found


def test_rule_values_come_from_design(sentinel):
    doc = rules.rules(sentinel)
    g = doc["groups"][0]
    assert g["name"] == "qgroup"
    r = {x["alert"]: x for x in g["rules"]}
    a = SENTINEL["monitoring_alerts"]
    assert all(r[n]["for"] == a[n]["for"] and r[n]["labels"]["severity"] == a[n]["severity"] for n in rules.ALERTS)
    assert r["bgp_session_down"]["expr"] == "qprefix_qd_qe_qg_qlong_qstate != 42"
    assert r["fabric_link_down"]["expr"].endswith(" != 42") and "qspinerole" in r["fabric_link_down"]["expr"]
    assert "[7m]" in r["interface_errors"]["expr"] and r["interface_errors"]["expr"].endswith("> 3")
    assert "qdc, qhall, qpod, qrole, qb_qn" in r["interface_errors"]["expr"]
    assert r["scrape_down"]["expr"] == 'up{job="qjob"} == 0'
    assert "[11m]" in r["telemetry_stale"]["expr"] and "qprefix_qa_qb_state_qc_qin_octets" in r["telemetry_stale"]["expr"]


# ---------------------------------------------------------------- promtool unit tests (generated)
def case_problems(tests_doc: dict, prefixes: list[str], extra: set[str] = frozenset()) -> list[str]:
    """Every alert has a case whose last eval fires only for the crafted (bad) series while a healthy series is
    present, and whose first eval (before `for`) fires nothing."""
    out = []
    by_alert = {}
    for t in tests_doc["tests"]:
        if rules.BAD not in " ".join(s["series"] for s in t["input_series"]) and \
                {e["alertname"] for e in t["alert_rule_test"]} == {rules.NEVER_PUSHED}:
            continue  # the never-pushed case, checked by never_pushed_problems
        for e in t["alert_rule_test"]:
            by_alert.setdefault(e["alertname"], []).append((t, e))
    for name in rules.ALERTS:
        cases = by_alert.get(name, [])
        if len(cases) != 2:
            out.append(f"{name}: want 2 evals, got {len(cases)}")
            continue
        (t, first), (_, last) = cases
        series = " ".join(s["series"] for s in t["input_series"])
        if rules.OK not in series or rules.BAD not in series:
            out.append(f"{name}: needs a crafted and a healthy series")
        if first["exp_alerts"] != []:
            out.append(f"{name}: fires before for")
        fired = [x["exp_labels"] for x in last["exp_alerts"]]
        if not fired or any(rules.BAD not in x.values() or rules.OK in x.values() for x in fired):
            out.append(f"{name}: last eval must fire for the crafted series only")
        out += [f"{name}: {x}" for x in unsubscribed([s["series"] for s in t["input_series"]], prefixes, OTHER | extra)]
    return out


@pytest.mark.parametrize("which", ["real", "sentinel"])
def test_promtool_cases_cover_every_alert(which, request):
    d = request.getfixturevalue(which)
    pre = subscribed_prefixes(render.render_all(d, site(d))["gnmic.yaml"])
    t = rules.promtool_tests(d)
    assert t["rule_files"] == [rules.RULES_FILE] and case_problems(t, pre, drift_series(d)) == []


def test_case_check_catches_missing_healthy_series(real):  # negative control
    pre = subscribed_prefixes(render.render_all(real, "S")["gnmic.yaml"])
    t = rules.promtool_tests(real)
    t["tests"][0]["input_series"] = [s for s in t["tests"][0]["input_series"] if rules.OK not in s["series"]]
    t["tests"][1]["alert_rule_test"][1]["exp_alerts"] = []
    found = case_problems(t, pre, drift_series(real))
    assert any("needs a crafted and a healthy" in f for f in found)
    assert any("fabric_link_down: last eval must fire" in f for f in found)


def test_broken_cases_differ_only_in_healthy_series(real):
    good, bad = rules.promtool_tests(real), rules.promtool_tests(real, broken=True)
    assert good != bad
    for g, b in zip(good["tests"], bad["tests"]):
        assert g["alert_rule_test"] == b["alert_rule_test"]
        changed = [x["series"] for x, y in zip(g["input_series"], b["input_series"]) if x != y]
        assert changed and all(rules.OK in s for s in changed)


def test_committed_promtool_files_match_the_render():
    """tests/promtool holds what tests/promtool_cases.py writes for objects/07-design.yml (review copy)."""
    want = promtool_cases.files(promtool_cases.real_design())
    have = {p.name: p.read_text() for p in PROMTOOL_DIR.glob("*.yml")}
    assert have == want, "run: python3 tests/promtool_cases.py --out tests/promtool"


@pytest.mark.skipif(not HAVE_PROMTOOL, reason="promtool is not installed")
def test_promtool_check_and_test_rules(tmp_path):
    for broken, sub in ((False, "good"), (True, "broken")):
        out = tmp_path / sub
        out.mkdir()
        for n, text in promtool_cases.files(promtool_cases.real_design(), broken).items():
            (out / n).write_text(text)
        chk = subprocess.run(["promtool", "check", "rules", str(out / rules.RULES_FILE)], capture_output=True, text=True)
        assert chk.returncode == 0, chk.stdout + chk.stderr
        r = subprocess.run(["promtool", "test", "rules", promtool_cases.TESTS_FILE], cwd=out, capture_output=True,
                           text=True)
        assert (r.returncode != 0) is broken, r.stdout + r.stderr


# ---------------------------------------------------------------- M6: probe alert and panel
@pytest.mark.parametrize("which", ["real", "sentinel"])
def test_probe_alert_and_panel_select_only_the_probe_jobs(which, request):
    d = request.getfixturevalue(which)
    files = render.render_all(d, site(d))
    jobs = [j["job_name"] for j in yaml.safe_load(files["prometheus.yml"])["scrape_configs"] if "file_sd_configs" in j
            and j["job_name"] != d["monitoring_evpn_counts"]["job_name"]]  # the EVPN count job reads the same file
    assert jobs == list(probes.job_names(d).values()) and jobs
    r = {x["alert"]: x for x in yaml.safe_load(files[rules.RULES_FILE])["groups"][0]["rules"]}["probe_failed"]
    assert r["expr"] == f'probe_success{{job=~"{"|".join(jobs)}"}} == 0'
    assert r["for"] == d["monitoring_alerts"]["probe_failed"]["for"]
    assert r["labels"]["severity"] == d["monitoring_alerts"]["probe_failed"]["severity"]
    overview = json.loads(files[f"dashboard-{d['monitoring_dashboards']['uid_prefix']}-overview.json"])
    probe_exprs = [e for e in panel_exprs(overview) if probes.SUCCESS in e]
    assert len(probe_exprs) == 1 and probe_scope_problems(probe_exprs + [r["expr"]], d) == []


def test_probe_scope_check_catches_a_wider_job_matcher(real):  # negative control
    wide = ['probe_success == 0', 'sum by (module) (1 - probe_success{job=~"probe_.*"})']
    assert probe_scope_problems(wide, real) == wide


def test_probe_case_fires_on_zero_and_stays_silent_on_one(real):
    t = {x["alert_rule_test"][1]["alertname"]: x for x in rules.promtool_tests(real)["tests"]}["probe_failed"]
    vals = {s["series"]: s["values"] for s in t["input_series"]}
    fired = t["alert_rule_test"][1]["exp_alerts"]
    assert len(fired) == 1 and fired[0]["exp_labels"]["instance"] == rules.BAD
    ok = [s for s in vals if rules.OK in s and probes.SUCCESS in s]
    assert len(ok) == 1 and vals[ok[0]].startswith("1x")
    assert all(v.startswith("0x") for s, v in vals.items() if s != ok[0])  # crafted and other-job series fail


def test_drift_scope_check_catches_a_query_without_the_drift_job(real):  # negative control
    e = real["drift_report"]
    assert drift_scope_problems([f'sum({e["metric"]}{{job="{e["job_name"]}"}}) > 0'], real) == []
    assert drift_scope_problems([f'sum({e["metric"]}) > 0'], real) != []
    assert drift_scope_problems([f'{rules.PUSH_TIME}{{job="other"}} > 0'], real) != []


def never_pushed_problems(tests_doc: dict, d: dict) -> list[str]:
    """drift_report_stale has a case with no push time of the drift job (absent()) that fires on the job label only,
    with a push time of another job present."""
    job = d["drift_report"]["job_name"]
    cases = [t for t in tests_doc["tests"] if rules.BAD not in " ".join(s["series"] for s in t["input_series"])
             and {e["alertname"] for e in t["alert_rule_test"]} == {rules.NEVER_PUSHED}]
    if len(cases) != 1:
        return [f"want 1 never-pushed case, got {len(cases)}"]
    t = cases[0]
    out = []
    if any(f'job="{job}"' in s["series"] for s in t["input_series"]):
        out.append("never-pushed case has a push of the drift job")
    if not t["input_series"]:
        out.append("never-pushed case needs a push of another job")
    first, last = t["alert_rule_test"]
    if first["exp_alerts"]:
        out.append("never-pushed case fires before for")
    labels = [{k: v for k, v in x["exp_labels"].items() if k != rules.SEVERITY} for x in last["exp_alerts"]]
    if labels != [{"job": job}]:
        out.append(f"never-pushed case must fire once with job={job}, got {labels}")
    return out


@pytest.mark.parametrize("which", ["real", "sentinel"])
def test_drift_report_stale_fires_when_never_pushed(which, request):
    d = request.getfixturevalue(which)
    expr = {r["alert"]: r["expr"] for r in rules.rules(d)["groups"][0]["rules"]}[rules.NEVER_PUSHED]
    assert f'absent({rules.PUSH_TIME}{{job="{d["drift_report"]["job_name"]}"}})' in expr
    assert never_pushed_problems(rules.promtool_tests(d), d) == []


def test_never_pushed_check_catches_a_missing_or_pushed_case(real):  # negative control
    t = rules.promtool_tests(real)
    assert never_pushed_problems(rules.promtool_tests(real, broken=True), real) == [
        "never-pushed case has a push of the drift job"]
    t["tests"] = [x for x in t["tests"] if not (rules.BAD not in " ".join(s["series"] for s in x["input_series"])
                                                and x["alert_rule_test"][0]["alertname"] == rules.NEVER_PUSHED)]
    assert never_pushed_problems(t, real) == ["want 1 never-pushed case, got 0"]
