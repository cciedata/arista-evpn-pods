"""Read the monitoring values of the FabricDesign object and refuse to go on when one is missing or has the wrong shape."""
from __future__ import annotations

import ipaddress
import re

DESIGN_KIND = "FabricDesign"


class DesignError(Exception):
    pass


# attribute -> python type of its value (bool is checked apart from int)
SHAPES = {
    "mgmt_vrf": str, "gnmi_transport_name": str, "gnmi_port": int, "monitoring_platform": str, "telemetry_user": str, "telemetry_secret": dict,
    "monitoring_subscriptions": list, "monitoring_state_codes": list, "monitoring_target_labels": dict,
    "monitoring_label_renames": list, "gnmic_encoding": str, "gnmic_insecure": bool, "gnmic_targets_loader": dict,
    "gnmic_prometheus_output": dict, "prometheus_scrape": dict, "prometheus_listen_port": int,
    "prometheus_retention_days": int, "gnmic_image": str, "prometheus_image": str, "monitoring_oob_subnet_index": int,
    "monitoring_oob_slots": dict, "oob_block_prefix_length": int, "oob_subnet_prefix_length": int,
    "oob_host_offset": int, "dc_block_prefix_length": int, "pod_block_prefix_length": int, "central_block_index": int,
    "stretch_block_index": int,
    "grafana_datasource": dict, "grafana_dashboard_provider": dict,
    "grafana_image": str, "grafana_admin_user": str, "grafana_listen_port": int,  #
    "monitoring_metric_paths": dict, "monitoring_alerts": dict, "monitoring_port_groups": dict,
    "monitoring_dashboards": dict,
    "monitoring_blackbox_image": str, "monitoring_probes": dict,  #
    "eapi_protocol": str, "monitoring_evpn_counts": dict, "monitoring_evpn_exporter_image": str,  # MON-6 EVPN counts
    # nightly drift report and alert delivery
    "drift_report": dict, "monitoring_pushgateway_image": str, "monitoring_alert_delivery": dict,
    "monitoring_alertmanager_image": str,
}
# JSON attributes: keys every entry must carry
KEYS = {
    "telemetry_secret": {"path", "field"},
    "gnmic_targets_loader": {"path", "interval"},
    "gnmic_prometheus_output": {"listen_port", "path", "metric_prefix", "strings_as_labels", "expiration"},
    "prometheus_scrape": {"interval", "job_name"},
    "grafana_datasource": {"name", "uid", "access", "editable", "is_default"},
    "grafana_dashboard_provider": {"folder", "path", "disable_deletion", "allow_ui_updates"},
    # metric leaves, alert values, port groups and dashboard values (monitoring M4/M5)
    "monitoring_metric_paths": {"bgp_session_state", "if_oper_status", "if_in_octets", "if_out_octets",
                                "if_in_errors", "if_out_errors", "if_in_discards", "if_out_discards"},
    "monitoring_alerts": {"group", "bgp_session_down", "fabric_link_down", "interface_errors", "scrape_down",
                          "telemetry_stale", "probe_failed"},
    "monitoring_port_groups": {"role_label", "fabric", "uplink"},
    "monitoring_dashboards": {"uid_prefix", "title_prefix", "tags", "refresh", "time_from", "top_n", "pod_label",
                              "device_variable"},
    # blackbox_exporter probes of the switch management addresses (monitoring M6)
    "monitoring_probes": {"listen_port", "interval", "scrape_timeout", "probe_timeout", "job_prefix", "modules"},
    # EVPN route counts per route type (eAPI exporter, monitoring.evpn; MON-6)
    "monitoring_evpn_counts": {"listen_port", "path", "job_name", "interval", "scrape_timeout", "eapi_timeout",
                               "verify_tls", "probe_module", "metric", "type_label", "count_key", "route_types",
                               "panel_title"},
    # nightly drift report (lab.day2.drift) and its Pushgateway
    "drift_report": {"schedule", "randomized_delay", "run_timeout", "render_timeout", "max_workers", "eapi_timeout",
                     "verify_tls", "unit_name", "job_name", "metric", "status_label", "listen_port", "push_timeout"},
    # Alertmanager receivers and routes; empty targets = UI only
    "monitoring_alert_delivery": {"listen_port", "group_by", "group_wait", "group_interval", "repeat_interval",
                                  "send_resolved", "notify_severities", "webhook_urls", "email"},
}
# keys every alert entry of monitoring_alerts must carry
ALERT_KEYS = {
    "bgp_session_down": {"for", "severity"},
    "fabric_link_down": {"for", "severity"},
    "interface_errors": {"for", "severity", "window", "per_second"},
    "scrape_down": {"for", "severity"},
    "telemetry_stale": {"for", "severity", "window"},
    "probe_failed": {"for", "severity"},  #
    "config_drift": {"for", "severity", "max_devices"},  #
    "drift_report_stale": {"for", "severity", "max_age"},
}
UP_STATE_METRICS = ("bgp_session_state", "if_oper_status")  # metric leaves that need an up_state
DURATION = re.compile(r"^(\d+(ms|s|m|h|d|w|y))+$")
_UNITS = {"ms": 1e-3, "s": 1, "m": 60, "h": 60 * 60, "d": 24 * 60 * 60, "w": 7 * 24 * 60 * 60,
          "y": 365 * 24 * 60 * 60}  # Prometheus duration units
