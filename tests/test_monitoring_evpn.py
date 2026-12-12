"""Offline tests of the EVPN route counts per route type (lab row MON-6): design values, the eAPI exporter, the render
(scrape job, exporter config, panels), the role (service, shape asserts, post-check) and the MON-6 judges.

The exporter runs for real against a local fake eAPI server (HTTP on 127.0.0.1), so the request it sends and the
exposition it returns are checked end to end. Every rule has a negative control.
"""
from __future__ import annotations

import copy
import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from lab.fullab import monitoring_rows as R
from monitoring import dashboards, evpn, render
from monitoring import evpn_exporter as X
from monitoring.design import DesignError, monitoring_addresses, parse_design
from tests.test_ansible_monitoring import (TASKS, compose_for, flag_env, image_problems, load, operator_inputs,
                                           rendered, devices, role_vars, task_named, walk)
from tests.test_monitoring import OOB, SENTINEL, design_from_objects, reply_for


@pytest.fixture(scope="module")
def sentinel():
    return parse_design(reply_for(SENTINEL, OOB))


@pytest.fixture(scope="module")
def real():
    return parse_design(reply_for(copy.deepcopy(design_from_objects()), {"S": "10.200.0.0/16"}))


# ---------------------------------------------------------------- design
def test_real_design_has_the_six_route_types(real):
    e = real["monitoring_evpn_counts"]
    assert sorted(e["route_types"]) == ["auto_discovery", "ethernet_segment", "imet", "ip_prefix_ipv4",
                                        "ip_prefix_ipv6", "mac_ip"]
    assert all(v.startswith("show bgp evpn route-type ") for v in e["route_types"].values())
    assert e["count_key"] == "evpnRoutes" and e["probe_module"] in real["monitoring_probes"]["modules"]


@pytest.mark.parametrize("mutate,why", [
    (lambda d: d["monitoring_evpn_counts"].update(listen_port=0), "listen_port: not a port"),
    (lambda d: d["monitoring_evpn_counts"].update(eapi_timeout="40s"), "eapi_timeout < scrape_timeout"),
    (lambda d: d["monitoring_evpn_counts"].update(probe_module="qping"), "not a tcp module"),
    (lambda d: d["monitoring_evpn_counts"].update(type_label="qpod"), "already a target label"),
    (lambda d: d["monitoring_evpn_counts"].update(job_name="qprobe_qapi"), "already a scrape job"),
    (lambda d: d["monitoring_evpn_counts"].update(metric="qprefix_routes"), "gNMIc metric prefix"),
    (lambda d: d["monitoring_evpn_counts"].update(route_types={}), "route_types"),
    (lambda d: d["monitoring_evpn_counts"].update(route_types={"qt2": "configure"}), "route_types"),
    (lambda d: d["monitoring_evpn_counts"].update(verify_tls="no"), "verify_tls"),
    (lambda d: d["monitoring_evpn_counts"].pop("count_key"), "missing keys"),
    (lambda d: d["monitoring_oob_slots"].pop("evpn_exporter"), "no slot for 'evpn_exporter'"),
    (lambda d: d.update(eapi_protocol="ftp"), "eapi_protocol"),
    (lambda d: d.pop("monitoring_evpn_exporter_image"), "monitoring_evpn_exporter_image: not set"),
])
def test_evpn_design_problems_fail(mutate, why):  # negative controls
    bad = copy.deepcopy(SENTINEL)
    mutate(bad)
    with pytest.raises(DesignError, match=why):
        parse_design(reply_for(bad, OOB))


def test_exporter_slot_is_off_the_lab_hosts(real):
    """The lab cEOS take the monitoring subnet hosts from offset 14 on (lab topology); slot 200 is .210."""
    a = monitoring_addresses(real, "S")
    assert a["evpn_exporter"] == "10.200.255.210" and len(set(a.values())) == len(a)


# ---------------------------------------------------------------- exporter (pure)
CFG = {"job_name": "qevpnjob", "listen_port": 0, "path": "/qevpn", "scheme": "http", "eapi_timeout": "5s",
       "verify_tls": True, "metric": "qroutes", "type_label": "qtype", "count_key": "qRoutes",
       "route_types": {"qt2": "show qa qt2", "qt5": "show qa qt5 qv4"}}


