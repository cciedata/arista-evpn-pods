"""Fabric model -> Graphviz DOT source (pod and hall diagrams) and cable schedule CSV, plus the checks that prove the
output covers the model. Pure: no I/O; the same model always gives the same text.

Pod diagram: every device of the pod and every far-end device its cables reach (e.g. the super-spines), one box per
rack, one edge per cable from the A end up to the B end with both interface names. Hall diagram: one node per pod of
the hall (type, racks, devices per role) and the super-spines its pods are cabled to or that stand in the hall, with
the cable count per pod and super-spine. Colours are picked per role by sorted position, so no role list is kept here.
"""
from __future__ import annotations

import csv
import io
import re
from collections import Counter

from diagrams.model import Cable, Device, Fabric
from generators.pod_plan import ROLE_SUPER_SPINE  # schema dropdown value (DcimDevice.role)

PALETTE = ("#cfe2f3", "#d9ead3", "#fff2cc", "#f4cccc", "#d9d2e9", "#fce5cd", "#d0e0e3", "#ead1dc", "#e6e6e6",
           "#c9daf8", "#b6d7a8", "#ffe599")
CSV_COLUMNS = ("cable_id", "cable_name", "cable_type", "description", "a_device", "a_interface", "a_rack",
               "b_device", "b_interface", "b_rack")
_NODE = re.compile(r'^\s*"((?:[^"\\]|\\.)*)" \[')
_EDGE = re.compile(r'^\s*"((?:[^"\\]|\\.)*)" -> "((?:[^"\\]|\\.)*)" \[')


def q(text) -> str:
    """A DOT double-quoted string."""
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def _unq(text: str) -> str:
    return re.sub(r"\\(.)", r"\1", text)


def _colours(roles) -> dict:
    return {r: PALETTE[i % len(PALETTE)] for i, r in enumerate(sorted({x or "" for x in roles}))}


def _header(name: str, title: str, rankdir: str = "BT", ranksep: float = 1.2, edge_font: int = 7,
            extra: str = "") -> list[str]:
    return [f"digraph {q(name)} {{", f"  label={q(title)}; labelloc=t; fontname=Helvetica; fontsize=14;",
            f"  rankdir={rankdir}; newrank=true; nodesep=0.25; ranksep={ranksep}; splines=true;{extra}",
            '  node [shape=box, style="rounded,filled", fontname=Helvetica, fontsize=9];',
            f"  edge [fontname=Helvetica, fontsize={edge_font}, labelfontsize={edge_font}, arrowhead=none, "
            "color=\"#666666\"];"]


INCH_PER_CABLE = 0.3   # legibility only: a node is widened by its cable count so the interface labels do not overlap


def _device_node(d: Device, colour: dict, cables: int = 0) -> str:
    label = "\n".join(x for x in (d.name, d.role or "-", d.rack) if x)
    width = f", width={cables * INCH_PER_CABLE:.1f}" if cables * INCH_PER_CABLE > 1.5 else ""
    return f"    {q(d.name)} [label={q(label)}, fillcolor={q(colour[d.role or ''])}{width}];"


def pod_dot(fabric: Fabric, pod: str) -> str:
    cables = fabric.pod_cables(pod)
    names = {d.name for d in fabric.pod_devices(pod)} | {e.device for c in cables for e in (c.a, c.b)}
    devs = [fabric.devices[n] for n in sorted(names)]
    colour = _colours(d.role for d in devs)
    p = fabric.pods.get(pod)
    title = f"{pod}" + (f"  ({p.pod_type}, {p.site} / {p.hall})" if p else "") + \
        f"\n{sum(1 for d in devs if d.pod == pod)} devices, {len(cables)} cables"
    out = _header(pod, title)
    degree = Counter(e.device for c in cables for e in (c.a, c.b))
    by_rack: dict[tuple, list[Device]] = {}
    for d in devs:
        by_rack.setdefault((d.pod != pod, d.pod or "", d.rack or ""), []).append(d)
    for i, ((far, owner, rack), members) in enumerate(sorted(by_rack.items())):
        label = f"{rack or 'no rack'}" + (f" ({owner})" if far else "")
        role = members[0].rack_role
        out.append(f"  subgraph cluster_{i} {{")
        out.append(f"    label={q(label + (f' [{role}]' if role else ''))}; fontsize=9; style="
                   f"{q('dashed' if far else 'solid')}; color=\"#999999\";")
        out += [_device_node(d, colour, degree[d.name]) for d in members]
        out.append("  }")
    for c in cables:
        out.append(f"  {q(c.a.device)} -> {q(c.b.device)} "
                   f"[taillabel={q(c.a.interface)}, headlabel={q(c.b.interface)}];")
    out.append("}")
    return "\n".join(out) + "\n"


