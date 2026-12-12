"""lab bring-up: the lab topology input from Infrahub, lab startup-configs, readiness and fabric gates.

  fetch          (dev VM, Infrahub)  python3 -m lab.fullab.bringup fetch --address URL --token-env VAR --branch B --out inv.json
  targets        render list         python3 -m lab.fullab.bringup targets --inventory inv.json --infrahub-yml .infrahub.yml --out T.tsv
  build          topology input      python3 -m lab.fullab.bringup build --inventory inv.json --configs-dir R --out LABDIR
  prep           lab startup-configs python3 -m lab.fullab.bringup prep --topology LABDIR/lab_topology_input.json --configs-dir R --out LABDIR/configs
  ready / flags / eapi / fabric-wait (on the lab host, running lab)   --topology LABDIR/lab_topology_input.json [--configs-dir R] --out DIR
  render-diff    UP-2             python3 -m lab.fullab.bringup render-diff --topology T --configs-dir R --booted-dir B --out DIR
  fabric-verdict UP-3             python3 -m lab.fullab.bringup fabric-verdict --topology T --configs-dir R --results results.json

The lab: every cEOS of the pods whose pod class is in select.pod_classes plus the select.site_roles devices of their
sites; model-less stand-ins of select.standins as Linux nodes (FRR ISPs); one Linux test host per pod of test_hosts.
Models, port lists, cables, roles and configs come from Infrahub; lab/fullab/bringup_lab.yml holds lab knobs only.
The lab startup-config is the Infrahub render with exactly two lab edits (lab.checks.record.startup_config): the lab user
at the AAA include marker and Management1 readdressed to the lab management address. render-diff undoes those two and
requires byte equality with the render. Credentials: EOS_USERNAME, EOS_PASSWORD (eapi, fabric-wait), EOS_PASSWORD_HASH (prep).
Output lines: SUMMARY: ..., RESULT <step>: PASS|FAIL. Exit 0 only on PASS.
"""
from __future__ import annotations

import argparse
import difflib
import ipaddress
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lab.checks.intent import build_intent, expected_checks  # noqa: E402
from lab.checks.record import MARKER, startup_config  # noqa: E402
from lab.fullab.border_checks import ceos_links, lab_addresses, peer_present  # noqa: E402

LAB = Path(__file__).with_name("bringup_lab.yml")
CEOS = "arista_ceos"
LINUX = "linux"
FABRIC_TYPES = ("bgp-underlay", "bgp-overlay")       # UP-3: underlay and EVPN overlay sessions
PAGE = 500

Q_DEVICES = """
query lab_devices($limit: Int!, $offset: Int!) {
  DcimDevice(limit: $limit, offset: $offset) {
    count
    edges { node {
      name { value } role { value }
      site { node { name { value } } }
      hall { node { name { value } } }
      pod { node { name { value } pod_index { value } pod_type { node { pod_class { value } } } } }
      device_type { node { name { value } } }
      member_of_groups { edges { node { name { value } } } }
    } }
  }
}
"""
Q_TYPES = """
query lab_device_types { DcimDeviceType { edges { node { name { value } port_groups { value } } } } }
"""
Q_CABLES = """
query lab_cables($limit: Int!, $offset: Int!) {
  DcimCable(limit: $limit, offset: $offset) {
    count
    edges { node { connected_endpoints { edges { node {
      ... on InterfacePhysical { name { value } device { node { name { value } } } }
    } } } } }
  }
}
"""
Q_IFACES = """
query lab_ifaces($limit: Int!, $offset: Int!, $roles: [String]) {
  InterfacePhysical(limit: $limit, offset: $offset, role__values: $roles) {
    count
    edges { node { name { value } role { value } device { node { name { value } } } } }
  }
}
"""


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def load_lab(path: Path = LAB) -> dict:
    """Lab settings; a file with `extends: <file>` is that file with its own keys laid over (a lab option)."""
    import yaml
    doc = yaml.safe_load(Path(path).read_text())
    parent = doc.pop("extends", None)
    return _merge(load_lab(Path(path).parent / parent), doc) if parent else doc


def _v(node: dict, *path):
    """node[a]['node'][b]...['value'] tolerant of missing relations (None)."""
    cur = node
    for p in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
        if isinstance(cur, dict) and "node" in cur and p not in ("value",):
            cur = cur["node"]
    return cur.get("value") if isinstance(cur, dict) else cur


# ---------------------------------------------------------------- Infrahub replies -> inventory (pure)

def parse_devices(edges: list) -> list[dict]:
    out = []
    for e in edges:
        n = (e or {}).get("node") or {}
        name = _v(n, "name")
        if not name:
            raise ValueError(f"device without a name: {e!r}"[:200])
        out.append({"name": name, "role": _v(n, "role"), "site": _v(n, "site", "name"), "hall": _v(n, "hall", "name"),
                    "pod": _v(n, "pod", "name"), "pod_index": _v(n, "pod", "pod_index"),
                    "pod_class": _v(n, "pod", "pod_type", "pod_class"), "model": _v(n, "device_type", "name"),
                    "groups": sorted(_v(g.get("node") or {}, "name") for g in
                                     ((n.get("member_of_groups") or {}).get("edges") or []))})
    return out


def parse_types(reply: dict) -> dict:
    out = {}
    for e in ((reply.get("DcimDeviceType") or {}).get("edges") or []):
        n = e.get("node") or {}
        pg = _v(n, "port_groups")
        if pg:
            out[_v(n, "name")] = {"interfaces": [i for g in pg for i in g["interfaces"]]}
    return out


def parse_cable_pairs(edges: list) -> list[list[list[str]]]:
    out = []
    for e in edges:
        ends = (((e or {}).get("node") or {}).get("connected_endpoints") or {}).get("edges")
        if not isinstance(ends, list) or len(ends) != 2:
            raise ValueError(f"cable without two connected_endpoints: {e!r}"[:200])
        pair = []
        for end in ends:
            n = (end or {}).get("node") or {}
            dev, name = _v(n, "device", "name"), _v(n, "name")
            if not dev or not name:
                raise ValueError(f"cable endpoint without device or interface name: {end!r}"[:200])
            pair.append([dev, name])
        out.append(pair)
    return out