PROBERS = {"icmp": False, "tcp": True}  # blackbox_exporter prober -> needs a port
MODULE_LABEL = "module"  # probe target label that carries the blackbox module name
NAME = re.compile(r"^[A-Za-z0-9_]+$")  # module names and job prefix go into job names and an anchored job regex
ENTRY_KEYS = {
    "monitoring_subscriptions": {"name", "paths", "mode"},
    "monitoring_state_codes": {"name", "value_name", "codes"},
    "monitoring_label_renames": {"match", "name"},
}


def parse_design(reply: dict) -> dict:
    """{attribute: value} from a monitoring_design reply. Exactly one FabricDesign object; every attribute present."""
    edges = (reply.get(DESIGN_KIND) or {}).get("edges")
    if not isinstance(edges, list) or len(edges) != 1:
        raise DesignError(f"want exactly 1 {DESIGN_KIND} object, got {None if edges is None else len(edges)}")
    node = edges[0]["node"]
    out: dict = {}
    problems: list[str] = []
    for attr, shape in SHAPES.items():
        v = (node.get(attr) or {}).get("value")
        # an empty list is a real value only for the collectors, which are checked per site where they are used
        if v is None or (v == "" and shape is str):
            problems.append(f"{attr}: not set")
            continue
        if not isinstance(v, shape) or (shape is int and isinstance(v, bool)):
            problems.append(f"{attr}: expected {shape.__name__}")
            continue
        if attr in KEYS and not KEYS[attr] <= set(v):
            problems.append(f"{attr}: missing keys {sorted(KEYS[attr] - set(v))}")
            continue
        if attr in ENTRY_KEYS:
            for i, e in enumerate(v):
                if not isinstance(e, dict) or not ENTRY_KEYS[attr] <= set(e):
                    problems.append(f"{attr}[{i}]: needs keys {sorted(ENTRY_KEYS[attr])}")
                    break
        out[attr] = v
    for attr in ("monitoring_subscriptions", "monitoring_state_codes", "monitoring_target_labels"):
        if attr in out and not out[attr]:
            problems.append(f"{attr}: empty")
    for e in out.get("monitoring_subscriptions", []):
        if isinstance(e, dict) and e.get("mode") == "sample" and not e.get("interval"):
            problems.append(f"monitoring_subscriptions {e.get('name')}: mode sample needs interval")
    if not problems:
        problems += _oob_problems(out)
        problems += _view_problems(out)
        problems += _probe_problems(out)
        problems += _grafana_problems(out)
        problems += _evpn_problems(out)
        problems += _drift_problems(out)
        problems += _delivery_problems(out)
    if not problems:
        out["port_lists"], more = _port_lists(node, out["monitoring_port_groups"])
        problems += more
    if problems:
        raise DesignError("FabricDesign monitoring values: " + "; ".join(problems))
    out["site_oob_blocks"] = site_oob_blocks(reply)
    return out