def _hall_supers(fabric: Fabric, hall: str, pods: list[str]) -> tuple[list[Device], Counter]:
    links: Counter = Counter()
    for c in fabric.cables:
        if c.pod in pods:
            for e in (c.a, c.b):
                if fabric.devices[e.device].role == ROLE_SUPER_SPINE:
                    links[(c.pod, e.device)] += 1
    names = {s for _p, s in links} | {d.name for d in fabric.devices.values()
                                       if d.role == ROLE_SUPER_SPINE and d.hall == hall}
    return [fabric.devices[n] for n in sorted(names)], links


def hall_pods(fabric: Fabric, hall: str) -> list[str]:
    return sorted((p.name for p in fabric.pods.values() if p.hall == hall),
                  key=lambda n: (fabric.pods[n].index is None, fabric.pods[n].index or 0, n))


def hall_dot(fabric: Fabric, hall: str) -> str:
    pods = hall_pods(fabric, hall)
    supers, links = _hall_supers(fabric, hall, pods)
    site = next((fabric.pods[p].site for p in pods if fabric.pods[p].site), None)
    out = _header(hall, f"{hall}" + (f"  ({site})" if site else "") +
                  f"\n{len(pods)} pods, {len(supers)} super-spines")
    devs_by_pod: dict[str, list[Device]] = {}
    for d in fabric.devices.values():
        devs_by_pod.setdefault(d.pod or "", []).append(d)
    out.append("  subgraph cluster_pods {")
    out.append(f"    label={q(f'pods in {hall}')}; fontsize=10; color=\"#999999\";")
    for name in pods:
        p, ds = fabric.pods[name], devs_by_pod.get(name, [])
        roles = Counter(d.role or "-" for d in ds)
        racks = len({d.rack for d in ds if d.rack})
        lines = [name, f"{p.pod_type or '-'} ({p.pod_class or '-'})", f"{racks} racks, {len(ds)} devices",
                 *(f"{r}: {n}" for r, n in sorted(roles.items()))]
        out.append(f"    {q(name)} [label={q(chr(10).join(lines))}, fillcolor=\"#eeeeee\"];")
    out.append("  }")
    colour = _colours(d.role for d in supers)
    by_rack: dict[tuple, list[Device]] = {}
    for d in supers:
        by_rack.setdefault((d.hall or "", d.rack or ""), []).append(d)
    for i, ((h, rack), members) in enumerate(sorted(by_rack.items())):
        out.append(f"  subgraph cluster_ss{i} {{")
        cluster = f"{rack or '-'} ({h or '-'})"
        out.append(f"    label={q(cluster)}; fontsize=9; color=\"#999999\";")
        out += [_device_node(d, colour) for d in members]
        out.append("  }")
    for (pod, ss), n in sorted(links.items()):
        out.append(f"  {q(pod)} -> {q(ss)} [label={q(f'{n} cables' if n != 1 else '1 cable')}];")
    out.append("}")
    return "\n".join(out) + "\n"


def cable_type(c: Cable) -> str:
    """The interface roles of both ends (DcimCable has no type attribute of its own)."""
    return "/".join(sorted({e.role for e in (c.a, c.b) if e.role})) or "-"


def cable_csv(fabric: Fabric, pod: str) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(CSV_COLUMNS)
    for c in fabric.pod_cables(pod):
        ra, rb = fabric.devices[c.a.device].rack, fabric.devices[c.b.device].rack
        w.writerow((c.id, c.name, cable_type(c), c.description or "", c.a.device, c.a.interface, ra or "",
                    c.b.device, c.b.interface, rb or ""))
    return buf.getvalue()


# ---------------------------------------------------------------- checks (each returns a list of findings)