def parse_ifaces(edges: list) -> list[dict]:
    return [{"device": _v(n, "device", "name"), "name": _v(n, "name"), "role": _v(n, "role")}
            for n in ((e or {}).get("node") or {} for e in edges)]


def _paged(client, query: str, kind: str, branch: str, extra: dict | None = None) -> list:
    edges, offset = [], 0
    while True:
        r = client.execute_graphql(query=query, variables={"limit": PAGE, "offset": offset, **(extra or {})},
                                   branch_name=branch)
        page = (r.get(kind) or {}).get("edges")
        if not isinstance(page, list):
            raise ValueError(f"{kind} reply has no edges list")
        count = (r.get(kind) or {}).get("count")
        edges += page
        offset += PAGE
        if len(page) < PAGE:
            break
    if count != len(edges):
        raise ValueError(f"{kind} paging returned {len(edges)} but count is {count}")
    return edges


def fetch(address: str, token: str, branch: str, lab: dict) -> dict:
    from infrahub_sdk import Config, InfrahubClientSync
    c = InfrahubClientSync(address=address, config=Config(api_token=token))
    th = lab["test_hosts"]
    return {"branch": branch, "devices": parse_devices(_paged(c, Q_DEVICES, "DcimDevice", branch)),
            "models": parse_types(c.execute_graphql(query=Q_TYPES, branch_name=branch)),
            "cables": parse_cable_pairs(_paged(c, Q_CABLES, "DcimCable", branch)),
            "interfaces": parse_ifaces(_paged(c, Q_IFACES, "InterfacePhysical", branch, {"roles": [th["port_role"]]}))}


# ---------------------------------------------------------------- selection and topology input (pure)

def select(inv: dict, lab: dict) -> dict:
    """{'ceos': [device], 'standins': {device: lab role}, 'left_out': [device]} of the lab, names sorted."""
    S = lab["select"]
    pods = {d["pod"] for d in inv["devices"] if d["pod"] and d["pod_class"] in S["pod_classes"]}
    sites = {d["site"] for d in inv["devices"] if d["pod"] in pods}
    picked = [d for d in inv["devices"] if d["pod"] in pods or (not d["pod"] and d["site"] in sites
                                                                and d["role"] in S["site_roles"])]
    ceos = sorted(d["name"] for d in picked if d["model"])
    standins = {d["name"]: S["standins"][d["role"]] for d in picked if not d["model"] and d["role"] in S["standins"]}
    left = sorted(d["name"] for d in picked if not d["model"] and d["role"] not in S["standins"])
    nomodel = sorted({d["model"] for d in picked if d["model"] and d["model"] not in inv["models"]})
    if nomodel:
        raise ValueError(f"lab models without port_groups in Infrahub: {nomodel}")
    if lab.get("path"):
        keep = path_devices(inv, picked, lab)
        ceos = [n for n in ceos if n in keep]
        standins = {n: r for n, r in standins.items() if n in keep}
        left = sorted(set(left) | ({d["name"] for d in picked} - keep - set(left)))
        pods = {d["pod"] for d in picked if d["name"] in keep and d["pod"]}
        sites = {d["site"] for d in picked if d["name"] in keep}
        picked = [d for d in picked if d["name"] in keep]
    devs = {d["name"]: d for d in picked}
    counts = {"pods": {c: sorted({d["pod"] for d in picked if d["pod"] and d["pod_class"] == c}) for c in S["pod_classes"]},
              "ceos_per_pod": {p: sum(devs[n]["pod"] == p for n in ceos) for p in sorted(pods)},
              "site_roles": {f"{s}:{r}": sum(devs[n]["site"] == s and devs[n]["role"] == r and not devs[n]["pod"]
                                             for n in ceos) for s in sorted(sites) for r in S["site_roles"]},
              "ceos": len(ceos), "standins": len(standins)}
    return {"ceos": ceos, "standins": dict(sorted(standins.items())), "left_out": left, "pods": sorted(pods),
            "counts": counts}


