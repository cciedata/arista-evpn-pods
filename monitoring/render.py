"""Render gNMIc, Prometheus, blackbox_exporter and Grafana provisioning files from the design values (monitoring.design.parse_design).

Every value comes from the design dict. The literals left here are tool keywords (gNMIc, Prometheus, Grafana key names
and fixed words such as stream, file, prometheus), listed in tests/test_monitoring.py as STRUCTURAL.
"""
from __future__ import annotations

import yaml

from monitoring import alerting, dashboards, evpn, probes, rules
from monitoring.design import (ALERTMANAGER_SLOT, EVPN_SLOT, PUSHGATEWAY_SLOT, DesignError,
                               monitoring_addresses)
from monitoring.targets import hostport

NODES = ("gnmic", "prometheus", "blackbox", "grafana", EVPN_SLOT, PUSHGATEWAY_SLOT, ALERTMANAGER_SLOT)  # slot names of the nodes this module renders for


class RenderError(Exception):
    pass


def _dump(doc: dict) -> str:
    return yaml.safe_dump(doc, sort_keys=False, default_flow_style=False, width=float("inf"))


def gnmic_config(d: dict) -> dict:
    """gNMIc config: subscriptions, state-code and rename processors."""
    subs = {}
    for s in d["monitoring_subscriptions"]:
        sub = {"paths": list(s["paths"]), "mode": "stream", "stream-mode": s["mode"]}
        if s.get("interval"):
            sub["sample-interval"] = s["interval"]
        subs[s["name"]] = sub
    procs: dict = {}
    for c in d["monitoring_state_codes"]:
        procs[c["name"]] = {"event-strings": {"value-names": [c["value_name"]], "transforms": [
            {"replace": {"apply-on": "value", "old": f"^{k}$", "new": str(v)}} for k, v in c["codes"].items()]}}
    convert = "to-int"
    procs[convert] = {"event-convert": {"value-names": [c["value_name"] for c in d["monitoring_state_codes"]],
                                         "type": "int"}}
    renames = "label-renames"
    procs[renames] = {"event-strings": {"tag-names": [r["match"] for r in d["monitoring_label_renames"]],
                                         "transforms": [{"replace": {"apply-on": "name", "old": r["match"],
                                                                     "new": r["name"]}}
                                                        for r in d["monitoring_label_renames"]]}}
    out = d["gnmic_prometheus_output"]
    return {
        "insecure": d["gnmic_insecure"],  #
        "encoding": d["gnmic_encoding"],  #
        "loader": {"type": "file", "path": d["gnmic_targets_loader"]["path"],
                   "interval": d["gnmic_targets_loader"]["interval"]},  #
        "subscriptions": subs,
        "processors": procs,
        "outputs": {"prom": {  #
            "type": "prometheus", "listen": f":{out['listen_port']}", "path": out["path"],
            "metric-prefix": out["metric_prefix"], "strings-as-labels": out["strings_as_labels"],
            "expiration": out["expiration"],
            "event-processors": [c["name"] for c in d["monitoring_state_codes"]] + [convert, renames]}},
    }


def collector(d: dict, site: str) -> dict:
    """Addresses of the monitoring nodes of one site, computed from its OOB block."""
    try:
        addr = monitoring_addresses(d, site)
    except DesignError as ex:
        raise RenderError(str(ex)) from None
    for node in NODES:
        if node not in addr:
            raise RenderError(f"FabricDesign.monitoring_oob_slots has no slot for {node!r}")
    return addr


def prometheus_config(d: dict, site: str) -> dict:
    """Prometheus scrape config for gNMIc, the blackbox probe jobs and the EVPN
    route count job (MON-6, monitoring.evpn); the Alertmanager and the Pushgateway job of the drift report
    (monitoring.alerting)."""
    addr = collector(d, site)
    gnmic = hostport(addr["gnmic"], d["gnmic_prometheus_output"]["listen_port"])
    exporter = hostport(addr["blackbox"], d["monitoring_probes"]["listen_port"])
    counts = hostport(addr[EVPN_SLOT], d["monitoring_evpn_counts"]["listen_port"])  # MON-6 EVPN route counts
    return {"global": {"scrape_interval": d["prometheus_scrape"]["interval"]},
            "alerting": alerting.alerting_block(d, addr),  #
            "rule_files": [rules.RULES_FILE],  # next to prometheus.yml (relative paths resolve there)
            "scrape_configs": [{"job_name": d["prometheus_scrape"]["job_name"],
                                "static_configs": [{"targets": [gnmic]}]}] + probes.scrape_configs(d, exporter)
                              + [evpn.scrape_config(d, counts), alerting.pushgateway_scrape(d, addr)]}


def prometheus_args(d: dict) -> list[str]:
    """Command-line flags the config file cannot carry."""
    return [f"--storage.tsdb.retention.time={d['prometheus_retention_days']}d",
            f"--web.listen-address=:{d['prometheus_listen_port']}"]


def grafana_datasource(d: dict, site: str) -> dict:
    """Grafana datasource provisioning."""
    ds = d["grafana_datasource"]
    host = collector(d, site)["prometheus"]
    host = f"[{host}]" if ":" in host else host
    return {"apiVersion": 1, "datasources": [{
        "name": ds["name"], "uid": ds["uid"], "type": "prometheus", "access": ds["access"],
        "url": f"http://{host}:{d['prometheus_listen_port']}", "isDefault": ds["is_default"], "editable": ds["editable"],
        "jsonData": {"timeInterval": d["prometheus_scrape"]["interval"]}}]}


def grafana_dashboard_provider(d: dict) -> dict:
    """Grafana dashboard file provider."""
    p = d["grafana_dashboard_provider"]
    return {"apiVersion": 1, "providers": [{
        "name": p["folder"], "folder": p["folder"], "type": "file", "disableDeletion": p["disable_deletion"],
        "allowUiUpdates": p["allow_ui_updates"], "options": {"path": p["path"]}}]}


def grafana_server(d: dict, site: str) -> dict:
    """Grafana address (its monitoring_oob_slots slot), admin user and listen port, read by the
    Ansible role for the compose file and grafana.env."""
    return {"address": collector(d, site)["grafana"], "admin_user": d["grafana_admin_user"],
            "http_port": d["grafana_listen_port"]}


def alert_server(d: dict, site: str) -> dict:
    """Alertmanager and Pushgateway address and port."""
    return alerting.server(d, collector(d, site))


def render_all(d: dict, site: str) -> dict[str, str]:
    """File name -> text."""
    return {
        "gnmic.yaml": _dump(gnmic_config(d)),
        "prometheus.yml": _dump(prometheus_config(d, site)),
        "prometheus.args": "\n".join(prometheus_args(d)) + "\n",
        "grafana-datasource.yml": _dump(grafana_datasource(d, site)),
        "grafana-dashboards.yml": _dump(grafana_dashboard_provider(d)),
        "grafana-server.yml": _dump(grafana_server(d, site)),  #
        rules.RULES_FILE: _dump(rules.rules(d)),  #
        probes.CONFIG_FILE: _dump(probes.blackbox_config(d)),  #
        **dashboards.dashboard_files(d),
        **evpn.files(d),  # MON-6: exporter config and code
        alerting.CONFIG_FILE: _dump(alerting.alertmanager_config(d)),  #
        alerting.SERVER_FILE: _dump(alert_server(d, site)),
    }