def _oob_problems(d: dict) -> list[str]:
    """The monitoring /24 must exist in the OOB block and never be a pod's /24."""
    subnets = 1 << (d["oob_subnet_prefix_length"] - d["oob_block_prefix_length"])
    pod_indexes = 1 << (d["pod_block_prefix_length"] - d["dc_block_prefix_length"])  # pod /18 indexes 0..pod_indexes-1
    i = d["monitoring_oob_subnet_index"]
    out = []
    if not 0 <= i < subnets:
        out.append(f"monitoring_oob_subnet_index {i} is outside the {subnets} subnets of the OOB block")
    if i < pod_indexes:
        out.append(f"monitoring_oob_subnet_index {i} can be a pod OOB subnet index (pod /18 indexes 0..{pod_indexes - 1})")
    for k in ("central_block_index", "stretch_block_index"):
        if d[k] == i:
            out.append(f"monitoring_oob_subnet_index equals {k}")
    host_max = (1 << (32 - d["oob_subnet_prefix_length"])) - 2
    for node, slot in d["monitoring_oob_slots"].items():
        if not isinstance(slot, int) or not 0 < d["oob_host_offset"] + slot <= host_max:
            out.append(f"monitoring_oob_slots {node}: host outside the /{d['oob_subnet_prefix_length']}")
    if len(set(d["monitoring_oob_slots"].values())) != len(d["monitoring_oob_slots"]):
        out.append("monitoring_oob_slots: two nodes share a slot")
    return out


def _view_problems(d: dict) -> list[str]:
    """Shape of the alert, metric, port-group and dashboard values."""
    out = []
    labels = set(d["monitoring_target_labels"])
    for key, e in d["monitoring_metric_paths"].items():
        if not isinstance(e, dict) or not isinstance(e.get("path"), str) or not e["path"].startswith("/"):
            out.append(f"monitoring_metric_paths {key}: needs a path starting with /")
        elif key in UP_STATE_METRICS and not e.get("up_state"):
            out.append(f"monitoring_metric_paths {key}: needs up_state")
    a = d["monitoring_alerts"]
    if not isinstance(a["group"], str) or not a["group"]:
        out.append("monitoring_alerts group: empty")
    for name, keys in ALERT_KEYS.items():
        e = a[name]
        if not isinstance(e, dict) or not keys <= set(e):
            out.append(f"monitoring_alerts {name}: needs keys {sorted(keys)}")
            continue
        for k in ("for", "window", "max_age"):
            if k in e and not (isinstance(e[k], str) and DURATION.match(e[k])):
                out.append(f"monitoring_alerts {name}.{k}: not a duration")
        if "per_second" in e and (isinstance(e["per_second"], bool) or not isinstance(e["per_second"], (int, float))
                                  or e["per_second"] <= 0):
            out.append(f"monitoring_alerts {name}.per_second: not a positive number")
    g = d["monitoring_port_groups"]
    if g["role_label"] not in labels:
        out.append(f"monitoring_port_groups role_label {g['role_label']!r} is not a monitoring_target_labels key")
    for group in ("fabric", "uplink"):
        if not isinstance(g[group], dict) or not g[group]:
            out.append(f"monitoring_port_groups {group}: empty")
            continue
        for role, attrs in g[group].items():
            if not isinstance(attrs, list) or not attrs or not all(isinstance(x, str) for x in attrs):
                out.append(f"monitoring_port_groups {group}.{role}: needs a list of port-list attribute names")
    b = d["monitoring_dashboards"]
    if b["pod_label"] not in labels:
        out.append(f"monitoring_dashboards pod_label {b['pod_label']!r} is not a monitoring_target_labels key")
    if isinstance(b["top_n"], bool) or not isinstance(b["top_n"], int) or b["top_n"] < 1:
        out.append("monitoring_dashboards top_n: not a positive integer")
    if not isinstance(b["tags"], list):
        out.append("monitoring_dashboards tags: not a list")
    return out


def seconds(duration: str) -> float:
    return sum(float(n) * _UNITS[u] for n, u in re.findall(r"(\d+)(ms|s|m|h|d|w|y)", duration))