def path_devices(inv: dict, picked: list[dict], lab: dict) -> set[str]:
    """The devices of a path lab option (settings `path`), chosen by rule from Infrahub, never by name: per site (the
    first `sites` sites, name order, with a pod of class `pod_class`), the first such pod (pod_index order); in it the
    first leaf (name order) with a free access port, then for each of `pod_roles` after the leaf the first device of
    that role cabled to the previous pick; the first super-spine cabled to the pod spine and to every border pick that cables to super-spines;
    the first device of each `border_roles` role in the site's border pod; with `dci`, the site's first DCI switch
    (the picked DCI switches must cable to each other); the first stand-in of each `standin_roles` role cabled to a
    pick."""
    P, th = lab["path"], lab["test_hosts"]
    devs = {d["name"]: d for d in picked}
    peers: dict[str, set] = {}
    for a, b in inv["cables"]:
        peers.setdefault(a[0], set()).add(b[0])
        peers.setdefault(b[0], set()).add(a[0])
    used = {(dv, i) for pair in inv["cables"] for dv, i in pair}
    free = {i["device"] for i in inv["interfaces"] if i["role"] == th["port_role"] and (i["device"], i["name"]) not in used}
    first = lambda xs: min(xs, default=None)  # noqa: E731
    pods = sorted({(d["site"], d["pod_index"] if d["pod_index"] is not None else 1 << 30, d["pod"]) for d in picked
                   if d["pod_class"] == P["pod_class"]})
    sites = sorted({s for s, _i, _p in pods})[:P["sites"]]
    if len(sites) < P["sites"]:
        raise ValueError(f"path lab: {P['sites']} site(s) with a {P['pod_class']} pod wanted, found {sites}")
    keep: set[str] = set()
    for site in sites:
        pod = next(p for s, _i, p in pods if s == site)
        leaf = first(n for n, d in devs.items() if d["pod"] == pod and d["role"] == th["leaf_role"] and n in free)
        if not leaf:
            raise ValueError(f"path lab: {pod} has no {th['leaf_role']} with a free {th['port_role']} port")
        chain = [leaf]
        for role in P["pod_roles"]:
            nxt = first(n for n in peers.get(chain[-1], ()) if n in devs and devs[n]["role"] == role)
            if not nxt:
                raise ValueError(f"path lab: no {role} cabled to {chain[-1]}")
            chain.append(nxt)
        border = sorted({d["pod"] for d in devs.values() if d["site"] == site and d["pod_class"] == P["border_class"]})
        picks = [first(n for n, d in devs.items() if d["pod"] in border and d["role"] == r) for r in P["border_roles"]]
        if P.get("dci"):
            picks.append(first(n for n, d in devs.items() if d["site"] == site and d["role"] == P["dci_role"]))
        if None in picks:
            raise ValueError(f"path lab: {site} lacks one of {P['border_roles']} or the DCI role")
        if P.get("super_spine"):
            # the pod spine and every border pick that cables to super-spines at all (edges cable to border leaves)
            need = [chain[-1]] + [m for m in picks if any(devs.get(x, {}).get("role") == P["super_spine_role"]
                                                          for x in peers.get(m, ()))]
            ss = first(n for n, d in devs.items() if d["site"] == site and d["role"] == P["super_spine_role"]
                       and all(m in peers.get(n, ()) for m in need))
            if not ss:
                raise ValueError(f"path lab: no {P['super_spine_role']} in {site} cabled to all of {need}")
            chain.append(ss)
        keep |= set(chain) | set(picks)
    for role in P.get("standin_roles", []):
        for site in sites:
            s = first(n for n, d in devs.items() if d["site"] == site and d["role"] == role
                      and peers.get(n, set()) & keep)
            if s:
                keep.add(s)
    if P.get("dci"):
        dcis = [n for n in keep if devs[n]["role"] == P["dci_role"]]
        if any(not (peers.get(a, set()) & (set(dcis) - {a})) for a in dcis):
            raise ValueError(f"path lab: the picked DCI switches {sorted(dcis)} are not cabled to each other")
    return keep


def check_count(sel: dict, lab: dict) -> None:
    if sel["counts"]["ceos"] != lab["select"]["expected_ceos"]:
        raise ValueError(f"Infrahub gives {sel['counts']['ceos']} lab cEOS ({sel['counts']}), "
                         f"expected {lab['select']['expected_ceos']}")


def select_checked(inv: dict, lab: dict) -> dict:
    sel = select(inv, lab)
    check_count(sel, lab)
    return sel


def render_targets(inv: dict, sel: dict, infrahub_yml: dict) -> dict[str, str]:
    """{device: jinja2 transform}: the artifact definition whose target group holds the device (exactly one)."""
    by_group = {a["targets"]: a.get("transformation", a["name"]) for a in infrahub_yml.get("artifact_definitions") or []}
    devs = {d["name"]: d for d in inv["devices"]}
    out, bad = {}, []
    for n in sel["ceos"]:
        hits = sorted({by_group[g] for g in devs[n]["groups"] if g in by_group})
        if len(hits) != 1:
            bad.append(f"{n}: {hits}")
        else:
            out[n] = hits[0]
    if bad:
        raise ValueError(f"devices without exactly one config artifact target group: {bad}")
    return out


def test_hosts(inv: dict, sel: dict, lab: dict) -> list[dict]:
    """One host per pod: [{name, pod, site, leaf, leaf_iface}]."""
    th = lab["test_hosts"]
    devs = {d["name"]: d for d in inv["devices"]}
    pods: dict[str, dict] = {}
    for d in inv["devices"]:
        if d["pod"] in sel["pods"] and d["pod_class"] == th["pod_class"]:
            pods[d["pod"]] = {"site": d["site"], "index": d["pod_index"]}
    by_site: dict[str, list[str]] = {}
    for p, v in sorted(pods.items(), key=lambda kv: (kv[1]["site"], kv[1]["index"], kv[0])):
        by_site.setdefault(v["site"], []).append(p)
    if th.get("per_site"):          # a path lab: one host in the first pod of every site
        targets = [(s, ps[0]) for s, ps in sorted(by_site.items())]
    else:
        site = next((s for s in sorted(by_site) if len(by_site[s]) >= th["pods"]), None)
        if site is None:
            raise ValueError(f"no site with {th['pods']} {th['pod_class']} pods: {by_site}")
        targets = [(site, p) for p in by_site[site][:th["pods"]]]
    used = {(dv, i) for pair in inv["cables"] for dv, i in pair}
    access: dict[str, list[str]] = {}
    for i in inv["interfaces"]:
        if i["role"] == th["port_role"] and i["device"] in devs and (i["device"], i["name"]) not in used:
            access.setdefault(i["device"], []).append(i["name"])
    out = []
    for site, pod in targets:
        leaves = sorted(n for n in sel["ceos"] if devs[n]["pod"] == pod and devs[n]["role"] == th["leaf_role"]
                        and access.get(n))
        if not leaves:
            raise ValueError(f"pod {pod}: no {th['leaf_role']} with a free {th['port_role']} port in Infrahub")
        leaf = leaves[0]
        order = inv["models"][devs[leaf]["model"]]["interfaces"]
        port = min((p for p in access[leaf] if p in order), key=order.index)
        out.append({"name": th["name"].format(pod=pod), "pod": pod, "site": site, "leaf": leaf, "leaf_iface": port})
    return out


def mgmt_vrf(configs: dict[str, str]) -> str | None:
    """The one VRF of Management1 across the renders (None = default VRF); two different ones fail."""
    vrfs = set()
    for d, t in configs.items():
        m = re.search(r"(?ms)^interface Management1\n(.*?)(?=^\S)", t)
        if not m:
            raise ValueError(f"{d}: no interface Management1 in the render")
        v = re.search(r"(?m)^   vrf (\S+)$", m.group(1))
        vrfs.add(v.group(1) if v else None)
    if len(vrfs) != 1:
        raise ValueError(f"Management1 VRFs differ across the renders: {sorted(map(str, vrfs))}")
    return vrfs.pop()