def reply(*n):
    return {"jsonrpc": "2.0", "id": "x", "result": [{}] + [{"qRoutes": {f"r{i}": {} for i in range(k)}} for k in n]}


def test_request_is_one_runcmds_with_enable_and_every_command():
    b = X.request_body(CFG)
    assert b["method"] == "runCmds" and b["params"] == {"version": 1, "format": "json",
                                                       "cmds": ["enable", "show qa qt2", "show qa qt5 qv4"]}


def test_counts_are_keys_of_the_count_key():
    assert X.counts(CFG, reply(3, 0)) == {"qt2": 3, "qt5": 0}
    text = X.exposition(CFG, {"qt2": 3, "qt5": 0})
    assert 'qroutes{qtype="qt2"} 3' in text and 'qroutes{qtype="qt5"} 0' in text and "# TYPE qroutes gauge" in text
    assert R.exposition_counts(text, "qroutes", "qtype") == {"qt2": 3, "qt5": 0}


@pytest.mark.parametrize("bad", [
    {"jsonrpc": "2.0", "id": "x", "error": {"code": 1002, "message": "invalid command"}},
    {"jsonrpc": "2.0", "id": "x", "result": [{}, {"qRoutes": {}}]},              # one result short
    {"jsonrpc": "2.0", "id": "x", "result": [{}, {"qRoutes": {}}, {"vrfs": {}}]},  # no count key
    [],
])
def test_bad_reply_is_an_error_never_a_zero(bad):  # negative controls
    with pytest.raises(X.ScrapeError):
        X.counts(CFG, bad)


@pytest.mark.parametrize("target", ["", "10.0.0.1", "10.0.0.1:443/x", "a b:1", "http://10.0.0.1:443"])
def test_bad_target_refused(target):  # negative controls
    with pytest.raises(X.ScrapeError, match="bad target"):
        X.scrape(CFG, target, "u", "p")


# ---------------------------------------------------------------- exporter end to end (fake eAPI on 127.0.0.1)
class FakeEapi:
    def __init__(self, body):
        self.body, self.seen = body, []
        me = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                n = int(self.headers["Content-Length"])
                me.seen.append((self.path, self.headers.get("Authorization"), json.loads(self.rfile.read(n))))
                b = json.dumps(me.body).encode() if not isinstance(me.body, bytes) else me.body
                self.send_response(200)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def log_message(self, *a):
                pass
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.target = f"127.0.0.1:{self.srv.server_address[1]}"