def _port(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 < v < 1 << 16


def _grafana_problems(d: dict) -> list[str]:
    """Grafana listen port and admin user; the user is written single-quoted into grafana.env."""
    out = [] if _port(d["grafana_listen_port"]) else ["grafana_listen_port: not a port"]
    if re.search(r"['\n\s]", d["grafana_admin_user"]):
        out.append("grafana_admin_user: holds a quote or white space")
    return out


def _probe_problems(d: dict) -> list[str]:
    """Shape of monitoring_probes: durations with probe_timeout < scrape_timeout <= interval, a
    listen port, a job prefix and module names usable in job names, every module a known prober, a tcp module with
    exactly one of port (number) or port_from (a number attribute of the design, e.g. gnmi_port)."""
    p, out = d["monitoring_probes"], []
    if not _port(p["listen_port"]):
        out.append("monitoring_probes listen_port: not a port")
    durations = [k for k in ("interval", "scrape_timeout", "probe_timeout")
                 if not (isinstance(p[k], str) and DURATION.match(p[k]))]
    out += [f"monitoring_probes {k}: not a duration" for k in durations]
    if not durations and not seconds(p["probe_timeout"]) < seconds(p["scrape_timeout"]) <= seconds(p["interval"]):
        out.append("monitoring_probes: needs probe_timeout < scrape_timeout <= interval")
    if not (isinstance(p["job_prefix"], str) and NAME.match(p["job_prefix"])):
        out.append("monitoring_probes job_prefix: needs letters, digits or _")
    if MODULE_LABEL in d["monitoring_target_labels"]:
        out.append(f"monitoring_target_labels: {MODULE_LABEL!r} is the probe module label")
    mods = p["modules"]
    if not isinstance(mods, dict) or not mods:
        return out + ["monitoring_probes modules: empty"]
    for name, m in mods.items():
        where = f"monitoring_probes modules {name}"
        if not NAME.match(name):
            out.append(f"{where}: name needs letters, digits or _")
        if not isinstance(m, dict) or m.get("prober") not in PROBERS:
            out.append(f"{where}: prober must be one of {sorted(PROBERS)}")
            continue
        ports = [k for k in ("port", "port_from") if k in m]
        if not PROBERS[m["prober"]]:
            if ports:
                out.append(f"{where}: prober {m['prober']} takes no port")
        elif len(ports) != 1:
            out.append(f"{where}: needs exactly one of port, port_from")
        elif "port" in m and not _port(m["port"]):
            out.append(f"{where}: port is not a port")
        elif "port_from" in m and not (SHAPES.get(m["port_from"]) is int and _port(d.get(m["port_from"]))):
            out.append(f"{where}: port_from {m['port_from']!r} is not a port attribute of the design")
    return out


EVPN_SLOT = "evpn_exporter"  # monitoring_oob_slots node name of the EVPN count exporter (MON-6)


def _evpn_problems(d: dict) -> list[str]:
    """Shape of monitoring_evpn_counts (MON-6): a port, durations with eapi_timeout < scrape_timeout <= interval, the
    eAPI probe module it takes its targets from (a tcp module of monitoring_probes), names usable as metric and label
    names, a non-empty {route type: show command} map, a slot for the exporter, eapi_protocol http or https."""
    e, out, where = d["monitoring_evpn_counts"], [], "monitoring_evpn_counts"
    if not _port(e["listen_port"]):
        out.append(f"{where} listen_port: not a port")
    durations = [k for k in ("interval", "scrape_timeout", "eapi_timeout")
                 if not (isinstance(e[k], str) and DURATION.match(e[k]))]
    out += [f"{where} {k}: not a duration" for k in durations]
    if not durations and not seconds(e["eapi_timeout"]) < seconds(e["scrape_timeout"]) <= seconds(e["interval"]):
        out.append(f"{where}: needs eapi_timeout < scrape_timeout <= interval")
    for k in ("job_name", "metric", "type_label"):
        if not (isinstance(e[k], str) and NAME.match(e[k]) and not e[k][0].isdigit()):
            out.append(f"{where} {k}: needs letters, digits or _")
    if isinstance(e["metric"], str) and e["metric"].startswith(d["gnmic_prometheus_output"]["metric_prefix"] + "_"):
        out.append(f"{where} metric: must not carry the gNMIc metric prefix (it would count as a gNMI series)")
    if e["type_label"] in d["monitoring_target_labels"] or e["type_label"] in ("source", MODULE_LABEL):
        out.append(f"{where} type_label {e['type_label']!r} is already a target label")
    if e["job_name"] in {f"{d['monitoring_probes']['job_prefix']}_{m}" for m in d["monitoring_probes"]["modules"]} \
            or e["job_name"] == d["prometheus_scrape"]["job_name"]:
        out.append(f"{where} job_name {e['job_name']!r} is already a scrape job")
    m = d["monitoring_probes"]["modules"].get(e["probe_module"])
    if not isinstance(m, dict) or m.get("prober") != "tcp":
        out.append(f"{where} probe_module {e['probe_module']!r} is not a tcp module of monitoring_probes")
    if not isinstance(e["verify_tls"], bool):
        out.append(f"{where} verify_tls: not true or false")
    if not (isinstance(e["path"], str) and e["path"].startswith("/")):
        out.append(f"{where} path: needs a path starting with /")
    for k in ("count_key", "panel_title"):
        if not (isinstance(e[k], str) and e[k]):
            out.append(f"{where} {k}: empty")
    rt = e["route_types"]
    if not isinstance(rt, dict) or not rt or not all(isinstance(k, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", k)
                                                     and isinstance(v, str) and v.startswith("show ")
                                                     for k, v in rt.items()):
        out.append(f"{where} route_types: needs {{route type: show command}}")
    if EVPN_SLOT not in d["monitoring_oob_slots"]:
        out.append(f"monitoring_oob_slots has no slot for {EVPN_SLOT!r}")
    if d["eapi_protocol"] not in ("http", "https"):
        out.append("eapi_protocol: not http or https")
    return out


PUSHGATEWAY_SLOT = "pushgateway"  # monitoring_oob_slots node names
ALERTMANAGER_SLOT = "alertmanager"
EMAIL_KEYS = {"to", "from", "smarthost", "require_tls"}
UNIT = re.compile(r"^[A-Za-z0-9_.@-]+$")
HOSTPORT = re.compile(r"^[A-Za-z0-9.-]+:\d+$|^\[[0-9A-Fa-f:]+\]:\d+$")


def _durations(where: str, e: dict, keys) -> list[str]:
    return [f"{where} {k}: not a duration" for k in keys if not (isinstance(e[k], str) and DURATION.match(e[k]))]


def _name(v) -> bool:
    return isinstance(v, str) and bool(NAME.match(v)) and not v[0].isdigit()


def _drift_problems(d: dict) -> list[str]:
    """Shape of drift_report: systemd timer values (OnCalendar text, durations, unit name), the
    worker count, eAPI timeout and TLS check of the read-only dry-run, the Pushgateway port, push job, metric and
    status label (Prometheus names; no gNMIc metric prefix, the label no target label), the two drift alerts."""
    e, out, where = d["drift_report"], [], "drift_report"
    out += _durations(where, e, ("randomized_delay", "run_timeout", "render_timeout", "eapi_timeout", "push_timeout"))
    if not (isinstance(e["schedule"], str) and e["schedule"].strip() and "\n" not in e["schedule"]):
        out.append(f"{where} schedule: needs one systemd OnCalendar expression")
    if not (isinstance(e["unit_name"], str) and UNIT.match(e["unit_name"])):
        out.append(f"{where} unit_name: needs letters, digits or _.@-")
    if isinstance(e["max_workers"], bool) or not isinstance(e["max_workers"], int) or e["max_workers"] < 1:
        out.append(f"{where} max_workers: not a positive integer")
    if not isinstance(e["verify_tls"], bool):
        out.append(f"{where} verify_tls: not true or false")
    if not _port(e["listen_port"]):
        out.append(f"{where} listen_port: not a port")
    for k in ("job_name", "metric", "status_label"):
        if not _name(e[k]):
            out.append(f"{where} {k}: needs letters, digits or _")
    if isinstance(e["metric"], str) and e["metric"].startswith(d["gnmic_prometheus_output"]["metric_prefix"] + "_"):
        out.append(f"{where} metric: must not carry the gNMIc metric prefix (it would count as a gNMI series)")
    if e["status_label"] in d["monitoring_target_labels"] or e["status_label"] in ("source", "job", "instance"):
        out.append(f"{where} status_label {e['status_label']!r} is already a label")
    jobs = {f"{d['monitoring_probes']['job_prefix']}_{m}" for m in d["monitoring_probes"]["modules"]} | {
        d["prometheus_scrape"]["job_name"], d["monitoring_evpn_counts"]["job_name"]}
    if e["job_name"] in jobs:
        out.append(f"{where} job_name {e['job_name']!r} is already a scrape job")
    m = d["monitoring_alerts"]
    if isinstance(m.get("config_drift"), dict):
        x = m["config_drift"].get("max_devices")
        if isinstance(x, bool) or not isinstance(x, int) or x < 0:
            out.append("monitoring_alerts config_drift.max_devices: not a whole number >= 0")
    for slot in (PUSHGATEWAY_SLOT, ALERTMANAGER_SLOT):
        if slot not in d["monitoring_oob_slots"]:
            out.append(f"monitoring_oob_slots has no slot for {slot!r}")
    return out


def _delivery_problems(d: dict) -> list[str]:
    """Shape of monitoring_alert_delivery: Alertmanager port, grouping and timing, the severities
    that notify (each a severity of monitoring_alerts) and the targets: webhook URLs (http/https) and an email block
    {to, from, smarthost host:port, require_tls}. Empty targets are valid: the UI-only route."""
    a, out, where = d["monitoring_alert_delivery"], [], "monitoring_alert_delivery"
    if not _port(a["listen_port"]):
        out.append(f"{where} listen_port: not a port")
    out += _durations(where, a, ("group_wait", "group_interval", "repeat_interval"))
    if not isinstance(a["send_resolved"], bool):
        out.append(f"{where} send_resolved: not true or false")
    for k in ("group_by", "notify_severities", "webhook_urls"):
        if not isinstance(a[k], list) or not all(isinstance(x, str) and x for x in a[k]):
            out.append(f"{where} {k}: needs a list of names")
    if out:
        return out
    if not a["group_by"]:
        out.append(f"{where} group_by: empty")
    sev = {e["severity"] for k, e in d["monitoring_alerts"].items() if isinstance(e, dict) and "severity" in e}
    if set(a["notify_severities"]) - sev:
        out.append(f"{where} notify_severities {sorted(set(a['notify_severities']) - sev)} are no alert severity")
    for u in a["webhook_urls"]:
        if not re.match(r"^https?://[^\s/]+", u):
            out.append(f"{where} webhook_urls: {u!r} is not an http(s) URL")
    em = a["email"]
    if not isinstance(em, dict) or not EMAIL_KEYS <= set(em):
        return out + [f"{where} email: needs keys {sorted(EMAIL_KEYS)}"]
    if not isinstance(em["to"], list) or not all(isinstance(x, str) and "@" in x for x in em["to"]):
        out.append(f"{where} email.to: needs a list of addresses")
    elif em["to"]:
        if not (isinstance(em["from"], str) and "@" in em["from"]):
            out.append(f"{where} email.from: needs an address when email.to is set")
        if not (isinstance(em["smarthost"], str) and HOSTPORT.match(em["smarthost"])):
            out.append(f"{where} email.smarthost: needs host:port when email.to is set")
    if not isinstance(em["require_tls"], bool):
        out.append(f"{where} email.require_tls: not true or false")
    if (a["webhook_urls"] or (isinstance(em["to"], list) and em["to"])) and not a["notify_severities"]:
        out.append(f"{where}: targets set but notify_severities empty (nothing would be sent)")
    return out


def probe_ports(d: dict) -> dict[str, int | None]:
    """{module: port the probe connects to, None for a prober without a port}."""
    out = {}
    for name, m in d["monitoring_probes"]["modules"].items():
        out[name] = m["port"] if "port" in m else d[m["port_from"]] if "port_from" in m else None
    return out


def _port_lists(node: dict, groups: dict) -> tuple[dict, list[str]]:
    """{attribute: port list} of every FabricDesign port-list attribute a port group names."""
    lists, problems = {}, []
    for group in ("fabric", "uplink"):
        for attrs in groups[group].values():
            for attr in attrs:
                v = (node.get(attr) or {}).get("value")
                if not isinstance(v, list) or not v or not all(isinstance(x, str) and x for x in v):
                    problems.append(f"monitoring_port_groups names {attr}, which is not a non-empty port list")
                else:
                    lists[attr] = v
    return lists, sorted(set(problems))


def site_oob_blocks(reply: dict) -> dict[str, str]:
    """{site name: OOB block prefix} from the LocationSite part of a monitoring_design reply."""
    out = {}
    for e in (reply.get("LocationSite") or {}).get("edges") or []:
        n = e["node"]
        pfx = (((n.get("oob_block") or {}).get("node") or {}).get("prefix") or {}).get("value")
        if pfx:
            out[n["name"]["value"]] = pfx
    return out


def monitoring_addresses(d: dict, site: str) -> dict[str, str]:
    """{node name: address} of the monitoring nodes of one site: OOB block /24 number monitoring_oob_subnet_index,
    host = network + oob_host_offset + slot."""
    if site not in d["site_oob_blocks"]:
        raise DesignError(f"site {site!r} has no oob_block in Infrahub")
    block = ipaddress.ip_network(d["site_oob_blocks"][site])
    if block.prefixlen != d["oob_block_prefix_length"]:
        raise DesignError(f"{block}: prefix length differs from oob_block_prefix_length")
    size = 1 << (block.max_prefixlen - d["oob_subnet_prefix_length"])
    network = int(block.network_address) + d["monitoring_oob_subnet_index"] * size
    return {node: str(ipaddress.ip_address(network + d["oob_host_offset"] + slot))
            for node, slot in d["monitoring_oob_slots"].items()}