def build_input(inv: dict, lab: dict, configs: dict[str, str], mgmt_net: dict | None = None) -> dict:
    """The lab topology input document (lab/contracts/lab_topology_input.md). mgmt_net {'subnet', 'reserved'}: the
    lab management bridge is this subnet (the rendered monitoring subnet of the design, so the monitoring stack joins
    the same bridge at its rendered addresses); the reserved addresses are kept free; gateway = first free host."""
    sel = select_checked(inv, lab)
    missing = sorted(set(sel["ceos"]) - set(configs))
    if missing:
        raise ValueError(f"lab cEOS without a render: {missing}")
    devs = {d["name"]: d for d in inv["devices"]}
    hosts = test_hosts(inv, sel, lab)
    M = lab["mgmt"]
    if mgmt_net:
        net = ipaddress.IPv4Network(mgmt_net["subnet"])
        res = {ipaddress.IPv4Address(a) for a in mgmt_net["reserved"]}
        if any(a not in net for a in res):
            raise ValueError(f"reserved addresses {sorted(map(str, res))} not all in {net}")
        gw = next(ip for ip in net.hosts() if ip not in res)
    else:
        net, res = ipaddress.IPv4Network(M["ipv4_subnet"]), set()
        gw = ipaddress.IPv4Address(M["ipv4_gateway"])
    pool = [ip for ip in list(net.hosts())[M["first_host_offset"] - 1:] if ip != gw and ip not in res]
    order = sel["ceos"] + list(sel["standins"]) + [h["name"] for h in hosts]
    if len(order) > len(pool):
        raise ValueError(f"{len(order)} lab nodes but {len(pool)} management addresses in {net} from offset "
                         f"{M['first_host_offset']}")
    addr = {n: str(pool[i]) for i, n in enumerate(order)}
    vrf = mgmt_vrf({n: configs[n] for n in sel["ceos"]})
    ceos_kind: dict = {"image": lab["images"][CEOS]}
    if vrf:
        ceos_kind["env"] = {"CLAB_MGMT_VRF": vrf}
    nodes = []
    for n in sel["ceos"]:
        d = devs[n]
        nodes.append({"name": n, "kind": CEOS, "model": d["model"], "mgmt_ipv4": addr[n],
                      "startup_config": f"configs/{n}.cfg",
                      "groups": {k: v for k, v in (("dc", d["site"]), ("hall", d["hall"]), ("pod", d["pod"]),
                                                   ("role", d["role"])) if v}})
    for n, role in sel["standins"].items():
        nodes.append({"name": n, "kind": LINUX, "mgmt_ipv4": addr[n],
                      "binds": [f"{lab['frr_daemons_dir']}/{n}/daemons:/etc/frr/daemons"],
                      "groups": {"dc": devs[n]["site"], "pod": devs[n]["pod"], "role": role}})
    for h in hosts:
        nodes.append({"name": h["name"], "kind": LINUX, "mgmt_ipv4": addr[h["name"]],
                      "groups": {"dc": h["site"], "pod": h["pod"], "role": lab["test_hosts"]["role"]}})
    inlab = set(sel["ceos"]) | set(sel["standins"])
    links = [{"a": {"node": a[0], "interface": a[1]}, "b": {"node": b[0], "interface": b[1]}}
             for a, b in sorted(inv["cables"]) if a[0] in inlab and b[0] in inlab]
    links += [{"a": {"node": h["leaf"], "interface": h["leaf_iface"]},
               "b": {"node": h["name"], "interface": lab["test_hosts"]["iface"]}} for h in hosts]
    models = sorted({devs[n]["model"] for n in sel["ceos"]})
    return {"lab_name": lab["lab_name"],
            "mgmt": {"network": M["network"], "ipv4_subnet": str(net), "ipv4_gateway": str(gw)},
            "kinds": {CEOS: ceos_kind, LINUX: {"image": lab["images"][LINUX]}},
            "models": {m: {"interfaces": inv["models"][m]["interfaces"]} for m in models},
            "nodes": nodes, "links": links}


def lab_configs(topo: dict, configs: dict[str, str], user: str, sha512: str) -> dict[str, str]:
    """{cEOS node: lab startup-config}: the render with the lab user and the lab Management1 address."""
    sub = topo["mgmt"]["ipv4_subnet"]
    return {n["name"]: startup_config(configs[n["name"]], {"mgmt_subnet": sub, "mgmt_ip": n["mgmt_ipv4"]}, user, sha512)
            for n in topo["nodes"] if n["kind"] == CEOS}


USER_LINE = re.compile(r"(?m)^username (\S+) privilege 15 role network-admin secret sha512 \S+$")


def render_diff(render: str, booted: str, user: str) -> list[str]:
    """Unified diff of the render vs the booted startup-config with the two lab edits undone (empty = equal)."""
    lines = [m for m in USER_LINE.finditer(booted) if m.group(1) == user]
    b = booted
    if len(lines) == 1:
        b = b[:lines[0].start()] + MARKER + b[lines[0].end():]
    want = re.search(r"(?ms)^interface Management1\n(.*?)(?=^\S)", render)
    got = re.search(r"(?ms)^interface Management1\n(.*?)(?=^\S)", b)
    if want and got:
        ip = re.search(r"(?m)^   ip address \S+$", want.group(1))
        if ip:
            body = re.sub(r"(?m)^   ip address \S+$", ip.group(0), got.group(1), count=1)
            b = b[:got.start(1)] + body + b[got.end(1):]
    if b == render:
        return []
    return list(difflib.unified_diff(render.splitlines(), b.splitlines(), "render", "booted", lineterm="", n=1))


# ---------------------------------------------------------------- fabric sessions (pure)

