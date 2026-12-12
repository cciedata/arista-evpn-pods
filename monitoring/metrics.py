"""Prometheus metric names and labels of the gNMIc Prometheus output, derived from the design.

gNMIc names a metric <metric_prefix>_<value path without keys>, every character outside [a-zA-Z0-9_] replaced by _,
and turns each path key into the label <element>_<key> (then the label renames of the design apply). A metric leaf of
FabricDesign.monitoring_metric_paths is used only when one of the rendered subscription paths covers it, so the
dashboards and rules never ask for a series that no subscription produces. The target is the gNMIc label `source`.
"""
from __future__ import annotations

import re

from monitoring.design import DesignError

SOURCE = "source"  # gNMIc label that carries the target name
_BAD = re.compile(r"[^a-zA-Z0-9_]+")
_ELEM = re.compile(r"(?:[^/\[]|\[[^\]]*\])+")
_KEY = re.compile(r"\[([^=\]]+)=[^\]]*\]")


def _elems(path: str) -> list[str]:
    return _ELEM.findall(path)


def bare(path: str) -> str:
    """Path without keys: /a/b[k=v]/c -> /a/b/c."""
    return "/" + "/".join(_KEY.sub("", e) for e in _elems(path))


def sanitize(text: str) -> str:
    return _BAD.sub("_", text)


def metric_name(prefix: str, path: str) -> str:
    return f"{sanitize(prefix)}_{sanitize(bare(path)).strip('_')}"


def key_labels(path: str, renames: list[dict]) -> list[str]:
    """Label names gNMIc gives the keys of a path, after the design's label renames."""
    out = []
    for e in _elems(path):
        elem = _KEY.sub("", e)
        for key in _KEY.findall(e):
            name = f"{elem}_{key}"
            for r in renames:
                name = re.sub(r["match"], r["name"], name)
            out.append(sanitize(name))
    return out


def covered(path: str, subscriptions: list[dict]) -> bool:
    leaf = bare(path)
    return any(leaf == bare(p) or leaf.startswith(bare(p) + "/") for s in subscriptions for p in s["paths"])


def subscribed_prefixes(prefix: str, subscriptions: list[dict]) -> list[str]:
    """Metric-name prefixes of every subscription path: a metric is produced only when it is or starts with one."""
    return sorted({metric_name(prefix, p) for s in subscriptions for p in s["paths"]})


def state_code(d: dict, path: str, state: str) -> int:
    """Number the gNMIc state-code processor gives a state of this leaf (monitoring_state_codes)."""
    for c in d["monitoring_state_codes"]:
        if re.search(c["value_name"], bare(path)):
            if state not in c["codes"]:
                raise DesignError(f"monitoring_state_codes {c['name']} has no code for {state!r}")
            return int(c["codes"][state])
    raise DesignError(f"no monitoring_state_codes entry matches {path}")


def metrics(d: dict) -> dict[str, dict]:
    """{key: {name, path, labels, up (state number, for state leaves), down (another state number)}}."""
    prefix = d["gnmic_prometheus_output"]["metric_prefix"]
    out = {}
    for key, e in d["monitoring_metric_paths"].items():
        if not covered(e["path"], d["monitoring_subscriptions"]):
            raise DesignError(f"monitoring_metric_paths {key}: no subscription covers {e['path']}")
        m = {"name": metric_name(prefix, e["path"]), "path": e["path"],
             "labels": key_labels(e["path"], d["monitoring_label_renames"])}
        if e.get("up_state"):
            m["up"] = state_code(d, e["path"], e["up_state"])
            codes = next(c["codes"] for c in d["monitoring_state_codes"] if re.search(c["value_name"], bare(e["path"])))
            m["down"] = sorted(int(v) for v in codes.values() if int(v) != m["up"])[0]
        out[key] = m
    iface = {tuple(m["labels"]) for k, m in out.items() if k.startswith("if_")}
    if len(iface) != 1 or len(next(iter(iface))) != 1:
        raise DesignError("monitoring_metric_paths: the if_* leaves must share exactly one key (the interface)")
    return out


def interface_label(m: dict) -> str:
    return m["if_oper_status"]["labels"][0]


def device_labels(d: dict) -> list[str]:
    """Labels that identify a device: the gNMIc source plus the target labels."""
    return [SOURCE] + list(d["monitoring_target_labels"])


def port_regex(ports: list[str]) -> str:
    return "|".join(re.escape(p) for p in ports)


def role_ports(d: dict, group: str) -> dict[str, list[str]]:
    """{role: ports} of a port group (fabric or uplink) from the FabricDesign port lists."""
    out = {}
    for role, attrs in sorted(d["monitoring_port_groups"][group].items()):
        ports: list[str] = []
        for a in attrs:
            ports += [p for p in d["port_lists"][a] if p not in ports]
        out[role] = ports
    return out


def selector(name: str, matchers: list[tuple[str, str, str]] = ()) -> str:
    """name{label op "value", ...} with PromQL string quoting."""
    if not matchers:
        return name
    def q(v: str) -> str:
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return name + "{" + ",".join(f"{l}{op}{q(v)}" for l, op, v in matchers) + "}"


def rate_sum(names: list[str], by: list[str], window: str, extra: list[tuple[str, str, str]] = ()) -> str:
    """Sum of the rates of several counters per label set. One sum per counter, added: rate() drops the metric
    name, so one selector over both names would give two series with the same labels."""
    return "(" + " + ".join(f"sum by ({', '.join(by)}) (rate({selector(n, list(extra))}[{window}]))"
                            for n in names) + ")"


def by_port_group(d: dict, m: dict, metric: str, group: str, extra: list[tuple[str, str, str]] = (),
                  wrap=lambda s: s) -> str:
    """One selector per role of the port group, joined with or; wrap(selector) is applied to each (e.g. rate)."""
    role = d["monitoring_port_groups"]["role_label"]
    iface = interface_label(m)
    parts = [wrap(selector(m[metric]["name"], [(role, "=", r), (iface, "=~", port_regex(p)), *extra]))
             for r, p in role_ports(d, group).items()]
    return "(" + " or ".join(parts) + ")"
