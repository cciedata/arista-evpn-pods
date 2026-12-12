"""Offline tests for monitoring/ (no network): targets from a fixture Infrahub reply, config render scan, env writer."""
from __future__ import annotations

import ast
import copy
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from monitoring import env, probes, render, targets
from monitoring.design import SHAPES, DesignError, monitoring_addresses, parse_design

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------- fixtures
def design_from_objects() -> dict:
    """The real FabricDesign row of objects/07-design.yml."""
    for doc in yaml.safe_load_all((ROOT / "objects" / "07-design.yml").read_text()):
        for row in (doc or {}).get("spec", {}).get("data", []):
            if row.get("name") == "global":
                return row
    raise AssertionError("no global FabricDesign row")


def reply_for(values: dict, oob: dict | None = None) -> dict:
    sites = [{"node": {"name": {"value": n}, "oob_block": {"node": {"prefix": {"value": p}}}}}
             for n, p in (oob or {}).items()]
    return {"FabricDesign": {"edges": [{"node": {k: {"value": v} for k, v in values.items()}}]},
            "LocationSite": {"edges": sites}}


# Every value differs from the real design, so a literal that was typed into the code shows up in the scan.
SENTINEL = {
    "mgmt_vrf": "qvrf", "gnmi_transport_name": "qtransport", "gnmi_port": 61234, "monitoring_platform": "QPlatform", "telemetry_user": "qtel-user",
    "telemetry_secret": {"path": "qsecret", "field": "qfield"},
    "monitoring_subscriptions": [
        {"name": "qsub-a", "paths": ["/qa/qb/state/qc"], "mode": "sample", "interval": "17s"},
        {"name": "qsub-b", "paths": ["/qd/qe[name=qf]/qg", "/qh/qi"], "mode": "on-change"}],
    "monitoring_state_codes": [{"name": "qcodes-a", "value_name": "qstate$", "codes": {"QONE": 41, "QTWO": 42}}],
    "monitoring_target_labels": {"qdc": "site.name", "qhall": "hall.name", "qpod": "pod.name", "qrole": "role"},
    "monitoring_label_renames": [{"match": "^qlong_label$", "name": "qshort"}],
    "gnmic_encoding": "qenc", "gnmic_insecure": False,
    "gnmic_targets_loader": {"path": "/qdir/qtargets.yaml", "interval": "19s"},
    "gnmic_prometheus_output": {"listen_port": 61235, "path": "/qmetrics", "metric_prefix": "qprefix",
                                "strings_as_labels": True, "expiration": "23s"},
    "prometheus_scrape": {"interval": "29s", "job_name": "qjob"}, "prometheus_listen_port": 61236,
    "prometheus_retention_days": 77, "gnmic_image": "qimg/a:q1", "prometheus_image": "qimg/b:q2",
    "monitoring_oob_subnet_index": 201, "monitoring_oob_slots": {"gnmic": 3, "prometheus": 5, "grafana": 6, "blackbox": 7,
                                                                 "evpn_exporter": 8, "pushgateway": 9,
                                                                 "alertmanager": 10},
    "oob_block_prefix_length": 16, "oob_subnet_prefix_length": 24, "oob_host_offset": 13,
    "dc_block_prefix_length": 11, "pod_block_prefix_length": 18, "central_block_index": 5, "stretch_block_index": 9,
    "grafana_datasource": {"name": "qds", "uid": "quid", "access": "qaccess", "editable": True, "is_default": False},
    "grafana_dashboard_provider": {"folder": "qfolder", "path": "/qdash", "disable_deletion": False,
                                   "allow_ui_updates": True},
    # monitoring M4/M5; leaves sit under the qsub-a / qsub-b paths above
    "monitoring_metric_paths": {
        "bgp_session_state": {"path": "/qd/qe[name=*]/qg/qlong[label=*]/qstate", "up_state": "QTWO"},
        "if_oper_status": {"path": "/qh/qi/qb[qn=*]/qstate", "up_state": "QTWO"},
        **{f"if_{k}": {"path": f"/qa/qb[qn=*]/state/qc/q{k.replace('_', '-')}"}
           for k in ("in_octets", "out_octets", "in_errors", "out_errors", "in_discards", "out_discards")}},
    "monitoring_alerts": {"group": "qgroup", "bgp_session_down": {"for": "3m", "severity": "qcrit"},
                          "fabric_link_down": {"for": "4m", "severity": "qcrit"},
                          "interface_errors": {"for": "6m", "severity": "qwarn", "window": "7m", "per_second": 3},
                          "scrape_down": {"for": "8m", "severity": "qcrit"},
                          "telemetry_stale": {"for": "9m", "severity": "qwarn", "window": "11m"},
                          "probe_failed": {"for": "12m", "severity": "qcrit"},
                          "config_drift": {"for": "14m", "severity": "qwarn", "max_devices": 0},
                          "drift_report_stale": {"for": "15m", "severity": "qwarn", "max_age": "2d"}},
    "monitoring_port_groups": {"role_label": "qrole",
                               "fabric": {"qleafrole": ["leaf_uplink_ports"], "qspinerole": ["pod_spine_uplink_ports"]},
                               "uplink": {"qleafrole": ["leaf_uplink_ports"]}},
    "monitoring_dashboards": {"uid_prefix": "quid-dash", "title_prefix": "Qtitle", "tags": ["qtag"], "refresh": "31s",
                              "time_from": "now-7h", "top_n": 7, "pod_label": "qpod", "device_variable": "qdevice"},
    "leaf_uplink_ports": ["qe1/1", "qe2/1"], "pod_spine_uplink_ports": ["qe9/1"],
    # monitoring M6; icmp and tcp are blackbox_exporter prober names (tool keywords)
    "monitoring_blackbox_image": "qimg/c:q3",
    # Grafana image, admin user and listen port
    "grafana_image": "qimg/d:q4", "grafana_admin_user": "qadmin", "grafana_listen_port": 61239,
    "monitoring_probes": {"listen_port": 61237, "interval": "37s", "scrape_timeout": "33s", "probe_timeout": "27s",
                          "job_prefix": "qprobe", "modules": {"qping": {"prober": "icmp"},
                                                              "qapi": {"prober": "tcp", "port": 61238},
                                                              "qgnmi": {"prober": "tcp", "port_from": "gnmi_port"}}},
    # MON-6 EVPN route counts per route type (monitoring.evpn); http / https are the eAPI scheme keywords
    "eapi_protocol": "http", "monitoring_evpn_exporter_image": "qimg/e:q5",
    "monitoring_evpn_counts": {"listen_port": 61240, "path": "/qevpn", "job_name": "qevpnjob", "interval": "41s",
                               "scrape_timeout": "39s", "eapi_timeout": "38s", "verify_tls": True, "probe_module": "qapi",
                               "metric": "qroutes", "type_label": "qtype", "count_key": "qRoutes",
                               "route_types": {"qt2": "show qa qt2", "qt5": "show qa qt5 qv4"},
                               "panel_title": "Qevpn panel"},
    # nightly drift report and alert delivery; webhook / email targets empty = UI only
    "drift_report": {"schedule": "*-*-* 03:17:00", "randomized_delay": "43m", "run_timeout": "5h", "render_timeout": "47s",
                     "max_workers": 6, "eapi_timeout": "49s", "verify_tls": True, "unit_name": "qdrift",
                     "job_name": "qdriftjob", "metric": "qdrift_devices", "status_label": "qstatus",
                     "listen_port": 61241, "push_timeout": "13s"},
    "monitoring_pushgateway_image": "qimg/f:q6", "monitoring_alertmanager_image": "qimg/g:q7",
    "monitoring_alert_delivery": {"listen_port": 61242, "group_by": ["alertname", "qdc"], "group_wait": "53s",
                                  "group_interval": "59s", "repeat_interval": "61m", "send_resolved": True,
                                  "notify_severities": ["qcrit"], "webhook_urls": [],
                                  "email": {"to": [], "from": "", "smarthost": "", "require_tls": True}},
}