def fabric_checks(configs: dict[str, str], topo: dict) -> tuple[list[dict], list[dict]]:
    """(present, absent): underlay + EVPN overlay checks of every lab cEOS; present = the peer is a lab cEOS."""
    ceos = sorted(n["name"] for n in topo["nodes"] if n["kind"] == CEOS)
    cfg = {d: configs[d] for d in ceos}
    addrs, links = lab_addresses(cfg), ceos_links(topo)
    present, absent = [], []
    for c in expected_checks(build_intent(cfg)):
        if c["type"] not in FABRIC_TYPES:
            continue
        ok, why = peer_present(c, addrs, links, {})
        (present if ok else absent).append(c if ok else {"id": c["id"], "why": why})
    return present, absent


def fabric_verdict(results: list[dict], present: list[dict]) -> tuple[list[str], bool]:
    """UP-3 on lab.checks.run results: every present underlay/overlay check PASS (no FAIL, ERROR or missing row)."""
    by_id = {r["id"]: r for r in results}
    bad = [f"{c['id']} {by_id.get(c['id'], {}).get('result', 'MISSING')}" for c in present
           if by_id.get(c["id"], {}).get("result") != "PASS"]
    ok = bool(present) and not bad
    lines = [f"SUMMARY: fabric sessions with a lab peer: {len(present) - len(bad)}/{len(present)} PASS"]
    lines += [f"SUMMARY: not Established: {b}" for b in bad[:40]]
    other = sorted({r["result"] for r in results if r["id"] not in {c["id"] for c in present}})
    lines.append(f"SUMMARY: other rows (RECORD, not counted): results {other}")
    lines.append(f"RESULT fabric: {'PASS' if ok else 'FAIL'}")
    return lines, ok


def wait_fabric(read, present: list[dict], timeout: float, poll: float, now=time.monotonic, sleep=time.sleep) -> dict:
    """Re-read until every present check PASSes or timeout. read(checks) -> results. {'ok','s','attempts','bad'}."""
    t0, att = now(), []
    while True:
        res = read(present)
        bad = sorted(r["id"] for r in res if r["result"] != "PASS")
        att.append({"s": round(now() - t0, 1), "bad": len(bad)})
        if not bad or now() - t0 >= timeout:
            return {"ok": not bad, "s": round(now() - t0, 1), "attempts": att, "bad": bad[:80], "results": res}
        sleep(poll)


# ---------------------------------------------------------------- staged deploy (pure)

def waves(topo: dict, lab: dict) -> dict[str, list[str]]:
    """Fail-fast deploy waves. Wave 1: every node of the border pods (waves.border_pod_regex), every node of pod A
    (the first pod, name order, that holds a test host: failure-domain pod A) and the pod-less cEOS (super-spines) cabled to any of
    those; wave 2: every other node. Each node is in exactly one wave."""
    rx = re.compile(lab["waves"]["border_pod_regex"])
    pod = {n["name"]: (n.get("groups") or {}).get("pod") for n in topo["nodes"]}
    host_pods = sorted({pod[n["name"]] for n in topo["nodes"]
                        if (n.get("groups") or {}).get("role") == lab["test_hosts"]["role"] and pod[n["name"]]})
    if not host_pods:
        raise ValueError(f"no test host ({lab['test_hosts']['role']}) in the topology: pod A unknown")
    first = {n for n, p in pod.items() if p and (rx.search(p) or p == host_pods[0])}
    ceos = {n["name"] for n in topo["nodes"] if n["kind"] == CEOS}
    for ln in topo["links"]:
        a, b = ln["a"]["node"], ln["b"]["node"]
        for x, y in ((a, b), (b, a)):
            if x in ceos and not pod[x] and y in first:
                first.add(x)
    return {"1": sorted(first), "2": sorted(set(pod) - first)}


def sub_topology(topo: dict, names) -> dict:
    """The topology input restricted to `names` (links with both ends inside)."""
    keep = set(names)
    return {**topo, "nodes": [n for n in topo["nodes"] if n["name"] in keep],
            "links": [ln for ln in topo["links"] if ln["a"]["node"] in keep and ln["b"]["node"] in keep]}


# ---------------------------------------------------------------- live steps (on the lab host)

def _ceos(topo: dict) -> list[dict]:
    return [n for n in topo["nodes"] if n["kind"] == CEOS]


def ready_all(topo: dict, lab: dict, cli_factory=None) -> dict:
    from lab.checks.record import DockerCli, wait_cli
    prefix = lab["container_prefix"].format(lab_name=topo["lab_name"])
    mk = cli_factory or (lambda n: DockerCli(prefix + n, lab["cli_try_timeout_s"]))
    knobs = {"cli_up_timeout_s": lab["cli_up_timeout_s"], "poll_s": 5}
    with ThreadPoolExecutor(lab["ready_workers"]) as ex:
        res = dict(zip([n["name"] for n in _ceos(topo)],
                       ex.map(lambda n: wait_cli(mk(n["name"]), knobs), _ceos(topo))))
    return res


def flags_all(topo: dict, lab: dict, configs: dict[str, str], out: Path) -> dict:
    from lab.fullab import failure_domain as F
    prefix = lab["container_prefix"].format(lab_name=topo["lab_name"])
    dk = F.Docker(prefix, out / "docker.jsonl")
    names = [n["name"] for n in _ceos(topo)]
    rec = F.lab_flags(dk, {"ceos": names}, lab)
    vrf = mgmt_vrf({n: configs[n] for n in names})
    if lab["lab_flags"].get("mgmt_netns_input_accept") and vrf:
        ns = f"ns-{vrf}"
        for n in names:
            have = dk.sh(n, "ip netns list", check=False).split()
            if ns in have:
                rec[n]["mgmt_ns_input_before"] = dk.sh(n, f"ip netns exec {ns} iptables -S INPUT | head -1", check=False).strip()
                dk.sh(n, f"ip netns exec {ns} iptables -P INPUT ACCEPT && ip netns exec {ns} ip6tables -P INPUT ACCEPT")
            else:
                rec[n]["mgmt_ns_input_before"] = f"no {ns} netns"
    return rec


