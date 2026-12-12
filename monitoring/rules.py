"""Prometheus alert rules and their promtool unit tests, from the design.

Alerts: bgp_session_down, fabric_link_down, interface_errors, scrape_down, telemetry_stale, probe_failed (blackbox
probes of the management address, metric and jobs from monitoring.probes). Each `for`, window,
threshold and severity is a value of FabricDesign.monitoring_alerts; metric names and labels come from
monitoring.metrics (the rendered gNMIc subscriptions and prefix). The promtool tests give every alert a crafted
series that must fire and a healthy series that must stay silent.
"""
from __future__ import annotations

import re

from monitoring.design import MODULE_LABEL, seconds
from monitoring.probes import SUCCESS, job_names, success_selector
from monitoring.metrics import (SOURCE, by_port_group, device_labels, interface_label, metrics, rate_sum,
                                role_ports, selector)

RULES_FILE = "prometheus-rules.yml"
SEVERITY = "severity"  # alert label that carries monitoring_alerts.<alert>.severity
ALERTS = ("bgp_session_down", "fabric_link_down", "interface_errors", "scrape_down", "telemetry_stale", "probe_failed",
          "config_drift", "drift_report_stale")  # drift report alerts
PUSH_TIME = "push_time_seconds"  # Pushgateway: time of the last push of a group
NEVER_PUSHED = "drift_report_stale"  # the alert with a second case: no push at all (absent)
DRIFTING = ("drift", "unknown")
CLEAN = "no_change"  # lab.day2.drift statuses that alert (unknown = not proven clean, fail closed)
START = 0  # promtool test start (seconds)


def _by(labels: list[str]) -> str:
    return ", ".join(labels)


def _labels_text(labels: list[str]) -> str:
    return " ".join(f"{l}={{{{ $labels.{l} }}}}" for l in labels)


def exprs(d: dict) -> dict[str, str]:
    m = metrics(d)
    a = d["monitoring_alerts"]
    iface = interface_label(m)
    dev = device_labels(d)
    err = [m["if_in_errors"]["name"], m["if_out_errors"]["name"]]
    return {
        "bgp_session_down": f"{m['bgp_session_state']['name']} != {m['bgp_session_state']['up']}",
        "fabric_link_down": f"{by_port_group(d, m, 'if_oper_status', 'fabric')} != {m['if_oper_status']['up']}",
        "interface_errors": f"{rate_sum(err, dev + [iface], a['interface_errors']['window'])} "
                            f"> {a['interface_errors']['per_second']}",
        "scrape_down": f"{selector('up', [('job', '=', d['prometheus_scrape']['job_name'])])} == 0",
        "telemetry_stale": f"max by ({_by(dev)}) (changes({m['if_in_octets']['name']}"
                           f"[{a['telemetry_stale']['window']}])) == 0",
        "probe_failed": f"{success_selector(d)} == 0",  #
        **drift_exprs(d),
    }


def drift_selector(d: dict, name: str, extra: list[tuple[str, str, str]] = ()) -> str:
    return selector(name, [("job", "=", d["drift_report"]["job_name"]), *extra])


def drift_exprs(d: dict) -> dict[str, str]:
    """config_drift: more than max_devices devices in drift or unknown in the last report; drift_report_stale: no push
    for max_age (or never)."""
    e, a = d["drift_report"], d["monitoring_alerts"]
    bad = drift_selector(d, e["metric"], [(e["status_label"], "=~", "|".join(DRIFTING))])
    age = int(seconds(a["drift_report_stale"]["max_age"]))
    push = drift_selector(d, PUSH_TIME)
    return {"config_drift": f"sum by (job, instance) ({bad}) > {a['config_drift']['max_devices']}",
            "drift_report_stale": f"(time() - max by (job, instance) ({push}) > {age}) or absent({push})"}


def summaries(d: dict) -> dict[str, str]:
    m = metrics(d)
    a = d["monitoring_alerts"]
    iface = interface_label(m)
    bgp_keys = m["bgp_session_state"]["labels"]
    return {
        "bgp_session_down": f"BGP session not established: {_labels_text([SOURCE] + bgp_keys)}",
        "fabric_link_down": f"Fabric link not up: {_labels_text([SOURCE, iface])}",
        "interface_errors": f"Interface errors above {a['interface_errors']['per_second']}/s: "
                            f"{_labels_text([SOURCE, iface])}",
        "scrape_down": "Prometheus cannot scrape gNMIc: instance={{ $labels.instance }}",
        "telemetry_stale": f"No new gNMI counter samples for {a['telemetry_stale']['window']}: "
                           f"{_labels_text([SOURCE])}",
        "probe_failed": f"Management probe failed: {_labels_text([SOURCE, MODULE_LABEL, 'instance'])}",
        "config_drift": f"More than {a['config_drift']['max_devices']} device(s) in drift or unknown in the nightly drift "
                        f"report: {_labels_text(['job', 'instance'])}",
        "drift_report_stale": f"No nightly drift report pushed for {a['drift_report_stale']['max_age']}: "
                              f"{_labels_text(['job', 'instance'])}",
    }


