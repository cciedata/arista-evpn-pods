"""blackbox_exporter probes of every switch management address.

Modules, ports, timeouts, interval, job prefix, exporter port and image are values of FabricDesign.monitoring_probes
and FabricDesign.monitoring_blackbox_image; the exporter address is the `blackbox` slot of monitoring_oob_slots. The
probe targets come from the same device list as the gNMIc targets (monitoring.targets.monitored_devices): one
file_sd entry per device and module, target <address> for a prober without a port and <address>:<port> otherwise,
labels = gNMIc `source` (device name), the module label and the target labels. Prometheus has one scrape job per
module (<job_prefix>_<module>); each keeps the entries of its module and sends them to the exporter.
"""
from __future__ import annotations

from monitoring.design import MODULE_LABEL, probe_ports
from monitoring.metrics import SOURCE, selector
from monitoring.targets import hostport

CONFIG_FILE = "blackbox.yml"  # blackbox_exporter module config
TARGETS_FILE = "probe-targets.yml"  # file_sd file next to prometheus.yml (relative paths resolve there)
SUCCESS = "probe_success"  # blackbox_exporter metric: 1 when the probe succeeded
PARAM = "__param_module"  # target label Prometheus sends as the module URL parameter
PROBE_PATH = "/probe"  # blackbox_exporter probe endpoint


def job_names(d: dict) -> dict[str, str]:
    """{module: scrape job name}."""
    prefix = d["monitoring_probes"]["job_prefix"]
    return {m: f"{prefix}_{m}" for m in d["monitoring_probes"]["modules"]}


def success_selector(d: dict) -> str:
    """probe_success of the rendered probe jobs only."""
    return selector(SUCCESS, [("job", "=~", "|".join(job_names(d).values()))])


def blackbox_config(d: dict) -> dict:
    p = d["monitoring_probes"]
    return {"modules": {name: {"prober": m["prober"], "timeout": p["probe_timeout"]}
                        for name, m in p["modules"].items()}}


def probe_targets(devices: list[tuple[str, str, dict]], d: dict) -> list[dict]:
    """file_sd entries from monitoring.targets.monitored_devices, sorted by module then device name."""
    out = []
    for module, port in probe_ports(d).items():
        for name, addr, tags in sorted(devices):
            out.append({"targets": [addr if port is None else hostport(addr, port)],
                        "labels": {PARAM: module, MODULE_LABEL: module, SOURCE: name, **tags}})
    return out


def scrape_configs(d: dict, exporter: str) -> list[dict]:
    """One job per module; exporter = <address>:<listen_port> of blackbox_exporter."""
    p = d["monitoring_probes"]
    return [{"job_name": job, "metrics_path": PROBE_PATH, "scrape_interval": p["interval"],
             "scrape_timeout": p["scrape_timeout"], "file_sd_configs": [{"files": [TARGETS_FILE]}],
             "relabel_configs": [
                 {"source_labels": [PARAM], "regex": module, "action": "keep"},
                 {"source_labels": ["__address__"], "target_label": "__param_target"},
                 {"source_labels": ["__param_target"], "target_label": "instance"},
                 {"target_label": "__address__", "replacement": exporter}]}
            for module, job in job_names(d).items()]
