"""Alert delivery (monitoring/alerting.py): Alertmanager receivers and routes from
FabricDesign.monitoring_alert_delivery, the Prometheus alerting block, the Pushgateway scrape job of the drift report and
the drift alerts. Empty targets (the lab) keep the UI-only route."""
from __future__ import annotations

import copy

import pytest
import yaml

from monitoring import alerting, render, rules
from monitoring.design import DesignError, monitoring_addresses, parse_design
from tests.test_monitoring import OOB, SENTINEL, design_from_objects, reply_for


@pytest.fixture(scope="module")
def sentinel():
    return parse_design(reply_for(SENTINEL, OOB))


@pytest.fixture(scope="module")
def real():
    return parse_design(reply_for(copy.deepcopy(design_from_objects()), {"S": "10.200.0.0/16"}))


def with_targets(d: dict, webhooks=("https://hooks.example.net/q1",), to=("noc@example.net",)) -> dict:
    a = copy.deepcopy(d["monitoring_alert_delivery"])
    a["webhook_urls"] = list(webhooks)
    a["email"] = {**a["email"], "to": list(to), "from": "am@example.net" if to else "",
                  "smarthost": "smtp.example.net:587" if to else ""}
    return {**d, "monitoring_alert_delivery": a}


def test_lab_values_give_the_ui_only_route(sentinel):  #
    c = alerting.alertmanager_config(sentinel)
    a = SENTINEL["monitoring_alert_delivery"]
    assert c["receivers"] == [{"name": alerting.UI_RECEIVER}]
    r = c["route"]
    assert r["receiver"] == alerting.UI_RECEIVER and "routes" not in r
    assert r["group_by"] == a["group_by"] and r["group_wait"] == a["group_wait"]
    assert r["group_interval"] == a["group_interval"] and r["repeat_interval"] == a["repeat_interval"]


def test_real_design_keeps_the_lab_ui_only(real):  #
    a = real["monitoring_alert_delivery"]
    assert a["webhook_urls"] == [] and a["email"]["to"] == []
    assert alerting.alertmanager_config(real)["receivers"] == [{"name": alerting.UI_RECEIVER}]


def test_targets_from_infrahub_give_a_notify_route(sentinel):
    d = with_targets(sentinel)
    c = alerting.alertmanager_config(d)
    a = d["monitoring_alert_delivery"]
    child = c["route"]["routes"]
    assert child == [{"receiver": alerting.NOTIFY_RECEIVER, "matchers": ['severity=~"qcrit"']}]
    notify = next(r for r in c["receivers"] if r["name"] == alerting.NOTIFY_RECEIVER)
    assert notify["webhook_configs"] == [{"url": "https://hooks.example.net/q1", "send_resolved": True}]
    assert notify["email_configs"] == [{"to": "noc@example.net", "from": "am@example.net",
                                        "smarthost": "smtp.example.net:587", "require_tls": True,
                                        "send_resolved": True}]
    assert c["route"]["receiver"] == alerting.UI_RECEIVER  # everything else stays UI only
    assert a["notify_severities"] == ["qcrit"]


def test_webhook_only_and_email_only(sentinel):
    w = alerting.alertmanager_config(with_targets(sentinel, to=()))
    assert "email_configs" not in w["receivers"][1] and w["receivers"][1]["webhook_configs"]
    e = alerting.alertmanager_config(with_targets(sentinel, webhooks=()))
    assert "webhook_configs" not in e["receivers"][1] and e["receivers"][1]["email_configs"]


@pytest.mark.parametrize("change,why", [
    (lambda a: a.update(webhook_urls=["ftp://x"]), "not an http"),
    (lambda a: a.update(notify_severities=["qnone"]), "no alert severity"),
    (lambda a: a["email"].update(to=["noc@example.net"], smarthost=""), "smarthost"),
    (lambda a: a["email"].update(to=["noc@example.net"], **{"from": ""}, smarthost="h:25"), "email.from"),
    (lambda a: a.update(webhook_urls=["https://x"], notify_severities=[]), "nothing would be sent"),
    (lambda a: a.update(group_wait="soon"), "not a duration"),
    (lambda a: a.update(listen_port=0), "not a port"),
    (lambda a: a.pop("email"), "missing keys"),
])
def test_delivery_design_problems_fail(change, why):  # negative controls
    bad = copy.deepcopy(SENTINEL)
    change(bad["monitoring_alert_delivery"])
    with pytest.raises(DesignError, match=why):
        parse_design(reply_for(bad, OOB))


@pytest.mark.parametrize("change,why", [
    (lambda v: v["drift_report"].update(metric="qprefix_x"), "gNMIc metric prefix"),
    (lambda v: v["drift_report"].update(status_label="qdc"), "already a label"),
    (lambda v: v["drift_report"].update(job_name="qjob"), "already a scrape job"),
    (lambda v: v["drift_report"].update(max_workers=0), "max_workers"),
    (lambda v: v["drift_report"].update(schedule=""), "OnCalendar"),
    (lambda v: v["monitoring_alerts"]["config_drift"].update(max_devices=-1), "max_devices"),
    (lambda v: v["monitoring_oob_slots"].pop("pushgateway"), "pushgateway"),
    (lambda v: v["monitoring_oob_slots"].pop("alertmanager"), "alertmanager"),
])
def test_drift_design_problems_fail(change, why):  # negative controls
    bad = copy.deepcopy(SENTINEL)
    change(bad)
    with pytest.raises(DesignError, match=why):
        parse_design(reply_for(bad, OOB))


def test_prometheus_sends_alerts_and_scrapes_the_pushgateway(sentinel):
    p = render.prometheus_config(sentinel, "QS1")
    addr = monitoring_addresses(sentinel, "QS1")
    am = f"{addr['alertmanager']}:{SENTINEL['monitoring_alert_delivery']['listen_port']}"
    assert p["alerting"] == {"alertmanagers": [{"static_configs": [{"targets": [am]}]}]}
    e = SENTINEL["drift_report"]
    job = next(j for j in p["scrape_configs"] if j["job_name"] == e["job_name"])
    assert job["honor_labels"] is True
    assert job["static_configs"] == [{"targets": [f"{addr['pushgateway']}:{e['listen_port']}"]}]


def test_render_writes_the_alertmanager_config(sentinel):
    files = render.render_all(sentinel, "QS1")
    assert yaml.safe_load(files[alerting.CONFIG_FILE]) == alerting.alertmanager_config(sentinel)
    s = render.alert_server(sentinel, "QS1")
    assert s["alertmanager"]["address"] == monitoring_addresses(sentinel, "QS1")["alertmanager"]
    assert yaml.safe_load(files[alerting.SERVER_FILE]) == s


def test_drift_alerts_from_the_design(sentinel):
    r = {x["alert"]: x for x in rules.rules(sentinel)["groups"][0]["rules"]}
    e = SENTINEL["drift_report"]
    assert r["config_drift"]["expr"] == (f'sum by (job, instance) ({e["metric"]}{{job="{e["job_name"]}",'
                                         f'{e["status_label"]}=~"drift|unknown"}}) > 0')  # max_devices 0
    assert r["config_drift"]["for"] == "14m" and r["config_drift"]["labels"]["severity"] == "qwarn"
    st = r["drift_report_stale"]["expr"]
    assert f'push_time_seconds{{job="{e["job_name"]}"}}' in st and "> 172800" in st and "absent(" in st
    assert r["drift_report_stale"]["for"] == "15m"