def exporter(cfg=CFG):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), X.handler(cfg, "quser", "qpass"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{srv.server_address[1]}"


def get(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def test_exporter_scrape_end_to_end():
    eapi, base = FakeEapi(reply(5, 2)), exporter()
    code, text = get(f"{base}/qevpn?target={eapi.target}")
    assert code == 200 and R.exposition_counts(text, "qroutes", "qtype") == {"qt2": 5, "qt5": 2}
    path, auth, body = eapi.seen[0]
    assert path == "/command-api" and auth == "Basic cXVzZXI6cXBhc3M="  # quser:qpass
    assert body["params"]["cmds"] == ["enable", "show qa qt2", "show qa qt5 qv4"]
    assert get(f"{base}/-/healthy")[0] == 200 and get(f"{base}/other")[0] == 404


def test_exporter_eapi_error_is_http_500():  # negative control
    eapi, base = FakeEapi({"jsonrpc": "2.0", "id": "x", "error": {"code": 1002, "message": "no"}}), exporter()
    code, text = get(f"{base}/qevpn?target={eapi.target}")
    assert code == 500 and "qroutes{" not in text
    eapi2 = FakeEapi(b"not json")
    assert get(f"{base}/qevpn?target={eapi2.target}")[0] == 500
    assert get(f"{base}/qevpn?target=127.0.0.1:1")[0] == 500  # nothing listens


def test_exporter_needs_the_login(tmp_path, monkeypatch):  # negative control
    p = tmp_path / "c.json"
    p.write_text(json.dumps(CFG))
    monkeypatch.delenv("GNMIC_USERNAME", raising=False)
    assert X.main(["x", str(p)]) == 1


# ---------------------------------------------------------------- render
def test_render_writes_exporter_config_and_code(sentinel):
    files = render.render_all(sentinel, "QS1")
    cfg = json.loads(files[evpn.CONFIG_FILE])
    assert cfg == {**CFG, "listen_port": 61240, "eapi_timeout": "38s", "path": "/qevpn"}
    assert files[evpn.EXPORTER_FILE] == evpn.EXPORTER_SOURCE.read_text()


def test_scrape_job_keeps_the_eapi_module_and_goes_to_the_exporter(sentinel):
    p = yaml.safe_load(render.render_all(sentinel, "QS1")["prometheus.yml"])
    j = [x for x in p["scrape_configs"] if x["job_name"] == "qevpnjob"]
    assert len(j) == 1
    j = j[0]
    assert j["metrics_path"] == "/qevpn" and j["scrape_interval"] == "41s" and j["scrape_timeout"] == "39s"
    assert j["relabel_configs"][0] == {"source_labels": ["__param_module"], "regex": "qapi", "action": "keep"}
    assert j["relabel_configs"][1] == {"source_labels": [evpn.OVERLAY_LABEL], "regex": evpn.OVERLAY_VALUE, "action": "keep"}
    assert {"regex": "module", "action": "labeldrop"} in j["relabel_configs"]
    addr = monitoring_addresses(sentinel, "QS1")["evpn_exporter"]
    assert j["relabel_configs"][-1] == {"target_label": "__address__", "replacement": f"{addr}:61240"}


def evpn_panels(d):
    t = d["monitoring_evpn_counts"]["panel_title"]
    return {uid: [p for p in doc["panels"] if p["title"] == t] for uid, doc in dashboards.dashboards(d).items()}


def test_one_evpn_panel_per_dashboard_scoped_right(sentinel):
    p = evpn_panels(sentinel)
    assert {k: len(v) for k, v in p.items()} == {"quid-dash-overview": 1, "quid-dash-qpod": 1, "quid-dash-qdevice": 1}
    ex = {k: v[0]["targets"][0]["expr"] for k, v in p.items()}
    assert ex["quid-dash-overview"] == 'sum by (qtype) (qroutes{job="qevpnjob"})'
    assert ex["quid-dash-qpod"] == 'sum by (qtype) (qroutes{job="qevpnjob",qpod="$qpod"})'
    assert ex["quid-dash-qdevice"] == 'qroutes{job="qevpnjob",source="$qdevice"}'
    assert all(v[0]["targets"][0]["legendFormat"] == "{{qtype}}" for v in p.values())


def test_existing_panels_unchanged(real):
    """Out of scope: existing panels. The render without the EVPN panel equals the base render (ids and queries)."""
    t = real["monitoring_evpn_counts"]["panel_title"]
    for doc in dashboards.dashboards(real).values():
        others = [p for p in doc["panels"] if p["title"] != t]
        assert [p["id"] for p in others] == list(range(1, len(others) + 1))
        assert all(evpn.route_selector(real).split("{")[0] not in x["expr"] for p in others for x in p["targets"])


# ---------------------------------------------------------------- role
def test_compose_service_from_rendered_files(sentinel):
    c, v = compose_for(sentinel, "QS1")
    s = c["services"]["evpn_exporter"]
    assert s["image"] == "qimg/e:q5" and s["env_file"] == ["gnmic.env"]
    assert s["networks"]["monitoring_net"]["ipv4_address"] == monitoring_addresses(sentinel, "QS1")["evpn_exporter"]
    assert s["command"] == ["python3", "/etc/evpn_exporter/evpn_exporter.py", "/etc/evpn_exporter/evpn-exporter.json"]
    assert s["volumes"] == ["./evpn:/etc/evpn_exporter:ro"]
    assert s["healthcheck"]["test"][-1] == "http://127.0.0.1:61240/-/healthy"
    assert "evpn_exporter" in c["services"]["prometheus"]["depends_on"] and image_problems(c) == []
    assert v["monitoring_stack_probe_job_names"] == ["qprobe_qping", "qprobe_qapi", "qprobe_qgnmi"]
    assert v["monitoring_stack_evpn_target_count"] == v["monitoring_stack_target_count"] == 5


def evpn_assert_results(v, files):
    shape = next(t for t in walk(load(TASKS)) if str(t.get("name", "")).startswith("Refuse rendered files"))
    lines = [x for x in shape["ansible.builtin.assert"]["that"] if "evpn" in x]
    assert len(lines) == 7
    env = flag_env(files)
    return [bool(env.compile_expression(x)(**v)) for x in lines]


def test_evpn_shape_assert_holds_and_refuses(sentinel):  # with its negative control
    files = rendered(sentinel, "QS1", devices(sentinel))
    assert evpn_assert_results(role_vars(operator_inputs(design=sentinel), files), files) == [True] * 7
    sd = yaml.safe_load(files["/r/probe-targets.yml"])
    files["/r/probe-targets.yml"] = yaml.safe_dump([x for x in sd if not (x["labels"]["__param_module"] == "qapi"
                                                                          and x["labels"]["source"] == "DC1-L1")])
    assert evpn_assert_results(role_vars(operator_inputs(design=sentinel), files), files)[4] is False  # eAPI entry per device


def test_evpn_post_check_and_restart(sentinel):
    t = task_named("Wait for every EVPN count target to be loaded and up")
    assert "monitoring_stack_evpn_target_count" in str(t["until"]) and "monitoring_stack_live_targets" in str(t["until"])
    cp = task_named("Copy the EVPN exporter code and config")
    assert cp["notify"] == "Restart the EVPN exporter"
    assert "Restart the EVPN exporter" in task_named("Copy the collector login env file")["notify"]
    assert "Restart the EVPN exporter" in {h["name"] for h in load(TASKS.parent.parent / "handlers" / "main.yml")}


def test_evpn_post_check_counts_up_targets(sentinel):  # with its negative control
    files = rendered(sentinel, "QS1", devices(sentinel))
    v = role_vars(operator_inputs(design=sentinel), files)
    until = " ".join(str(task_named("Wait for every EVPN count target to be loaded and up")["until"]).split())
    env = flag_env(files)

    def run(health, n):
        act = [{"scrapePool": v["monitoring_stack_evpn_job"], "health": health}] * n
        r = {"rc": 0, "stdout": json.dumps({"data": {"activeTargets": act}})}
        return bool(env.compile_expression(until)(**{**v, "monitoring_stack_live_targets": True,
                                                       "monitoring_stack_evpn_reply": r}))
    assert run("up", 5) and not run("down", 5) and not run("up", 4)


# ---------------------------------------------------------------- MON-6 judges
D_ = {"monitoring_evpn_counts": {"count_key": "qRoutes", "route_types": {"qt2": "a", "qt5": "b"}}}


def test_cli_counts_and_refusal():
    assert R.cli_counts([{"qRoutes": {"a": 1}}, {"qRoutes": {}}], D_) == {"qt2": 1, "qt5": 0}
    with pytest.raises(ValueError):
        R.cli_counts([{"qRoutes": {}}, {"vrfs": {}}], D_)


def test_mon6_compare_exact_and_tolerance():
    c = {"imet": 344, "ip_prefix_ipv4": 1072, "mac_ip": 0}
    assert R.mon6_compare(c, dict(c), dict(c), ["imet", "ip_prefix_ipv4"], 0) == []
    assert R.mon6_compare(c, {**c, "imet": 343}, c, ["imet"], 0)                      # exact type differs
    assert R.mon6_compare(c, c, {**c, "imet": 345}, ["imet"], 0)                      # lab not idle
    assert R.mon6_compare(c, {**c, "mac_ip": 2}, c, ["imet"], 0)                      # outside tolerance
    assert R.mon6_compare(c, {**c, "mac_ip": 2}, c, ["imet"], 2) == []
    assert R.mon6_compare(c, {"imet": 344, "ip_prefix_ipv4": 1072}, c, ["imet"], 0)  # type missing


def test_mon6_series_every_device_and_type():
    rows = [({"source": s, "route_type": t}, "1") for s in ("A", "B") for t in ("x", "y")]
    v = {"status": "success", "data": {"result": [{"metric": m, "value": [0, x]} for m, x in rows]}}
    assert R.mon6_series(v, {"A", "B"}, ["x", "y"], "route_type") == (True, [])
    v["data"]["result"].pop()
    assert R.mon6_series(v, {"A", "B"}, ["x", "y"], "route_type") == (False, ["B/y"])


def test_evpn_samples_one_per_regex_and_refusal():
    lab = {"DC1-POD01-L2", "DC1-POD01-L1", "DC1-BORDER-DCI1", "DC1-POD01-S1"}
    assert R.evpn_samples(lab, [r"-POD\d+-L\d+$", r"-BORDER-DCI\d+$"]) == ["DC1-POD01-L1", "DC1-BORDER-DCI1"]
    with pytest.raises(ValueError):
        R.evpn_samples(lab, [r"-SS\d"])


def test_panel_problems_need_every_rendered_panel(real):
    got = {uid: {"dashboard": doc} for uid, doc in dashboards.dashboards(real).items()}
    assert R.panel_problems(got, real) == []
    t = real["monitoring_evpn_counts"]["panel_title"]
    uid = next(iter(got))
    old = copy.deepcopy(got)
    got[uid]["dashboard"]["panels"] = [p for p in got[uid]["dashboard"]["panels"] if p["title"] != t]
    assert len(R.panel_problems(got, real)) == 1
    p = next(p for p in old[uid]["dashboard"]["panels"] if p["title"] == t)
    p["targets"][0]["expr"] = "vector(1)"
    assert "queries differ" in R.panel_problems(old, real)[0]


def test_lab_knobs_present():
    m = R.U.load_lab()["monitoring"]
    assert m["evpn_samples"] and isinstance(m["evpn_tolerance"], int)
    assert set(m["evpn_exact_types"]) <= set(design_from_objects()["monitoring_evpn_counts"]["route_types"])


def test_mon6_live_flow_with_fakes(real, tmp_path, monkeypatch):
    """mon6() end to end with a fake Prometheus/Grafana and a fake CLI: PASS on equal counts, FAIL on a CLI drift."""
    files = render.render_all(real, "S")
    for n, t in files.items():
        (tmp_path / n).write_text(t)
    lab = {"DC1-POD01-L1", "DC1-BORDER-DCI1", "DC1-POD01-S1"}
    sd = [{"targets": [f"10.0.0.{i}:443"], "labels": {"__param_module": "eapi", "module": "eapi", "source": n,
                                                       evpn.OVERLAY_LABEL: evpn.OVERLAY_VALUE}}
          for i, n in enumerate(sorted(lab))]
    configs = {n: (R.ROOT / "tests" / "expected-configs" / f"{n}.cfg").read_text() for n in lab}
    (tmp_path / "probe-targets.yml").write_text(yaml.safe_dump(sd))
    e = real["monitoring_evpn_counts"]
    n_by = {t: i + 1 for i, t in enumerate(e["route_types"])}
    dash = {uid: {"dashboard": doc} for uid, doc in dashboards.dashboards(real).items()}

    class P:
        def q(self, query):
            return {"status": "success", "data": {"result": [
                {"metric": {"source": s, e["type_label"]: t}, "value": [0, "1"]} for s in lab for t in e["route_types"]]}}

        def get(self, url, header=""):
            if "/api/dashboards/uid/" in url:
                return json.dumps(dash[url.rsplit("/", 1)[1]])
            return X.exposition(e, n_by)

    drift = {"on": False}

    class T:
        def run(self, node, cmds):
            k = [n_by[t] + (1 if drift["on"] and t == "imet" else 0) for t in e["route_types"]]
            return [{e["count_key"]: {str(j): {} for j in range(v)}} for v in k]
    monkeypatch.setattr(R.U, "_cli", lambda topo, lab_: T())
    monkeypatch.setenv("GRAFANA_ADMIN_PASSWORD", "x")
    M = {**R.U.load_lab()["monitoring"], "settle_s": 0, "poll_s": 0}
    ok, msg = R.mon6(real, tmp_path, P(), {}, {}, M, lab, configs)
    assert ok, msg
    drift["on"] = True
    ok, msg = R.mon6(real, tmp_path, P(), {}, {}, M, lab, configs)
    assert not ok and "imet" in msg
    drift["on"] = False  # negative control: a lab device that is not an evpn target
    (tmp_path / "probe-targets.yml").write_text(yaml.safe_dump(
        [{**x, "labels": {k: v for k, v in x["labels"].items() if k != evpn.OVERLAY_LABEL}} for x in sd]))
    ok, msg = R.mon6(real, tmp_path, P(), {}, {}, M, lab, configs)
    assert not ok and "not an evpn target" in msg