def _eapi(topo: dict, lab: dict, raw: Path | None):
    from lab.eos_transport import EapiTransport
    return EapiTransport({n["name"]: n["mgmt_ipv4"] for n in _ceos(topo)}, os.environ["EOS_USERNAME"],
                         os.environ["EOS_PASSWORD"], verify_tls=False, timeout=lab["eapi_timeout_s"], raw_dir=raw)


def _cli(topo: dict, lab: dict, raw: Path | None = None):
    """The lab access path: docker exec Cli (eAPI on Management1 in the management VRF never answered)."""
    from lab.eos_transport import CliTransport
    return CliTransport(lab["container_prefix"].format(lab_name=topo["lab_name"]), [n["name"] for n in _ceos(topo)],
                        timeout=lab["cli_try_timeout_s"], raw_dir=raw)


def versions(topo: dict, lab: dict, out: Path, transport=None, sub: str = "version") -> dict:
    """show version per cEOS through `transport` (default docker exec Cli); OUT/<sub>/<node>.json."""
    t = transport or _cli(topo, lab)
    (out / sub).mkdir(parents=True, exist_ok=True)

    def one(n):
        try:
            doc = t.run(n, ["show version"])[0]
            (out / sub / f"{n}.json").write_text(json.dumps(doc, indent=1))
            return n, doc.get("version") or "no version"
        except Exception as e:  # noqa: BLE001 - one row per device
            return n, f"ERROR {type(e).__name__}: {e}"[:200]
    with ThreadPoolExecutor(lab["ready_workers"]) as ex:
        return dict(ex.map(one, [n["name"] for n in _ceos(topo)]))


def lab_tls(topo: dict, configs: dict[str, str], out: Path, days: int) -> dict:
    """A lab CA and a certificate and key per cEOS node (lab/security/eapi_tls.py) under the file names its render's
    SSL profile gives, bound into the node at the directories behind certificate: and sslkey:, so the profile is
    valid at first boot (EOS stops serving eAPI when the profile names missing files). Changes topo in place."""
    from lab.day2.vault import eapi_tls_files
    from lab.security.eapi_tls import CERT_DIR, KEY_DIR, write_lab
    ceos = _ceos(topo)
    names = {}
    for n in ceos:
        f = eapi_tls_files(configs.get(n["name"], ""))
        if f is None:
            raise ValueError(f"{n['name']}: render has no management security SSL profile certificate line")
        names[n["name"]] = f
    if len(set(names.values())) != 1:
        raise ValueError(f"renders name different certificate files: {sorted(set(names.values()))}")
    cert, key = next(iter(names.values()))
    binds = write_lab(out, {n["name"]: n["mgmt_ipv4"] for n in ceos}, cert, key, days)
    for n in ceos:
        keep = [b for b in n.get("binds", []) if not b.endswith((f":{CERT_DIR}", f":{KEY_DIR}"))]
        n["binds"] = keep + binds[n["name"]]
    return {"nodes": len(ceos), "certificate": cert, "key": key, "ca": str(out / "ca.pem")}


def ssl_profile_name(config: str) -> str | None:
    """The `management security` SSL profile name of a render, or None."""
    m = re.search(r"(?m)^management security\n   ssl profile (\S+)$", config)
    return m[1] if m else None


def tls_state_problems(profile_text: str, http_text: str, profile: str) -> list[str]:
    """Problems in the text of `show management security ssl profile <profile>` and `show management api
    http-commands`: the profile must be valid, eAPI enabled, its HTTPS server running and using that profile."""
    out = []
    row = re.search(rf"(?m)^\s*{re.escape(profile)}\s+(\S+)(.*)$", profile_text)
    if not row or row[1].lower() != "valid":
        out.append(f"SSL profile {profile} not valid: {(row[0].strip() if row else 'not listed')[:160]}")
    if not re.search(r"(?mi)^Enabled:\s+Yes\b", http_text):
        out.append("eAPI (management api http-commands) not enabled")
    if not re.search(r"(?mi)^HTTPS server:\s+running\b", http_text):
        out.append("HTTPS server not running")
    # cEOS 4.36.2F: "SSL Profile: EAPI-TLS, valid" (name, then the profile state)
    m = re.search(r"(?mi)^SSL Profile:\s+([^,\s]+)\s*(?:,\s*(\S+))?", http_text)
    if not m or m[1] != profile:
        out.append(f"eAPI SSL profile is {m[1] if m else 'not shown'}, want {profile}")
    elif (m[2] or "").lower() != "valid":
        out.append(f"eAPI SSL profile {profile} not valid ({m[2] or 'no state shown'})")
    return out


def tls_state_all(topo: dict, lab: dict, configs: dict[str, str], out: Path, transport=None,
                  sleep=None, clock=None) -> dict:
    """{cEOS node: problems} over docker exec Cli (no eAPI needed); text replies kept under OUT/tls-state/.
    A node is read again every lab tls_state_poll_s until it passes or lab tls_state_wait_s has gone by: eAPI and
    its HTTPS server can come up after the Cli does."""
    t = transport or _cli(topo, lab)
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    (out / "tls-state").mkdir(parents=True, exist_ok=True)

    def read(n, prof):
        try:
            a = t.run(n, [f"show management security ssl profile {prof}"], "text")[0]["output"]
            b = t.run(n, ["show management api http-commands"], "text")[0]["output"]
        except Exception as e:  # noqa: BLE001 - one row per device
            return [f"ERROR {type(e).__name__}: {e}"[:200]]
        (out / "tls-state" / f"{n}.txt").write_text(a + "\n" + b)
        return tls_state_problems(a, b, prof)

    def one(n):
        prof = ssl_profile_name(configs.get(n, ""))
        if not prof:
            return n, ["render has no management security SSL profile"]
        end = clock() + lab["tls_state_wait_s"]
        while True:
            bad = read(n, prof)
            if not bad or clock() >= end:
                return n, bad
            sleep(lab["tls_state_poll_s"])
    with ThreadPoolExecutor(lab["ready_workers"]) as ex:
        return dict(ex.map(one, [n["name"] for n in _ceos(topo)]))