def node(name, site="DC1", hall="DC1-H1", pod="DC1-POD01", role="leaf", addr="10.0.0.1/24", platform="QPlatform"):
    def rel(v):
        return {"node": None} if v is None else {"node": {"name": {"value": v}}}
    return {"node": {"name": {"value": name}, "role": {"value": role}, "site": rel(site), "hall": rel(hall),
                     "pod": rel(pod), "platform": rel(platform),
                     "primary_address": {"node": None} if addr is None else {"node": {"address": {"value": addr}}}}}


def devices():
    return [node("DC1-L1"), node("DC1-L2", addr="10.0.0.2/24"), node("DC1-S1", role="pod_spine", addr="10.0.0.3/24"),
            node("DC1-SS1", pod=None, role="super_spine", addr="10.0.0.4/24"),
            node("DC2-L1", site="DC2", hall="DC2-H1", pod="DC2-POD01", addr="10.1.0.1/24")]


OOB = {"QS1": "172.20.0.0/16"}


@pytest.fixture(scope="module")
def sentinel():
    return parse_design(reply_for(SENTINEL, OOB))


@pytest.fixture(scope="module")
def real():
    d = copy.deepcopy(design_from_objects())
    return parse_design(reply_for(d, {"S": "10.200.0.0/16", "T": "10.201.0.0/16"}))