def rules(d: dict) -> dict:
    a = d["monitoring_alerts"]
    e, s = exprs(d), summaries(d)
    return {"groups": [{"name": a["group"], "rules": [
        {"alert": n, "expr": e[n], "for": a[n]["for"], "labels": {SEVERITY: a[n]["severity"]},
         "annotations": {"summary": s[n]}} for n in ALERTS]}]}


# ---------------------------------------------------------------- promtool unit tests
BAD, OK = "probe-bad", "probe-ok"  # target names of the crafted series


def _series(name: str, labels: dict, values: str) -> dict:
    return {"series": selector(name, [(k, "=", v) for k, v in labels.items()]), "values": values}


def _expand(text: str, labels: dict) -> str:
    return re.sub(r"\{\{ \$labels\.(\w+) \}\}", lambda x: labels.get(x.group(1), ""), text)


def promtool_tests(d: dict, rule_file: str = RULES_FILE, broken: bool = False) -> dict:
    """promtool test rules file. broken=True gives the healthy series the bad values, so promtool must fail."""
    m = metrics(d)
    a = d["monitoring_alerts"]
    step = d["prometheus_scrape"]["interval"]
    step_s = seconds(step)
    iface = interface_label(m)
    role = d["monitoring_port_groups"]["role_label"]
    dev = {SOURCE: BAD, **{l: f"probe-{l}" for l in d["monitoring_target_labels"]}}
    s = summaries(d)

    def at(*durations: str) -> tuple[str, int]:
        """eval time after the window and for of an alert (plus two steps), and the sample count to get there."""
        t = sum(seconds(x) for x in durations) + 2 * step_s
        return f"{int(t)}s", int(t // step_s) + 1

    def case(name: str, inputs: list[dict], firing: list[dict], *durations: str) -> dict:
        t, _ = at(*durations)
        exp = [{"exp_labels": {**lb, SEVERITY: a[name]["severity"]},
                "exp_annotations": {"summary": _expand(s[name], lb)}} for lb in firing]
        return {"interval": step, "input_series": inputs, "alert_rule_test": [
            {"eval_time": f"{START}s", "alertname": name, "exp_alerts": []},  # pending, not firing, before `for`
            {"eval_time": t, "alertname": name, "exp_alerts": exp}]}

    tests = []
    # bgp_session_down
    _, n = at(a["bgp_session_down"]["for"])
    b = m["bgp_session_state"]
    bad = {**dev, **{k: "probe" for k in b["labels"]}}
    ok = {**bad, SOURCE: OK}
    tests.append(case("bgp_session_down", [
        _series(b["name"], bad, f"{b['down']}x{n}"),
        _series(b["name"], ok, f"{b['down' if broken else 'up']}x{n}")], [bad], a["bgp_session_down"]["for"]))
    # fabric_link_down: a fabric port down fires; the same port up and a non-fabric port down stay silent
    _, n = at(a["fabric_link_down"]["for"])
    o = m["if_oper_status"]
    r, ports = next(iter(role_ports(d, "fabric").items()))
    other = next(f"{ports[0]}{i}" for i in range(len(ports) + 1) if f"{ports[0]}{i}" not in ports)
    bad = {**dev, role: r, iface: ports[0]}
    ok = {**bad, SOURCE: OK}
    host = {**bad, iface: other}
    tests.append(case("fabric_link_down", [
        _series(o["name"], bad, f"{o['down']}x{n}"),
        _series(o["name"], ok, f"{o['down' if broken else 'up']}x{n}"),
        _series(o["name"], host, f"{o['down']}x{n}")], [bad], a["fabric_link_down"]["for"]))
    # interface_errors: errors at twice the threshold fire; no new errors stay silent
    e = a["interface_errors"]
    _, n = at(e["window"], e["for"])
    inc = 2 * e["per_second"] * step_s
    inc = int(inc) if float(inc).is_integer() else inc
    bad = {**dev, iface: "probe-if"}
    ok = {**bad, SOURCE: OK}
    tests.append(case("interface_errors", [
        _series(m["if_in_errors"]["name"], bad, f"0+{inc}x{n}"),
        _series(m["if_out_errors"]["name"], bad, f"0x{n}"),
        _series(m["if_in_errors"]["name"], ok, f"0+{inc if broken else 0}x{n}"),
        _series(m["if_out_errors"]["name"], ok, f"0x{n}")], [bad], e["window"], e["for"]))
    # scrape_down
    _, n = at(a["scrape_down"]["for"])
    bad = {"job": d["prometheus_scrape"]["job_name"], "instance": BAD}
    ok = {**bad, "instance": OK}
    tests.append(case("scrape_down", [_series("up", bad, f"0x{n}"),
                                      _series("up", ok, f"{0 if broken else 1}x{n}")],
                      [bad], a["scrape_down"]["for"]))
    # telemetry_stale: a counter that stops moving fires; a moving counter stays silent
    st = a["telemetry_stale"]
    _, n = at(st["window"], st["for"])
    bad_if = {**dev, iface: "probe-if"}
    ok_if = {**bad_if, SOURCE: OK}
    tests.append(case("telemetry_stale", [
        _series(m["if_in_octets"]["name"], bad_if, f"1x{n}"),
        _series(m["if_in_octets"]["name"], ok_if, f"1x{n}" if broken else f"1+1x{n}")],
        [dev], st["window"], st["for"]))
    # probe_failed: a failed probe fires; a succeeding probe and a failed series of a job outside the probe jobs stay
    # silent
    _, n = at(a["probe_failed"]["for"])
    module, job = next(iter(job_names(d).items()))
    bad = {"job": job, MODULE_LABEL: module, "instance": BAD, **dev}
    ok = {**bad, SOURCE: OK, "instance": OK}
    other = {**bad, "job": f"{job}_{BAD}"}  # a job outside the probe jobs
    tests.append(case("probe_failed", [
        _series(SUCCESS, bad, f"0x{n}"),
        _series(SUCCESS, ok, f"{0 if broken else 1}x{n}"),
        _series(SUCCESS, other, f"0x{n}")], [bad], a["probe_failed"]["for"]))
    # config_drift: one drift device above max_devices fires; a report with every count at max_devices stays silent;
    # the no_change count never alerts
    e = d["drift_report"]
    _, n = at(a["config_drift"]["for"])
    mx = a["config_drift"]["max_devices"]
    bad = {"job": e["job_name"], "instance": BAD}
    ok = {**bad, "instance": OK}
    st = e["status_label"]
    tests.append(case("config_drift", [
        _series(e["metric"], {**bad, st: DRIFTING[0]}, f"{mx + 1}x{n}"),
        _series(e["metric"], {**bad, st: DRIFTING[1]}, f"0x{n}"),
        _series(e["metric"], {**ok, st: DRIFTING[0]}, f"{mx + 1 if broken else mx}x{n}"),
        _series(e["metric"], {**ok, st: DRIFTING[1]}, f"0x{n}"),
        _series(e["metric"], {**ok, st: CLEAN}, f"{mx + 9}x{n}")], [bad], a["config_drift"]["for"]))
    # drift_report_stale: a push time that stops moving fires after max_age; a push every step stays silent
    s_ = a["drift_report_stale"]
    _, n = at(s_["max_age"], s_["for"])
    tests.append(case("drift_report_stale", [
        _series(PUSH_TIME, bad, f"0x{n}"),
        _series(PUSH_TIME, ok, f"0x{n}" if broken else f"0+{int(step_s)}x{n}")], [bad], s_["max_age"], s_["for"]))
    # drift_report_stale, never pushed: no push time of the drift job at all fires through absent(), after
    # `for`, with the job label only; a push time of another job does not count. broken: the drift job did push.
    _, n = at(s_["for"])
    never = {"job": e["job_name"]}
    other = {**never, "instance": OK} if broken else {"job": f"{e['job_name']}_{OK}", "instance": OK}
    inputs = [_series(PUSH_TIME, other, f"0+{int(step_s)}x{n}")]
    tests.append({"interval": step, "input_series": inputs, "alert_rule_test": [
        {"eval_time": f"{START}s", "alertname": "drift_report_stale", "exp_alerts": []},
        {"eval_time": at(s_["for"])[0], "alertname": "drift_report_stale", "exp_alerts": [
            {"exp_labels": {**never, SEVERITY: s_["severity"]},
             "exp_annotations": {"summary": _expand(s["drift_report_stale"], never)}}]}]})
    return {"rule_files": [rule_file], "evaluation_interval": step, "tests": tests}
