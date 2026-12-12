"""EVPN route counts per route type from FabricDesign.monitoring_evpn_counts.

Method (worked out on the 72-switch lab): OpenConfig has no per-route-type EVPN count and the gNMIc collector feeds its outputs from
Subscribe only, so a small eAPI exporter (monitoring/evpn_exporter.py, standard library only) runs in the stack. Like
blackbox_exporter it is multi-target: Prometheus reads the probe targets file, keeps the entries of
the eAPI probe module (probe_module; <management address>:<eAPI port>, labels = gNMIc `source` + target labels), sends
each as ?target= to the exporter at its monitoring_oob_slots slot, and drops the module label. One scrape = one eAPI
runCmds of the route_types show commands (format json); the value of a route type = the number of keys of count_key
(evpnRoutes). The metric name has no gNMIc metric prefix, so it never counts as a gNMI series.

Targets: only devices that run a BGP EVPN overlay. A device's rendered config (its intent from Infrahub) decides it: an
EVPN overlay peer under `router bgp` / `address-family evpn` (lab.checks.intent.parse_config `overlay`). The eAPI probe
entry of such a device carries OVERLAY_LABEL (a `__` label, so Prometheus drops it after relabeling and no series
gets it); the job keeps the eAPI module entries that carry it. A device without the overlay (no `router bgp`, or BGP
without EVPN) is never scraped for EVPN counts: `show bgp evpn ...` errors there and the scrape would be down.
"""
from __future__ import annotations

import json
from pathlib import Path

from monitoring.design import EVPN_SLOT, MODULE_LABEL
from monitoring.metrics import SOURCE, selector
from monitoring.probes import PARAM, TARGETS_FILE
from monitoring.targets import TargetsError

CONFIG_FILE = "evpn-exporter.json"  # exporter config written by the render
EXPORTER_FILE = "evpn_exporter.py"  # exporter code, copied next to its config by the render
EXPORTER_SOURCE = Path(__file__).with_name(EXPORTER_FILE)
OVERLAY_LABEL = "__evpn_overlay"  # file_sd label of the eAPI probe entry of a device that runs a BGP EVPN overlay
OVERLAY_VALUE = "true"


def runs_evpn_overlay(config: str) -> bool:
    """True when the rendered config has an EVPN overlay peer (activated under router bgp / address-family evpn)."""
    from lab.checks.intent import parse_config
    return bool(parse_config(config)["overlay"])


def overlay_devices(names: list[str], configs: dict[str, str]) -> set[str]:
    """The names (monitored devices) whose rendered config runs a BGP EVPN overlay; configs = {device: rendered config}.
    A monitored device without a render stops the run (never a silent drop)."""
    missing = sorted(set(names) - set(configs))
    if missing:
        raise TargetsError(f"no rendered config for monitored devices {missing[:10]} (EVPN count targets)")
    return {n for n in names if runs_evpn_overlay(configs[n])}


def mark_targets(sd: list[dict], d: dict, overlay: set[str]) -> list[dict]:
    """The probe targets (monitoring.probes.probe_targets) with OVERLAY_LABEL on the eAPI probe entry of every overlay
    device. Refuses an empty overlay set and an overlay device without an eAPI probe entry."""
    module = d["monitoring_evpn_counts"]["probe_module"]
    if not overlay:
        raise TargetsError("no monitored device runs a BGP EVPN overlay (EVPN count targets)")
    out, hit = [], set()
    for x in sd:
        lab = dict(x["labels"])
        if lab.get(PARAM) == module and lab.get(SOURCE) in overlay:
            lab[OVERLAY_LABEL] = OVERLAY_VALUE
            hit.add(lab[SOURCE])
        out.append({**x, "labels": lab})
    if overlay - hit:
        raise TargetsError(f"EVPN overlay devices without a {module!r} probe entry: {sorted(overlay - hit)[:10]}")
    return out


def exporter_config(d: dict) -> dict:
    """What the exporter reads (job_name: for the Ansible role only): listen port, path, eAPI scheme, timeout, TLS check, metric/label names, commands."""
    e = d["monitoring_evpn_counts"]
    return {"job_name": e["job_name"], "listen_port": e["listen_port"], "path": e["path"], "scheme": d["eapi_protocol"],
            "eapi_timeout": e["eapi_timeout"], "verify_tls": e["verify_tls"], "metric": e["metric"],
            "type_label": e["type_label"], "count_key": e["count_key"], "route_types": dict(e["route_types"])}


def scrape_config(d: dict, exporter: str) -> dict:
    """Prometheus job; exporter = <address>:<listen_port> of the EVPN exporter."""
    e = d["monitoring_evpn_counts"]
    return {"job_name": e["job_name"], "metrics_path": e["path"], "scrape_interval": e["interval"],
            "scrape_timeout": e["scrape_timeout"], "file_sd_configs": [{"files": [TARGETS_FILE]}],
            "relabel_configs": [
                {"source_labels": [PARAM], "regex": e["probe_module"], "action": "keep"},
                {"source_labels": [OVERLAY_LABEL], "regex": OVERLAY_VALUE, "action": "keep"},  # EVPN overlay devices only
                {"source_labels": ["__address__"], "target_label": "__param_target"},
                {"source_labels": ["__param_target"], "target_label": "instance"},
                {"regex": MODULE_LABEL, "action": "labeldrop"},
                {"target_label": "__address__", "replacement": exporter}]}


def route_selector(d: dict, extra: list[tuple[str, str, str]] = ()) -> str:
    """The count metric of the EVPN job only."""
    e = d["monitoring_evpn_counts"]
    return selector(e["metric"], [("job", "=", e["job_name"]), *extra])


def panel_targets(d: dict, scope: str, var: str = "") -> list[tuple[str, str]]:
    """(expr, legend) of the route-type panel: all devices (overview), one pod (pod label = var), one device."""
    e = d["monitoring_evpn_counts"]
    t = e["type_label"]
    legend = "{{" + t + "}}"
    if scope == "overview":
        return [(f"sum by ({t}) ({route_selector(d)})", legend)]
    if scope == "pod":
        return [(f"sum by ({t}) ({route_selector(d, [(var, '=', f'${var}')])})", legend)]
    return [(route_selector(d, [(SOURCE, "=", f"${var}")]), legend)]


def files(d: dict) -> dict[str, str]:
    """Render output: the exporter config and the exporter code (served from the render folder by the role)."""
    if EVPN_SLOT not in d["monitoring_oob_slots"]:
        raise KeyError(EVPN_SLOT)
    return {CONFIG_FILE: json.dumps(exporter_config(d), indent=2, sort_keys=True) + "\n",
            EXPORTER_FILE: EXPORTER_SOURCE.read_text(encoding="utf-8")}