# ---------------------------------------------------------------- design
def test_real_design_values_parse(real):
    assert set(real) == set(SHAPES) | {"site_oob_blocks", "port_lists"}


def test_design_schema_has_every_attribute():
    schema = yaml.safe_load((ROOT / "schemas" / "design.yml").read_text())
    names = {a["name"] for n in schema["nodes"] if n["name"] == "Design" for a in n["attributes"]}
    assert set(SHAPES) <= names
    q = (ROOT / "queries" / "monitoring_design.gql").read_text()
    assert all(re.search(rf"\b{a}\b", q) for a in SHAPES)


def test_design_missing_or_wrong_value_fails():  # negative control
    for attr in ("gnmi_port", "monitoring_subscriptions", "grafana_datasource"):
        bad = dict(SENTINEL)
        bad.pop(attr)
        with pytest.raises(DesignError, match=attr):
            parse_design(reply_for(bad))
    with pytest.raises(DesignError, match="gnmi_port"):
        parse_design(reply_for({**SENTINEL, "gnmi_port": "6030"}))
    with pytest.raises(DesignError, match="mode sample needs interval"):
        parse_design(reply_for({**SENTINEL, "monitoring_subscriptions": [
            {"name": "x", "paths": ["/x"], "mode": "sample"}]}))


# ---------------------------------------------------------------- monitoring OOB subnet
def test_monitoring_addresses_follow_the_oob_rule(real):
    assert monitoring_addresses(real, "S") == {"gnmic": "10.200.255.10", "prometheus": "10.200.255.11",
                                               "grafana": "10.200.255.12", "blackbox": "10.200.255.13",
                                               "evpn_exporter": "10.200.255.210",  # MON-6: past the lab cEOS hosts
                                               "pushgateway": "10.200.255.211",  # drift report
                                               "alertmanager": "10.200.255.212"}
    assert monitoring_addresses(real, "T")["gnmic"] == "10.201.255.10"


def test_monitoring_subnet_never_reaches_a_pod_or_reserved_index(real):
    i = real["monitoring_oob_subnet_index"]
    pod_indexes = 1 << (real["pod_block_prefix_length"] - real["dc_block_prefix_length"])
    assert i >= pod_indexes and i not in (real["central_block_index"], real["stretch_block_index"])
    assert i < 1 << (real["oob_subnet_prefix_length"] - real["oob_block_prefix_length"])
    for doc in yaml.safe_load_all((ROOT / "objects" / "08-lab-pods.yml").read_text()):
        for pod in (doc or {}).get("spec", {}).get("data", []):
            assert pod["pod_index"] < i, pod["name"]


def test_monitoring_subnet_collision_fails(real):  # negative control
    base = copy.deepcopy(design_from_objects())
    for bad, why in ((127, "can be a pod"), (64, "can be a pod"), (256, "outside")):
        with pytest.raises(DesignError, match=why):
            parse_design(reply_for({**base, "monitoring_oob_subnet_index": bad}, {"S": "10.200.0.0/16"}))
    with pytest.raises(DesignError, match="share a slot"):
        parse_design(reply_for({**base, "monitoring_oob_slots": {"a": 0, "b": 0}}, {"S": "10.200.0.0/16"}))