def _configs(d: Path) -> dict[str, str]:
    return {p.stem: p.read_text() for p in sorted(Path(d).glob("*.cfg"))}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=["fetch", "targets", "build", "prep", "waves", "ready", "flags", "version", "eapi", "fabric-wait",
                                       "tls", "eapi-tls", "tls-state",
                                       "render-diff", "fabric-verdict"])
    ap.add_argument("--lab", type=Path, default=LAB)
    ap.add_argument("--address")
    ap.add_argument("--token-env")
    ap.add_argument("--branch")
    ap.add_argument("--inventory", type=Path)
    ap.add_argument("--infrahub-yml", type=Path)
    ap.add_argument("--configs-dir", type=Path)
    ap.add_argument("--topology", type=Path)
    ap.add_argument("--booted-dir", type=Path)
    ap.add_argument("--results", type=Path)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--mgmt-network", type=Path, help="build: JSON {subnet, reserved} (rendered monitoring subnet)")
    ap.add_argument("--wave", choices=["1", "2"], help="ready/flags/version/eapi/fabric-wait: only this wave's nodes "
                    "(waves.json next to the topology; fabric sessions with both ends in the wave)")
    ap.add_argument("--ca", type=Path, help="eapi-tls: the lab CA (tls --out DIR/ca.pem) eAPI is verified against")
    ap.add_argument("--require", action="store_true", help="eapi-tls: fail when a switch does not verify (default: "
                    "report only, since eAPI from the lab host has not been shown to answer in the lab)")
    a = ap.parse_args(argv)
    if a.action == "eapi-tls" and not a.ca:
        ap.error("eapi-tls needs --ca")
    lab = load_lab(a.lab)
    try:
        if a.action == "fetch":
            inv = fetch(a.address, os.environ[a.token_env], a.branch, lab)
            a.out.write_text(json.dumps(inv, indent=1))
            print(f"SUMMARY: fetched {len(inv['devices'])} devices, {len(inv['models'])} models, {len(inv['cables'])} cables, "
                  f"{len(inv['interfaces'])} {lab['test_hosts']['port_role']} interfaces from branch {a.branch}")
            return 0
        inv = json.loads(a.inventory.read_text()) if a.inventory else None
        if a.action == "targets":
            import yaml
            sel = select(inv, lab)
            print(f"SUMMARY: derived from Infrahub: {json.dumps(sel['counts'])}")
            check_count(sel, lab)
            t = render_targets(inv, sel, yaml.safe_load(a.infrahub_yml.read_text()))
            a.out.write_text("".join(f"{d}\t{x}\n" for d, x in t.items()))
            print(f"SUMMARY: {len(t)} lab cEOS to render ({len(sel['standins'])} stand-ins as Linux, left out "
                  f"{sel['left_out']}); pods {sel['pods']}")
            return 0
        if a.action == "build":
            from lab.clab_topology import validate
            mn = json.loads(a.mgmt_network.read_text()) if a.mgmt_network else None
            doc = build_input(inv, lab, _configs(a.configs_dir), mn)
            p = validate(doc)
            if p:
                raise ValueError("topology input breaks the contract: " + "; ".join(p[:10]))
            a.out.mkdir(parents=True, exist_ok=True)
            (a.out / "lab_topology_input.json").write_text(json.dumps(doc, indent=1))
            k = {}
            for n in doc["nodes"]:
                k[(n["groups"].get("role") if n["kind"] == LINUX else CEOS)] = k.get(
                    n["groups"].get("role") if n["kind"] == LINUX else CEOS, 0) + 1
            print(f"SUMMARY: topology input {len(doc['nodes'])} nodes {k}, {len(doc['links'])} links")
            print("RESULT build: PASS")
            return 0
        topo = json.loads(a.topology.read_text())
        if a.action == "waves":
            w = waves(topo, lab)
            (a.topology.parent / "waves.json").write_text(json.dumps(w, indent=1))
            for k, v in w.items():
                c = sum(n["kind"] == CEOS for n in topo["nodes"] if n["name"] in v)
                pods = sorted({(n.get("groups") or {}).get("pod") or "-" for n in topo["nodes"] if n["name"] in v})
                print(f"SUMMARY: wave {k}: {len(v)} nodes ({c} cEOS), pods {pods}")
            return 0
        if a.wave:
            topo = sub_topology(topo, json.loads((a.topology.parent / "waves.json").read_text())[a.wave])
        if a.action == "tls":
            r = lab_tls(topo, _configs(a.configs_dir), a.out, lab["eapi_tls_cert_days"])
            a.topology.write_text(json.dumps(topo, indent=1))
            print(f"SUMMARY: lab eAPI certificates for {r['nodes']} cEOS ({r['certificate']}, {r['key']}), "
                  f"CA {r['ca']}")
            return 0
        if a.action == "tls-state":
            # the gate: SSL profile valid and eAPI HTTPS running with it, read over docker exec Cli
            res = tls_state_all(topo, lab, _configs(a.configs_dir), a.out)
            bad = sorted(n for n, v in res.items() if v)
            (a.out / "tls-state.json").write_text(json.dumps(res, indent=1))
            for n in bad[:20]:
                print(f"{n:<24} {'; '.join(res[n])}")
            print(f"SUMMARY: eAPI SSL profile valid and HTTPS running with it on {len(res) - len(bad)} of "
                  f"{len(res)} cEOS")
            print(f"RESULT tls-state: {'PASS' if res and not bad else 'FAIL'}")
            return 0 if res and not bad else 1
        if a.action == "eapi-tls":
            # the gate: eAPI show version on every cEOS with certificate and host name checks against the lab CA
            import ssl

            from lab.eos_transport import EapiTransport
            ctx = ssl.create_default_context(cafile=str(a.ca))
            t = EapiTransport({n["name"]: n["mgmt_ipv4"] for n in _ceos(topo)}, os.environ["EOS_USERNAME"],
                              os.environ["EOS_PASSWORD"], verify_tls=ctx, timeout=lab["eapi_timeout_s"])
            res = versions(topo, lab, a.out, t, "eapi-tls-version")
            bad = sorted(n for n, v in res.items() if v.startswith("ERROR") or v == "no version")
            a.out.mkdir(parents=True, exist_ok=True)
            (a.out / "eapi-tls.json").write_text(json.dumps(res, indent=1))
            for n, v in sorted(res.items()):
                print(f"{n:<24} {'failed ' + v if n in bad else 'OK ' + v}")
            print(f"SUMMARY: eAPI show version verified against the lab CA: verified {len(res) - len(bad)} of "
                  f"{len(res)}; failing {bad[:10]}")
            if not a.require:
                print("RESULT eapi-tls: INFO (report only; --require makes it a gate)")
                return 0
            print(f"RESULT eapi-tls: {'PASS' if res and not bad else 'FAIL'}")
            return 0 if res and not bad else 1
        if a.action == "prep":
            cfg = lab_configs(topo, _configs(a.configs_dir), os.environ["EOS_USERNAME"], os.environ["EOS_PASSWORD_HASH"])
            a.out.mkdir(parents=True, exist_ok=True)
            for n, t in cfg.items():
                (a.out / f"{n}.cfg").write_text(t)
            print(f"SUMMARY: {len(cfg)} lab startup-configs written")
            return 0
        if a.action == "ready":
            res = ready_all(topo, lab)
            a.out.mkdir(parents=True, exist_ok=True)
            (a.out / "ready.json").write_text(json.dumps(res, indent=1))
            bad = sorted(n for n, r in res.items() if not r["ready"])
            slow = max((r["seconds"] for r in res.values()), default=0)
            print(f"SUMMARY: docker exec Cli ready {len(res) - len(bad)}/{len(res)}, slowest {slow} s; not ready {bad[:20]}")
            print(f"RESULT ready: {'PASS' if res and not bad else 'FAIL'}")
            return 0 if res and not bad else 1
        if a.action == "flags":
            rec = flags_all(topo, lab, _configs(a.configs_dir), a.out)
            (a.out / "lab_flags.json").write_text(json.dumps(rec, indent=1))
            print(f"SUMMARY: lab flags applied on {len(rec)} cEOS")
            return 0
        if a.action in ("version", "eapi"):
            # version: docker exec Cli, the gate. eapi: eAPI on the lab address, information only (never a gate)
            res = versions(topo, lab, a.out, _eapi(topo, lab, None) if a.action == "eapi" else None,
                           "eapi-version" if a.action == "eapi" else "version")
            bad = sorted(n for n, v in res.items() if v.startswith("ERROR") or v == "no version")
            (a.out / f"{a.action}.json").write_text(json.dumps(res, indent=1))
            print(f"SUMMARY: {'eAPI (info only)' if a.action == 'eapi' else 'docker exec Cli'} show version "
                  f"{len(res) - len(bad)}/{len(res)}; failing {bad[:10]} {[res[b] for b in bad[:2]]}")
            if a.action == "eapi":
                print("RESULT eapi: INFO")
                return 0
            print(f"RESULT version: {'PASS' if res and not bad else 'FAIL'}")
            return 0 if res and not bad else 1
        configs = _configs(a.configs_dir)
        present, absent = fabric_checks(configs, topo)
        if a.action == "fabric-wait":
            from lab.checks.eos_checks import check_device
            t = _cli(topo, lab)
            intent = build_intent({n["name"]: configs[n["name"]] for n in _ceos(topo)})

            def read(checks):
                by = {}
                for c in checks:
                    by.setdefault(c["node"], []).append(c)
                with ThreadPoolExecutor(lab["fabric_workers"]) as ex:
                    return [r for rs in ex.map(lambda kv: check_device(t, kv[0], kv[1], intent[kv[0]]), by.items())
                            for r in rs]
            w = wait_fabric(read, present, lab["fabric_timeout_s"], lab["fabric_poll_s"])
            a.out.mkdir(parents=True, exist_ok=True)
            (a.out / "fabric_wait.json").write_text(json.dumps({**w, "absent": absent}, indent=1))
            print(f"SUMMARY: fabric sessions with a lab peer: {len(present) - len(w['bad'])}/{len(present)} Established "
                  f"after {w['s']} s ({len(w['attempts'])} reads); {len(absent)} without a lab peer (RECORD)")
            print(f"RESULT fabric-wait: {'PASS' if w['ok'] and present else 'FAIL'}")
            return 0 if w["ok"] and present else 1
        if a.action == "fabric-verdict":
            lines, ok = fabric_verdict(json.loads(a.results.read_text())["results"], present)
            print("\n".join(lines))
            return 0 if ok else 1
        if a.action == "render-diff":
            booted = _configs(a.booted_dir)
            a.out.mkdir(parents=True, exist_ok=True)
            rows, bad = [], []
            for n in sorted(x["name"] for x in _ceos(topo)):
                if n not in booted:
                    rows.append(f"## {n}: no booted startup-config read")
                    bad.append(n)
                    continue
                d = render_diff(configs[n], booted[n], os.environ["EOS_USERNAME"])
                if d:
                    bad.append(n)
                    rows += [f"## {n}"] + d[:200]
            (a.out / "render-diff.txt").write_text("\n".join(rows) + ("\n" if rows else ""))
            print(f"SUMMARY: render equals booted on {len(_ceos(topo)) - len(bad)}/{len(_ceos(topo))}; differ {bad[:10]}")
            print(f"RESULT render-diff: {'PASS' if not bad else 'FAIL'}")
            return 0 if not bad else 1
    except (ValueError, KeyError, OSError) as e:
        print(f"ERROR {type(e).__name__}: {e}"[:800], file=sys.stderr)
        print(f"RESULT {a.action}: FAIL")
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
