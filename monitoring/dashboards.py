"""Grafana dashboards (JSON model) from the design.

Three dashboards: fabric overview (with the blackbox probe panel), one pod (variable named FabricDesign.monitoring_dashboards.pod_label) and one
device (variable monitoring_dashboards.device_variable over the gNMIc source label). Uids, titles, tags, refresh, time
range and top-N are values of monitoring_dashboards; the datasource uid is grafana_datasource.uid; metric names and
labels come from monitoring.metrics, so every query asks only for series a rendered subscription produces.
"""
from __future__ import annotations

import json

from monitoring import evpn
from monitoring.design import MODULE_LABEL
from monitoring.metrics import SOURCE, by_port_group, interface_label, metrics, rate_sum, selector
from monitoring.probes import success_selector

RATE = "$__rate_interval"  # Grafana built-in
BITS = 8  # octets to bits


def _ds(d: dict) -> dict:
    return {"type": "prometheus", "uid": d["grafana_datasource"]["uid"]}


def _panel(d: dict, pid: int, title: str, kind: str, targets: list[tuple[str, str]], unit: str = "") -> dict:
    """targets: (expr, legend)."""
    width = 12
    p = {"id": pid, "type": kind, "title": title, "datasource": _ds(d),
         "gridPos": {"h": 8, "w": width, "x": ((pid - 1) % 2) * width, "y": ((pid - 1) // 2) * 8},
         "targets": [{"refId": chr(ord("A") + i), "datasource": _ds(d), "expr": e, "legendFormat": lg,
                      "instant": kind in ("table", "stat")} for i, (e, lg) in enumerate(targets)],
         "fieldConfig": {"defaults": {"unit": unit} if unit else {}, "overrides": []}, "options": {}}
    return p


def _var(d: dict, name: str, query: str) -> dict:
    return {"name": name, "label": name, "type": "query", "datasource": _ds(d), "query": query, "definition": query,
            "refresh": 1, "sort": 1, "multi": False, "includeAll": False, "current": {}}


def _dashboard(d: dict, suffix: str, title: str, panels: list[dict], variables: list[dict]) -> dict:
    b = d["monitoring_dashboards"]
    return {"uid": f"{b['uid_prefix']}-{suffix}", "title": f"{b['title_prefix']} {title}", "tags": list(b["tags"]),
            "editable": False, "refresh": b["refresh"], "time": {"from": b["time_from"], "to": "now"},
            "schemaVersion": 39, "version": 1, "templating": {"list": variables}, "panels": panels,
            "annotations": {"list": []}}


def _legend(labels: list[str]) -> str:
    return " ".join("{{" + l + "}}" for l in labels)


def dashboards(d: dict) -> dict[str, dict]:
    """{uid: dashboard JSON model}."""
    m = metrics(d)
    b = d["monitoring_dashboards"]
    ev = d["monitoring_evpn_counts"]
    role = d["monitoring_port_groups"]["role_label"]
    pod, dev = b["pod_label"], b["device_variable"]
    iface = interface_label(m)
    bgp, oper = m["bgp_session_state"], m["if_oper_status"]
    err = [m["if_in_errors"]["name"], m["if_out_errors"]["name"]]
    disc = [m["if_in_discards"]["name"], m["if_out_discards"]["name"]]

    def sel(metric: str, extra=()) -> str:
        return selector(m[metric]["name"], list(extra))


    def uplink(metric: str, extra=()) -> str:
        return f"{by_port_group(d, m, metric, 'uplink', list(extra), lambda s: f'rate({s}[{RATE}])')} * {BITS}"

    def topk(names: list[str], extra=()) -> str:
        return f"topk({b['top_n']}, {rate_sum(names, [SOURCE, iface], RATE, list(extra))})"

    up_b, up_o = bgp["up"], oper["up"]
    fabric_down = lambda extra=(): f"{by_port_group(d, m, 'if_oper_status', 'fabric', list(extra))} != {up_o}"

    overview = [
        _panel(d, 1, "BGP sessions established by role and pod", "timeseries",
               [(f"count by ({role}, {pod}) ({sel('bgp_session_state')} == {up_b})", _legend([role, pod]))]),
        _panel(d, 2, "BGP sessions not established by role and pod", "timeseries",
               [(f"count by ({role}, {pod}) ({sel('bgp_session_state')} != {up_b})", _legend([role, pod]))]),
        _panel(d, 3, f"Interface errors, top {b['top_n']}", "timeseries",
               [(topk(err), _legend([SOURCE, iface]))], "pps"),
        _panel(d, 4, f"Interface discards, top {b['top_n']}", "timeseries",
               [(topk(disc), _legend([SOURCE, iface]))], "pps"),
        _panel(d, 5, "Uplink utilisation in", "timeseries",
               [(uplink("if_in_octets"), _legend([SOURCE, iface]))], "bps"),
        _panel(d, 6, "Uplink utilisation out", "timeseries",
               [(uplink("if_out_octets"), _legend([SOURCE, iface]))], "bps"),
        _panel(d, 7, "Fabric links not up", "table", [(fabric_down(), "")]),
        _panel(d, 8, "Management probes failing by module", "timeseries",  #
               [(f"sum by ({MODULE_LABEL}) (1 - {success_selector(d)})", _legend([MODULE_LABEL]))]),
        _panel(d, 9, ev["panel_title"], "timeseries", evpn.panel_targets(d, "overview")),  # MON-6
    ]
    in_pod = [(pod, "=", f"${pod}")]
    pod_panels = [
        _panel(d, 1, "BGP sessions established per device", "timeseries",
               [(f"count by ({SOURCE}) ({sel('bgp_session_state', in_pod)} == {up_b})", _legend([SOURCE]))]),
        _panel(d, 2, "BGP sessions not established", "table",
               [(f"{sel('bgp_session_state', in_pod)} != {up_b}", "")]),
        _panel(d, 3, f"Interface errors, top {b['top_n']}", "timeseries",
               [(topk(err, in_pod), _legend([SOURCE, iface]))], "pps"),
        _panel(d, 4, f"Interface discards, top {b['top_n']}", "timeseries",
               [(topk(disc, in_pod), _legend([SOURCE, iface]))], "pps"),
        _panel(d, 5, "Uplink utilisation in", "timeseries",
               [(uplink("if_in_octets", in_pod), _legend([SOURCE, iface]))], "bps"),
        _panel(d, 6, "Uplink utilisation out", "timeseries",
               [(uplink("if_out_octets", in_pod), _legend([SOURCE, iface]))], "bps"),
        _panel(d, 7, "Fabric links not up", "table", [(fabric_down(in_pod), "")]),
        _panel(d, 8, ev["panel_title"], "timeseries", evpn.panel_targets(d, "pod", pod)),  # MON-6
    ]
    on_dev = [(SOURCE, "=", f"${dev}")]
    dev_panels = [
        _panel(d, 1, "BGP session state per neighbor", "timeseries",
               [(sel("bgp_session_state", on_dev), _legend(bgp["labels"]))]),
        _panel(d, 2, "Interface oper-status", "timeseries", [(sel("if_oper_status", on_dev), _legend([iface]))]),
        _panel(d, 3, "Traffic in", "timeseries",
               [(f"rate({sel('if_in_octets', on_dev)}[{RATE}]) * {BITS}", _legend([iface]))], "bps"),
        _panel(d, 4, "Traffic out", "timeseries",
               [(f"rate({sel('if_out_octets', on_dev)}[{RATE}]) * {BITS}", _legend([iface]))], "bps"),
        _panel(d, 5, "Errors", "timeseries", [(f"rate({selector(n, on_dev)}[{RATE}])", f"{_legend([iface])} {n}")
                                              for n in err], "pps"),
        _panel(d, 6, "Discards", "timeseries", [(f"rate({selector(n, on_dev)}[{RATE}])", f"{_legend([iface])} {n}")
                                                for n in disc], "pps"),
        _panel(d, 7, ev["panel_title"], "timeseries", evpn.panel_targets(d, "device", dev)),  # MON-6
    ]
    out = [
        _dashboard(d, "overview", "overview", overview, []),
        _dashboard(d, pod, pod, pod_panels, [_var(d, pod, f"label_values({bgp['name']}, {pod})")]),
        _dashboard(d, dev, dev, dev_panels, [_var(d, dev, f"label_values({oper['name']}, {SOURCE})")]),
    ]
    return {x["uid"]: x for x in out}


def dashboard_files(d: dict) -> dict[str, str]:
    """{file name: JSON text}; sorted keys, so the same design gives the same bytes."""
    return {f"dashboard-{uid}.json": json.dumps(doc, indent=2, sort_keys=True) + "\n"
            for uid, doc in dashboards(d).items()}