# ---------------------------------------------------------------- targets
def test_targets_one_per_device_with_labels(sentinel):
    t = targets.build_targets(devices(), sentinel)
    assert len(t) == len(devices()) == 5
    assert t["10.0.0.1:61234"] == {"name": "DC1-L1", "event-tags": {
        "qdc": "DC1", "qhall": "DC1-H1", "qpod": "DC1-POD01", "qrole": "leaf"}}
    assert "qpod" not in t["10.0.0.4:61234"]["event-tags"]  # no pod: no label
    assert t["10.1.0.1:61234"]["event-tags"]["qdc"] == "DC2"


def test_stand_ins_without_the_monitored_platform_are_left_out(sentinel):  # negative control
    stand_ins = [node("DC1-FW1-1", role="firewall", platform=None, addr="10.0.9.1/24"),
                 node("DC1-ISP1", role="isp_router", platform="Other", addr="10.0.9.2/24")]
    t = targets.build_targets(devices() + stand_ins, sentinel)
    assert len(t) == 5 and not {"DC1-FW1-1", "DC1-ISP1"} & {v["name"] for v in t.values()}


def test_targets_site_filter_and_ipv6(sentinel):
    assert len(targets.build_targets(devices(), sentinel, site="DC2")) == 1
    with pytest.raises(targets.TargetsError, match="no monitored device matched"):
        targets.build_targets([node("x", platform="Other")], sentinel)
    with pytest.raises(targets.TargetsError, match="no monitored device matched"):
        targets.build_targets(devices(), sentinel, site="DC9")
    t = targets.build_targets([node("v6", addr="2001:db8::1/64")], sentinel)
    assert list(t) == ["[2001:db8::1]:61234"]


@pytest.mark.parametrize("addr", [None, "", "not-an-ip"])
def test_target_without_management_address_fails_loudly(sentinel, addr):  # negative control
    devs = devices() + [node("DC1-BAD", addr=addr)]
    with pytest.raises(targets.TargetsError, match="DC1-BAD"):
        targets.build_targets(devs, sentinel)


def test_target_duplicates_and_missing_fields_fail(sentinel):
    with pytest.raises(targets.TargetsError, match="share management address"):
        targets.build_targets(devices() + [node("DC1-DUP", addr="10.0.0.1/24")], sentinel)
    with pytest.raises(targets.TargetsError, match="appears twice"):
        targets.build_targets(devices() + [node("DC1-L1", addr="10.9.9.9/24")], sentinel)
    odd = devices()
    del odd[0]["node"]["hall"]
    with pytest.raises(targets.TargetsError, match="not in the reply"):
        targets.build_targets(odd, sentinel)


class FakeClient:
    def __init__(self, edges, count=None):
        self.edges, self.count, self.calls = edges, len(edges) if count is None else count, []

    def execute_graphql(self, query, variables, branch_name):
        self.calls.append((variables["offset"], branch_name))
        o, n = variables["offset"], variables["limit"]
        return {"DcimDevice": {"count": self.count, "edges": self.edges[o:o + n]}}


def test_fetch_devices_pages_and_checks_count(monkeypatch):
    monkeypatch.setattr(targets, "PAGE", 2)
    c = FakeClient(devices())
    assert len(targets.fetch_devices(c, "br")) == 5 and [o for o, _ in c.calls] == [0, 2, 4]
    with pytest.raises(targets.TargetsError, match="does not match"):
        targets.fetch_devices(FakeClient(devices(), count=9), "br")


# ---------------------------------------------------------------- render
STRUCTURAL = {"stream", "file", "prometheus", "value", "name", "int", "to-int", "label-renames", "http", "d",
              "storage.tsdb.retention.time", "web.listen-address",
              "prometheus-rules.yml",  # file name of the rule file, next to prometheus.yml
              # blackbox probe jobs: Prometheus relabel keywords, the probe path, the file_sd file
              "__param_module", "__address__", "__param_target", "instance", "keep", "probe", "probe-targets.yml",
              "modules", "prober", "timeout", "icmp", "tcp",
              "labeldrop", "module",  # EVPN count job (MON-6): drops the probe module label
              "__evpn_overlay", "true"}  # EVPN count job (MON-6): keeps the entries of EVPN overlay devices (file_sd label)