def dot_nodes_edges(dot: str) -> tuple[list[str], list[tuple[str, str]]]:
    nodes, edges = [], []
    for line in dot.splitlines():
        m = _EDGE.match(line)
        if m:
            edges.append((_unq(m.group(1)), _unq(m.group(2))))
            continue
        m = _NODE.match(line)
        if m:
            nodes.append(_unq(m.group(1)))
    return nodes, edges


def check_schedule(fabric: Fabric, pod: str, text: str) -> list[str]:
    rows = list(csv.DictReader(io.StringIO(text)))
    want = {c.id: c for c in fabric.pod_cables(pod)}
    seen = Counter(r["cable_id"] for r in rows)
    errs = [f"{pod}: cable {cid} ({want[cid].name}) not in the schedule" for cid in want if cid not in seen]
    errs += [f"{pod}: cable {cid} {n} times in the schedule" for cid, n in seen.items() if n > 1]
    errs += [f"{pod}: schedule row {cid} is not a cable of the pod" for cid in seen if cid not in want]
    for r in rows:
        c = want.get(r["cable_id"])
        if c and (r["a_device"], r["a_interface"], r["b_device"], r["b_interface"]) != \
                (c.a.device, c.a.interface, c.b.device, c.b.interface):
            errs.append(f"{pod}: schedule row {c.id} ends differ from the cable")
    if len(rows) != len(want):
        errs.append(f"{pod}: {len(rows)} schedule rows for {len(want)} cables")
    return errs


def check_pod_diagram(fabric: Fabric, pod: str, dot: str) -> list[str]:
    nodes, edges = dot_nodes_edges(dot)
    count = Counter(nodes)
    cables = fabric.pod_cables(pod)
    want = {d.name for d in fabric.pod_devices(pod)} | {e.device for c in cables for e in (c.a, c.b)}
    errs = [f"{pod}: device {n} is not a node" for n in sorted(want) if n not in count]
    errs += [f"{pod}: node {n} {k} times" for n, k in sorted(count.items()) if k > 1]
    errs += [f"{pod}: node {n} is not a device of the pod or its cables" for n in sorted(count) if n not in want]
    got_edges, want_edges = Counter(edges), Counter((c.a.device, c.b.device) for c in cables)
    if got_edges != want_edges:
        errs.append(f"{pod}: {len(edges)} edges for {len(cables)} cables (or edge ends differ)")
    return errs


def check_hall_diagram(fabric: Fabric, hall: str, dot: str) -> list[str]:
    nodes, edges = dot_nodes_edges(dot)
    pods = hall_pods(fabric, hall)
    supers, links = _hall_supers(fabric, hall, pods)
    want = set(pods) | {d.name for d in supers}
    errs = [f"{hall}: {n} is not a node" for n in sorted(want - set(nodes))]
    errs += [f"{hall}: node {n} is not a pod or super-spine of the hall" for n in sorted(set(nodes) - want)]
    errs += [f"{hall}: node {n} {k} times" for n, k in sorted(Counter(nodes).items()) if k > 1]
    if sorted(edges) != sorted(links):
        errs.append(f"{hall}: {len(edges)} pod/super-spine edges for {len(links)} cabled pairs")
    return errs


def build_all(fabric: Fabric, pod: str | None = None) -> dict[str, str]:
    """{relative file name: text} for every pod (or one pod and its hall); raises ValueError on any finding."""
    if pod is not None and pod not in fabric.pods:
        raise ValueError(f"pod {pod!r} not in the reply")
    pods = [pod] if pod else sorted(fabric.pods)
    halls = sorted({fabric.pods[p].hall for p in pods if fabric.pods[p].hall})
    files, errs = {}, []
    for p in pods:
        files[f"pods/{p}.dot"] = d = pod_dot(fabric, p)
        files[f"cables/{p}.csv"] = s = cable_csv(fabric, p)
        errs += check_pod_diagram(fabric, p, d) + check_schedule(fabric, p, s)
    for h in halls:
        files[f"halls/{h}.dot"] = d = hall_dot(fabric, h)
        errs += check_hall_diagram(fabric, h, d)
    if not pod:
        owned = sum(len(fabric.pod_cables(p)) for p in pods)
        if owned != len(fabric.cables):
            errs.append(f"{len(fabric.cables) - owned} cable(s) have no pod in the pod list")
    if errs:
        raise ValueError("; ".join(errs[:20]) + (f" (+{len(errs) - 20} more)" if len(errs) > 20 else ""))
    return files