TOKEN = re.compile(r"[A-Za-z0-9_]+(?:[.\-][A-Za-z0-9_]+)*")


def leaves(obj):
    if isinstance(obj, dict):
        for v in obj.values():
            yield from leaves(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from leaves(v)
    elif isinstance(obj, (str, int, float)) and not isinstance(obj, bool):
        yield str(obj)


def design_leaves(obj):
    """Scalars of the design values, dict keys included (state-code names are keys)."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k)
            yield from design_leaves(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from design_leaves(v)
    elif obj is not None and not isinstance(obj, bool):
        yield str(obj)


def unexplained(rendered_docs, design_values) -> list[str]:
    """Tokens of rendered scalar values that come neither from the design values nor from the tool keywords."""
    known = {t for leaf in design_leaves(design_values) for t in TOKEN.findall(leaf)} | STRUCTURAL

    def ok(t):  # "<design number>d": the retention flag value, unit d is a keyword
        m = re.fullmatch(r"(\d+)d", t)
        return t in known or t == "1" or bool(m and m.group(1) in known)  # "1" is the apiVersion of the Grafana files
    return sorted({t for doc in rendered_docs for leaf in leaves(doc) for t in TOKEN.findall(leaf) if not ok(t)})


def rendered_docs(d, site):
    files = render.render_all(d, site)
    docs = [yaml.safe_load(files[n]) for n in ("gnmic.yaml", "prometheus.yml", "grafana-datasource.yml",
                                                "grafana-dashboards.yml", "blackbox.yml")]
    return docs + [files["prometheus.args"].split()]


def test_render_values_come_from_design(sentinel):
    docs = rendered_docs(sentinel, "QS1")
    known = SENTINEL | {"computed": [monitoring_addresses(sentinel, "QS1"),  # addresses and probe job names
                                     probes.job_names(sentinel)]}  # addresses are computed from the design
    assert unexplained(docs, known) == []
    g, p, ds, dp, bb, args = docs
    assert g["subscriptions"]["qsub-a"] == {"paths": ["/qa/qb/state/qc"], "mode": "stream", "stream-mode": "sample",
                                            "sample-interval": "17s"}
    assert "sample-interval" not in g["subscriptions"]["qsub-b"] and len(g["subscriptions"]) == 2
    assert g["outputs"]["prom"]["listen"] == ":61235" and g["outputs"]["prom"]["metric-prefix"] == "qprefix"
    assert g["outputs"]["prom"]["event-processors"] == ["qcodes-a", "to-int", "label-renames"]
    assert g["processors"]["qcodes-a"]["event-strings"]["transforms"][1]["replace"] == {
        "apply-on": "value", "old": "^QTWO$", "new": "42"}
    assert p["scrape_configs"][0]["static_configs"][0]["targets"] == ["172.20.201.16:61235"]
    assert p["global"]["scrape_interval"] == "29s"
    assert ds["datasources"][0]["url"] == "http://172.20.201.18:61236" and ds["datasources"][0]["isDefault"] is False
    assert ds["datasources"][0]["jsonData"]["timeInterval"] == "29s"
    assert args == ["--storage.tsdb.retention.time=77d", "--web.listen-address=:61236"]
    assert dp["providers"][0]["options"]["path"] == "/qdash"
    # blackbox: exporter at slot 7, one job per module keeping only its module
    assert bb == {"modules": {"qping": {"prober": "icmp", "timeout": "27s"}, "qapi": {"prober": "tcp", "timeout": "27s"},
                              "qgnmi": {"prober": "tcp", "timeout": "27s"}}}
    jobs = {j["job_name"]: j for j in p["scrape_configs"][1:] if j["job_name"] in probes.job_names(sentinel).values()}
    assert list(jobs) == ["qprobe_qping", "qprobe_qapi", "qprobe_qgnmi"]
    for module, j in zip(("qping", "qapi", "qgnmi"), jobs.values()):
        assert j["scrape_interval"] == "37s" and j["scrape_timeout"] == "33s" and j["metrics_path"] == "/probe"
        assert j["file_sd_configs"] == [{"files": ["probe-targets.yml"]}]
        assert j["relabel_configs"][0] == {"source_labels": ["__param_module"], "regex": module, "action": "keep"}
        assert j["relabel_configs"][-1] == {"target_label": "__address__", "replacement": "172.20.201.20:61237"}


def test_scan_flags_planted_literal(sentinel):  # negative control for the scan
    docs = rendered_docs(sentinel, "QS1")
    known = SENTINEL | {"computed": [monitoring_addresses(sentinel, "QS1"),  # addresses and probe job names
                                     probes.job_names(sentinel)]}
    assert unexplained(docs, known) == []
    docs[0]["outputs"]["prom"]["listen"] = ":6031"
    assert "6031" in unexplained(docs, known)
    docs[4]["modules"]["qping"]["timeout"] = "5s"  # a probe timeout typed into the code
    assert "5s" in unexplained(docs, known)


# ---------------------------------------------------------------- blackbox probes
def test_probe_targets_from_the_device_list(sentinel):
    devs = [*devices(), node("DC1-V6", addr="2001:db8::7/64")]
    sd = probes.probe_targets(targets.monitored_devices(devs, sentinel, "DC1"), sentinel)
    names = sorted(n for n, _, _ in targets.monitored_devices(devs, sentinel, "DC1"))
    assert len(sd) == 3 * len(names) == 3 * len(targets.build_targets(devs, sentinel, "DC1"))
    by = {(e["labels"]["module"], e["labels"]["source"]): e for e in sd}
    assert by[("qping", "DC1-L1")] == {"targets": ["10.0.0.1"], "labels": {
        "__param_module": "qping", "module": "qping", "source": "DC1-L1", "qdc": "DC1", "qhall": "DC1-H1",
        "qpod": "DC1-POD01", "qrole": "leaf"}}
    assert by[("qapi", "DC1-L1")]["targets"] == ["10.0.0.1:61238"]
    assert by[("qgnmi", "DC1-L1")]["targets"] == ["10.0.0.1:61234"]  # port_from gnmi_port
    assert by[("qgnmi", "DC1-V6")]["targets"] == ["[2001:db8::7]:61234"]
    assert by[("qping", "DC1-V6")]["targets"] == ["2001:db8::7"]
    assert "qpod" not in by[("qping", "DC1-SS1")]["labels"]  # no pod relationship, no label
    assert sd == probes.probe_targets(targets.monitored_devices(list(reversed(devs)), sentinel, "DC1"), sentinel)


def test_probe_targets_leave_out_stand_ins(sentinel):  # negative control
    devs = [*devices(), node("DC1-FW1", addr="10.0.0.9/24", platform="QOther")]
    sd = probes.probe_targets(targets.monitored_devices(devs, sentinel, "DC1"), sentinel)
    assert not any(e["labels"]["source"] == "DC1-FW1" for e in sd)


@pytest.mark.parametrize("change, why", [
    (lambda p: p["modules"].update(qx={"prober": "http"}), "prober must be one of"),
    (lambda p: p["modules"].update(qx={"prober": "tcp"}), "exactly one of port, port_from"),
    (lambda p: p["modules"].update(qx={"prober": "tcp", "port": 70000}), "port is not a port"),
    (lambda p: p["modules"].update(qx={"prober": "tcp", "port_from": "gnmic_image"}), "not a port attribute"),
    (lambda p: p["modules"].update(qx={"prober": "icmp", "port": 1}), "takes no port"),
    (lambda p: p["modules"].update({"q-x": {"prober": "icmp"}}), "name needs letters"),
    (lambda p: p.update(probe_timeout="33s"), "probe_timeout < scrape_timeout <= interval"),
    (lambda p: p.update(scrape_timeout="41s"), "probe_timeout < scrape_timeout <= interval"),
    (lambda p: p.update(interval="soon"), "interval: not a duration"),
    (lambda p: p.update(job_prefix="q.p"), "job_prefix"),
    (lambda p: p.update(listen_port=0), "listen_port"),
    (lambda p: p.update(modules={}), "modules: empty"),
])
def test_probe_design_problems_fail(change, why):  # negative controls
    bad = copy.deepcopy(SENTINEL)
    change(bad["monitoring_probes"])
    with pytest.raises(DesignError, match=re.escape(why)):
        parse_design(reply_for(bad, OOB))


def test_module_label_must_not_be_a_target_label():  # negative control
    bad = copy.deepcopy(SENTINEL)
    bad["monitoring_target_labels"]["module"] = "role"
    with pytest.raises(DesignError, match="probe module label"):
        parse_design(reply_for(bad, OOB))


def test_probe_jobs_need_the_blackbox_slot(sentinel):  # negative control
    slots = {k: v for k, v in sentinel["monitoring_oob_slots"].items() if k != "blackbox"}
    with pytest.raises(render.RenderError, match="no slot for 'blackbox'"):
        render.prometheus_config({**sentinel, "monitoring_oob_slots": slots}, "QS1")


def test_real_design_probes_eapi_and_gnmi_ports(real):
    p = yaml.safe_load(render.render_all(real, "S")["prometheus.yml"])
    assert [j["job_name"] for j in p["scrape_configs"]] == ["gnmic", "probe_icmp", "probe_eapi", "probe_gnmi", "evpn",
                                                             "drift"]  # Pushgateway of the drift report
    assert p["scrape_configs"][1]["relabel_configs"][-1]["replacement"] == "10.200.255.13:9115"
    sd = probes.probe_targets([("X", "10.0.0.1", {})], real)
    assert [e["targets"][0] for e in sd] == ["10.0.0.1", "10.0.0.1:443", f"10.0.0.1:{real['gnmi_port']}"]


def test_real_design_renders(real):
    files = render.render_all(real, "S")
    assert "stream-mode: on-change" in files["gnmic.yaml"] and "L2VPN" not in files["gnmic.yaml"]
    assert "afi-safis/afi-safi/state/prefixes" in files["gnmic.yaml"]  # every AFI, EVPN included, by the wildcard
    assert "10.200.255.10:9804" in files["prometheus.yml"] and "retention.time=30d" in files["prometheus.args"]


def test_missing_collector_fails(sentinel):
    for site in ("QS9",):
        with pytest.raises(render.RenderError, match="QS9"):
            render.prometheus_config(sentinel, site)
    with pytest.raises(render.RenderError, match="no oob_block"):
        render.grafana_datasource({**sentinel, "site_oob_blocks": {}}, "QS1")
    with pytest.raises(render.RenderError, match="no slot"):
        render.prometheus_config({**sentinel, "monitoring_oob_slots": {"qgrafana": 6}}, "QS1")


LITERAL_RES = [re.compile(r"^\d+(\.\d+)?[smhd]$"), re.compile(r"\d+\.\d+\.\d+\.\d+"), re.compile(r"(?i)dc\d"),
               re.compile(r"\b\d{4,5}\b")]


def source_literals(text: str) -> list[str]:
    """String and integer constants (docstrings left out) that look like a port, interval, address, DC name."""
    tree = ast.parse(text)
    doc_ids = {id(n.body[0].value) for n in ast.walk(tree)
               if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef)) and n.body
               and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
    bad = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Constant) or id(n) in doc_ids:
            continue
        if isinstance(n.value, bool):
            continue
        if isinstance(n.value, int) and n.value >= 1000:
            bad.append(str(n.value))
        elif isinstance(n.value, str) and any(r.search(n.value) for r in LITERAL_RES):
            bad.append(n.value)
    return bad


def test_no_design_literal_in_monitoring_sources():
    files = sorted((ROOT / "monitoring").glob("*.py"))
    assert len(files) >= 5
    found = {f.name: source_literals(f.read_text()) for f in files}
    assert {k: v for k, v in found.items() if v} == {}


def test_source_scan_flags_planted_literal():  # negative control
    assert source_literals('PORT = 6030\nX = "10s"\nY = "10.1.1.1"\nZ = "DC9-S1"\n') == ["6030", "10s", "10.1.1.1",
                                                                                         "DC9-S1"]


# ---------------------------------------------------------------- env writer
def git_init(path: Path):
    subprocess.run(["git", "init", "-q", str(path)], check=True)


def test_env_refuses_unignored_path_inside_repo(tmp_path):  # negative control
    git_init(tmp_path)
    with pytest.raises(env.EnvError, match="not git-ignored"):
        env.write_env(tmp_path / "secrets", "u", "pw")
    assert not (tmp_path / "secrets").exists()


def test_env_writes_mode_600_when_ignored_or_outside_repo(tmp_path):
    repo = tmp_path / "repo"
    git_init(repo)
    (repo / ".gitignore").write_text("secrets/\n")
    p = env.write_env(repo / "secrets", "qtel-user", "pw-1")
    assert p.read_text() == "GNMIC_USERNAME='qtel-user'\nGNMIC_PASSWORD='pw-1'\n"
    assert (p.stat().st_mode & 0o777) == 0o600 and (p.parent.stat().st_mode & 0o777) == 0o700
    q = env.write_env(tmp_path / "plain", "u", "pw-2")
    assert (q.stat().st_mode & 0o777) == 0o600


def test_env_keeps_mode_of_existing_folder_and_narrows_existing_file(tmp_path):
    d = tmp_path / "shared"
    d.mkdir()
    d.chmod(0o755)
    (d / env.ENV_FILE).write_text("old\n")
    (d / env.ENV_FILE).chmod(0o644)
    p = env.write_env(d, "u", "pw")
    assert (d.stat().st_mode & 0o777) == 0o755 and (p.stat().st_mode & 0o777) == 0o600
    assert p.read_text() == "GNMIC_USERNAME='u'\nGNMIC_PASSWORD='pw'\n"


def test_main_vault_failure_is_an_error_line(monkeypatch, capsys, tmp_path, real):
    from monitoring import __main__ as cli

    class Boom:
        def __init__(self, *a, **k):
            raise cli.VaultError("vault read x/y: HTTP 403")
    monkeypatch.setattr(cli.targets, "sdk_client", lambda a, t: object())
    monkeypatch.setattr(cli.targets, "fetch_design_reply", lambda c, b, d: reply_for(design_from_objects()))
    monkeypatch.setattr(cli, "VaultClient", Boom)
    rc = cli.main(["env", "--address", "a", "--token-env", "T", "--branch", "b", "--design", "d", "--site", "S",
                   "--out-dir", str(tmp_path / "o"), "--vault-addr", "https://v", "--vault-token-env", "V",
                   "--vault-mount", "m", "--vault-prefix", "p", "--timeout", "1"])
    assert rc == 1 and "ERROR: vault read x/y: HTTP 403" in capsys.readouterr().err


def test_repo_gitignore_covers_secrets_folder():
    assert subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", "monitoring/secrets/gnmic.env"]).returncode == 0


class FakeVault:
    def __init__(self, data):
        self.data, self.paths = data, []

    def read(self, path):
        self.paths.append(path)
        return self.data


def test_read_password_from_vault_path_and_refusals():
    secret = {"path": "qsecret", "field": "qfield"}
    v = FakeVault({"qfield": "s3cret"})
    assert env.read_password(v, "DC1", secret) == "s3cret" and v.paths == ["DC1/qsecret"]
    for data in ({}, {"qfield": ""}, {"qfield": "a'b"}, {"qfield": "a\nb"}):
        with pytest.raises(env.EnvError) as ex:
            env.read_password(FakeVault(data), "DC1", secret)
        assert "a'b" not in str(ex.value)


def test_grafana_server_values_come_from_the_design(sentinel) -> None:  #
    doc = yaml.safe_load(render.render_all(sentinel, "QS1")["grafana-server.yml"])
    assert doc == {"address": monitoring_addresses(sentinel, "QS1")["grafana"], "admin_user": "qadmin", "http_port": 61239}
    for attr in ("grafana_image", "grafana_admin_user", "grafana_listen_port"):
        with pytest.raises(DesignError, match=attr):
            parse_design(reply_for({k: v for k, v in SENTINEL.items() if k != attr}, OOB))
    with pytest.raises(DesignError, match="grafana_listen_port"):
        parse_design(reply_for({**SENTINEL, "grafana_listen_port": 70000}, OOB))
