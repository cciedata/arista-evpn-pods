"""ISP route limits on the edge devices of the real topology, FRR ISP containers on their ISP ports.

Reuses lab/checks/isp_limits.py (proven live on one cEOS): its ISP neighbor extraction, phase counts, FRR
peer control, BGP readiness poll and verdict checks. What differs in the lab: the edge cEOS runs its own rendered config
(Infrahub intent), so the ISP sessions are the rendered ones. The FRR ISP containers are lab topology nodes
(groups.role = isp_role) linked to the edge ISP ports; each FRR takes the rendered neighbor address of its link, and
the description of that neighbor (`<ISP router> <ISP interface>`) must name the FRR node and its interface, else the
plan stops (intent and topology disagree). The limits under test are LAB values (lab/fullab/border_lab.yml isp.limits):
only the numbers of the rendered `maximum-routes ... warning-limit ... percent` and `maximum-accepted-routes` lines of
the tested peers are replaced for the test, and the rendered lines are pushed back afterwards.

  python3 -m lab.fullab.isp_edge plan --configs-dir DIR --topology lab_topology_input.json --out OUT [--edges E ...]
  python3 -m lab.fullab.isp_edge setup --out OUT          (bring-up: FRR ISP BGP up before the border post-checks)
  python3 -m lab.fullab.isp_edge run --out OUT [--insecure]
  python3 -m lab.fullab.isp_edge verdict --out OUT

plan writes OUT/isp_plan.json and OUT/frr/<ISP node>/{frr.conf,daemons,vtysh.conf} (bring-up binds daemons; the run
applies frr.conf with vtysh -f). run per edge: lab flags, FRR addresses + config, EOS-side ping gate per IPv4 ISP
session, BGP ready + ISP peers Established, the other IPv4 ISP sessions of the edge shut on FRR (the default must come
from the two tested sessions only), lab limits pushed, phases a, d, b, c (isp_limits order), restore (extras gone,
rendered limit lines back, clear of the torn-down session, other sessions back, every IPv4 ISP peer Established).
Readings go to OUT/isp_phases.json, every eAPI reply to OUT/raw/. Output: SUMMARY: PASS|FAIL lines, RESULT ISP <edge>:,
RESULT: PASS|FAIL. Exit 0 only on PASS. Credentials: EOS_USERNAME / EOS_PASSWORD.
"""
from __future__ import annotations

import argparse
import base64
import copy
import ipaddress
import json
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from lab.checks import isp_limits as IL  # noqa: E402
from lab.checks.intent import _blocks, norm_iface  # noqa: E402
from lab.fullab import failure_domain as F  # noqa: E402

LAB = ROOT / "lab/fullab/border_lab.yml"
DEFAULT6 = "::/0"


# ---------------------------------------------------------------- intent (pure)

def iface_addrs(text: str) -> dict[str, dict[str, str]]:
    """{interface: {'v4': cidr, 'v6': cidr}} of the rendered interface blocks (no virtual / link-local addresses)."""
    out: dict[str, dict[str, str]] = {}
    for head, body in _blocks(text):
        if not head.startswith("interface "):
            continue
        name = norm_iface(head.split()[1])
        for b in body:
            m = re.match(r"^ip address (\d+\.\d+\.\d+\.\d+/\d+)$", b)
            if m:
                out.setdefault(name, {})["v4"] = m.group(1)
            m = re.match(r"^ipv6 address ([0-9A-Fa-f:]+/\d+)$", b)
            if m and not ipaddress.ip_interface(m.group(1)).ip.is_link_local:
                out.setdefault(name, {})["v6"] = m.group(1)
    return out


def bgp_neighbors(text: str) -> tuple[str, dict[str, list[str]]]:
    """(local ASN, {neighbor address: [attribute text, ...]}) of the top level of `router bgp` (default VRF)."""
    m = re.search(r"^router bgp (\S+)$", text, re.M)
    if not m:
        raise ValueError("rendered config has no router bgp")
    nbr: dict[str, list[str]] = {}
    for ln in IL._block(text, f"router bgp {m.group(1)}")[1:]:
        mm = re.match(r"^   neighbor (\S+) (.+)$", ln)
        if mm:
            try:
                ipaddress.ip_address(mm.group(1))
            except ValueError:
                continue
            nbr.setdefault(mm.group(1), []).append(mm.group(2))
    return m.group(1), nbr


def is_isp(attrs: list[str]) -> bool:
    """The limit line is what marks an ISP peer in the render (same rule as isp_limits.extract_isp)."""
    return any(a.startswith("maximum-routes ") for a in attrs)


def isp_sessions(configs: dict[str, str], topo: dict, lab: dict) -> list[dict]:
    """Every rendered ISP session (IPv4 and IPv6) on a link between a lab ISP node and a lab cEOS with a config:
    {isp, isp_iface, edge, edge_iface, af, isp_ip, edge_ip, plen, isp_asn, edge_asn}. The neighbor description must
    name the ISP node and its interface (intent = topology), else ValueError."""
    kinds = {n["name"]: n for n in topo["nodes"]}
    isps = {n["name"] for n in topo["nodes"] if n["kind"] == "linux" and (n.get("groups") or {}).get("role") == lab["isp_role"]}
    out = []
    for ln in topo["links"]:
        for me, other in ((ln["a"], ln["b"]), (ln["b"], ln["a"])):
            if me["node"] not in isps or (kinds.get(other["node"]) or {}).get("kind") != "arista_ceos":
                continue
            edge, eif = other["node"], norm_iface(other["interface"])
            if edge not in configs:
                raise ValueError(f"ISP node {me['node']} links to {edge}, which has no rendered config")
            asn, nbr = bgp_neighbors(configs[edge])
            addrs = iface_addrs(configs[edge]).get(eif) or {}
            if not addrs:
                raise ValueError(f"{edge} {eif} (link to {me['node']}) has no address in the rendered config")
            for af in ("v4", "v6"):
                if af not in addrs:
                    continue
                net = ipaddress.ip_interface(addrs[af]).network
                hits = [ip for ip, at in nbr.items() if is_isp(at) and ipaddress.ip_address(ip) in net]
                if len(hits) != 1:
                    raise ValueError(f"{edge} {eif} {af} {net}: want one rendered ISP neighbor, render has {hits}")
                ip = hits[0]
                desc = next((a.split(None, 1)[1] for a in nbr[ip] if a.startswith("description ")), "")
                if desc.split()[:2] != [me["node"], me["interface"]]:
                    raise ValueError(f"{edge} neighbor {ip} description '{desc}' does not name the linked "
                                     f"{me['node']} {me['interface']}")
                remote = next(a.split()[1] for a in nbr[ip] if a.startswith("remote-as "))
                out.append({"isp": me["node"], "isp_iface": me["interface"], "edge": edge, "edge_iface": eif, "af": af,
                            "isp_ip": str(ipaddress.ip_address(ip)), "edge_ip": addrs[af].split("/")[0],
                            "plen": net.prefixlen, "isp_asn": remote, "edge_asn": asn})
    return out


# ---------------------------------------------------------------- lab-limit lines (pure)

def lab_peer(peer: dict, limits: dict) -> dict:
    """The rendered peer with the lab limit values (isp_limits.limits() derives the phase counts from them)."""
    p = copy.deepcopy(peer)
    p.update(max_routes=int(limits["max_routes"]), warning_percent=int(limits["warning_percent"]),
             max_accepted=int(limits["max_accepted"]))
    return p


def limit_attr(attr: str, limits: dict) -> str | None:
    """A rendered limit attribute with the lab numbers in it; None for any other attribute. The keyword form is the
    rendered one; an unexpected form is refused."""
    w = attr.split()
    if w[0] == "maximum-routes":
        if len(w) != 5 or w[2] != "warning-limit" or w[4] != "percent":
            raise ValueError(f"unexpected rendered limit line form: '{attr}'")
        return f"maximum-routes {int(limits['max_routes'])} warning-limit {int(limits['warning_percent'])} percent"
    if w[0] == "maximum-accepted-routes":
        if len(w) != 2:
            raise ValueError(f"unexpected rendered limit line form: '{attr}'")
        return f"maximum-accepted-routes {int(limits['max_accepted'])}"
    return None


def limit_lines(asn: str, peers: list[dict], limits: dict | None) -> list[str]:
    """`router bgp` + the tested peers' limit lines: lab numbers (limits given) or the rendered ones (None = restore)."""
    out = [f"router bgp {asn}"]
    for p in peers:
        for a in p["attrs"]:
            if a.split()[0] in ("maximum-routes", "maximum-accepted-routes"):
                out.append(f"   neighbor {p['rendered_ip']} {a if limits is None else limit_attr(a, limits)}")
    if len(out) != 1 + 2 * len(peers):
        raise ValueError(f"want a maximum-routes and a maximum-accepted-routes line per tested peer, got {out[1:]}")
    return out


# ---------------------------------------------------------------- ISP preference (pure)

def isp_local_preference(text: str, route_map: str) -> int:
    """The `set local-preference` of the rendered inbound route-map of an ISP neighbor."""
    sets = [ln.split()[-1] for ln in IL._block(text, f"route-map {route_map} permit 1")
            if ln.strip().startswith("set local-preference ")]
    if len(sets) != 1:
        raise ValueError(f"route-map {route_map}: want one set local-preference, "
                         f"render has {len(sets)}")
    return int(sets[0])


def preference_order(text: str, edge: str, tested: list[dict]) -> list[dict]:
    """The tested ISP routers ordered by the rendered local-preference, highest first: ISP1 = the
    edge's own preferred ISP, ISP2 = its own next one, so phase d expects the default via the edge's own ISP2 when its
    ISP1 is lost (not via the border leaves, whose default carries no inbound policy on the edge). Equal values stop
    the plan: the order would again be an AS-path tie."""
    for t in tested:
        rm = next(a.split()[1] for a in t["attrs"] if a.startswith("route-map ") and a.endswith(" in"))
        t["local_preference"] = isp_local_preference(text, rm)
    out = sorted(tested, key=lambda t: -t["local_preference"])
    if len({t["local_preference"] for t in out}) != len(out):
        raise ValueError(f"{edge}: tested ISP routers share a local-preference: "
                         f"{[(t['router'], t['local_preference']) for t in out]}")
    return out


# ---------------------------------------------------------------- FRR config (pure)

def frr_conf(node: str, sessions: list[dict], backup_prepend: int, pool: str) -> str:
    """FRR ISP node: own AS = the rendered remote-as; one neighbor per rendered session on its links; sends a default
    per address family by a network statement (so the backup's outbound route map applies, unlike default-originate),
    plus `redistribute static` for the IPv4 extras. backup_prepend > 0 makes it the backup (AS prepended)."""
    asns = sorted({s["isp_asn"] for s in sessions})
    if len(asns) != 1:
        raise ValueError(f"ISP node {node}: sessions with different remote-as {asns}")
    v4 = [s for s in sessions if s["af"] == "v4"]
    v6 = [s for s in sessions if s["af"] == "v6"]
    if not v4:
        raise ValueError(f"ISP node {node}: no IPv4 session for a router-id")
    asn = asns[0]
    lines = ["frr defaults traditional", f"hostname {node}", "!"]
    # An ISP sends only what the test sends (default + the extras pool), never another edge's routes: the FRR ISP is
    # shared by both edges and would otherwise transit the other edge's aggregate (+1 received in the lab).
    lines += [f"ip prefix-list LAB-ISP-OUT seq 5 permit {IL.DEFAULT}",
              f"ip prefix-list LAB-ISP-OUT seq 10 permit {pool} le 32", f"ipv6 prefix-list LAB-ISP-OUT-V6 seq 5 permit {DEFAULT6}", "!"]
    lines += ["route-map ISP-OUT permit 10", "   match ip address prefix-list LAB-ISP-OUT"]
    if backup_prepend:
        lines += ["   set as-path prepend " + " ".join([asn] * backup_prepend)]
    lines += ["!", "route-map ISP-OUT-V6 permit 10", "   match ipv6 address prefix-list LAB-ISP-OUT-V6"]
    if backup_prepend:
        lines += ["   set as-path prepend " + " ".join([asn] * backup_prepend)]
    lines += ["!"]
    lines += [f"router bgp {asn}", f"   bgp router-id {v4[0]['isp_ip']}", "   no bgp ebgp-requires-policy",
              "   no bgp network import-check", "   no bgp default ipv4-unicast"]
    lines += [f"   neighbor {s['edge_ip']} remote-as {s['edge_asn']}" for s in sessions]
    lines += ["   address-family ipv4 unicast", f"      network {IL.DEFAULT}", "      redistribute static"]
    for s in v4:
        lines.append(f"      neighbor {s['edge_ip']} activate")
        lines.append(f"      neighbor {s['edge_ip']} route-map ISP-OUT out")
    lines.append("   exit-address-family")
    if v6:
        lines += ["   address-family ipv6 unicast", f"      network {DEFAULT6}"]
        for s in v6:
            lines.append(f"      neighbor {s['edge_ip']} activate")
            lines.append(f"      neighbor {s['edge_ip']} route-map ISP-OUT-V6 out")
        lines.append("   exit-address-family")
    return "\n".join(lines + ["!", "line vty", "!"]) + "\n"


# ---------------------------------------------------------------- plan (pure)

def build_plan(configs: dict[str, str], topo: dict, lab: dict, edges: list[str] | None = None) -> dict:
    L = lab["isp"]
    sess = isp_sessions(configs, topo, lab)
    nodes = {n["name"]: n for n in topo["nodes"]}
    prefix = lab["container_prefix"].format(lab_name=topo["lab_name"])
    all_edges = sorted({s["edge"] for s in sess})
    edges = all_edges if edges is None else edges
    if not edges or set(edges) - set(all_edges):
        raise ValueError(f"edges {edges}: the lab has ISP links on {all_edges}")
    out_edges, backup = {}, set()
    for e in edges:
        mine = [s for s in sess if s["edge"] == e]
        ext = IL.extract_isp(configs[e], L["isp_routers"])
        by_ip = {s["isp_ip"]: s for s in mine}
        tested = []
        for p in ext["peers"]:
            s = by_ip.get(str(ipaddress.ip_address(p["rendered_ip"])))
            if s is None:
                raise ValueError(f"{e}: tested ISP neighbor {p['rendered_ip']} ({p['router']}) has no FRR node on its link")
            if s["isp"] != p["router"]:
                raise ValueError(f"{e}: neighbor {p['rendered_ip']} description names {p['router']}, link is {s['isp']}")
            tested.append({**s, "router": p["router"], "attrs": p["attrs"], "rendered_ip": p["rendered_ip"],
                           "container": prefix + s["isp"], "rendered_limits": {k: p[k] for k in
                                                                               ("max_routes", "warning_percent", "max_accepted")}})
        tested = preference_order(configs[e], e, tested)
        backup.add(tested[1]["isp"])
        lim = IL.limits(lab_peer(ext["peers"][0], L["limits"]))
        others = [s for s in mine if s["af"] == "v4" and s["isp_ip"] not in {t["isp_ip"] for t in tested}]
        if e not in nodes or "mgmt_ipv4" not in nodes[e]:
            raise ValueError(f"{e}: no management address in the topology input")
        out_edges[e] = {
            "asn": ext["asn"], "target": nodes[e]["mgmt_ipv4"], "limits": lim, "tested": tested,
            "lab_lines": limit_lines(ext["asn"], ext["peers"], L["limits"]),
            "restore_lines": limit_lines(ext["asn"], ext["peers"], None),
            "isolate": [{**s, "container": prefix + s["isp"]} for s in others],
            "v4_peers": sorted(s["isp_ip"] for s in mine if s["af"] == "v4"),
            "sessions": mine,
        }
    used = sorted({s["isp"] for e in out_edges.values() for s in e["sessions"]})
    isp = {n: {"container": prefix + n, "asn": next(s["isp_asn"] for s in sess if s["isp"] == n),
               "sessions": [s for s in sess if s["isp"] == n],
               "conf": frr_conf(n, [s for s in sess if s["isp"] == n], L["backup_prepend"] if n in backup else 0, L["extra_prefix_pool"])}
           for n in used}
    return {"edges": out_edges, "isp": isp, "container_prefix": prefix, "ceos": sorted(out_edges),
            "targets": {e: v["target"] for e, v in out_edges.items()}}


# ---------------------------------------------------------------- verdict (pure)

def edge_rows(plan_e: dict, ph: dict, regex: str) -> list:
    """Rows of one edge from its recorded phases: the isp_limits checks a, d, b, c on the tested pair, then restore."""
    if ph.get("error") and "pre_rows" not in ph:
        return [F.row("ISP run completed", False, ph["error"][:300])]
    rows = [F.row(f"ISP {n}", ok, d) for n, ok, d in ph.get("pre_rows", [])]
    if any(r[1] == "FAIL" for r in rows):
        return rows
    lim = plan_e["limits"]
    isp1, isp2 = (t["isp_ip"] for t in plan_e["tested"][:2])
    lp = [t.get("local_preference") for t in plan_e["tested"][:2]]
    if ph.get("error"):
        rows.append(F.row("ISP run completed", False, ph["error"][:300]))
    else:
        try:
            a = ph["a"]
            res = IL.check_a(a["summary"], a["route"], isp1, lim)
            res += [(n, ok, f"{d}; local-preference own ISP1 {lp[0]} > own ISP2 {lp[1]}")
                    for n, ok, d in IL.check_d(ph["d"]["route_isp1_down"], ph["d"]["route_isp1_back"], isp1, isp2)]
            base = IL.warning_lines(a["new_log"], isp1, regex)
            res += IL.check_b(ph["b"]["summary"], ph["b"]["new_log"], isp1, lim, regex, base)
            res += IL.check_c(ph["c"]["summary_after_breach"], ph["c"]["summary_after_hold"], isp1, lim)
        except KeyError as e:
            res = [("phases recorded", False, f"missing {e}")]
        note = LOG_SOURCE_NOTE.format(path=ph.get("log_source", "/var/log/agents/Bgp-*"))
        rows += [F.row(f"ISP {n}", ok, f"{d}; {note}" if n == "b warning logged" else d) for n, ok, d in res]
    r = ph.get("restore") or {}
    st = {ip: IL.peer_row(r.get("summary") or {}, ip).get("peerState") for ip in plan_e["v4_peers"]}
    rows.append(F.row("ISP restore: rendered limits back, every IPv4 ISP peer Established",
                      bool(st) and not r.get("errors") and all(v == "Established" for v in st.values()),
                      f"peers {st}; errors {r.get('errors') or 'none'}"))
    return rows


def judge(out: Path, regex: str) -> tuple[list[str], bool]:
    plan = json.loads((out / "isp_plan.json").read_text())
    ph = json.loads((out / "isp_phases.json").read_text())
    res = {f"ISP {e}": edge_rows(pe, (ph.get("edges") or {}).get(e) or {"error": "edge not run"}, regex)
           for e, pe in plan["edges"].items()}
    return F.verdict(res)


# ---------------------------------------------------------------- live run

class OneNode:
    """isp_limits helpers read node 'c'; this maps it onto the edge device."""

    def __init__(self, t, node: str):
        self.t, self.node = t, node

    def run(self, _node: str, cmds: list, fmt: str = "json") -> list:
        return self.t.run(self.node, cmds, fmt)


def prep_frr(dk: F.Docker, node: str, p: dict, L: dict) -> dict:
    """Addresses on the ISP node's link interfaces, then its config applied with vtysh -f (bgpd must run: daemons)."""
    cmds = []
    for s in p["sessions"]:
        fam = "-6 " if s["af"] == "v6" else ""
        cmds.append(f"ip link set dev {s['isp_iface']} up && ip {fam}addr replace {s['isp_ip']}/{s['plen']} dev {s['isp_iface']}")
    dk.sh(node, " && ".join(cmds))
    b64 = base64.b64encode(p["conf"].encode()).decode()
    dk.sh(node, f"echo {b64} | base64 -d > {L['frr_conf']} && vtysh -f {L['frr_conf']}")
    return {"bgp": dk.sh(node, "vtysh -c 'show bgp summary'", check=False)[-1500:]}


def ping_gate(t, ips: list[str], L: dict) -> list[tuple[str, bool, str]]:
    """EOS side: each IPv4 ISP address answers a ping from the edge (docker ethN order is never relied on)."""
    from lab.eos_transport import TransportError, parse_ping_summary
    rows = []
    for ip in ips:
        try:
            pr = parse_ping_summary(t.run("c", [L["ping"].format(ip=ip)], "text")[0]["output"])
        except TransportError as e:
            pr, why = None, f"{type(e).__name__}: {e}"[:160]
        else:
            why = f"{pr[1]}/{pr[0]} replies" if pr else "unreadable ping output"
        rows.append((f"pre ISP {ip} answers ping from the edge", bool(pr and pr[1]), why))
    return rows


LOG_SOURCE_NOTE = ("source: Bgp agent log {path} in the container; show logging not used: rsyslog cannot start in cEOS "
                   "under the host AppArmor profile rsyslogd (lab artifact)")


def agent_log(dk: F.Docker, e: str, L: dict) -> list[str]:
    """The edge's own %BGP- log lines from its Bgp agent log inside the container (seen in the lab: EOS writes the max-routes
    warning there; show logging misses it because rsyslog crash-loops in cEOS under the host AppArmor profile)."""
    out = dk.sh(e, f"grep -h -s '{L['agent_log_grep']}' {L['agent_log']} || true", check=False)
    return [ln for ln in out.splitlines() if ln.strip()]


def run_edge(t, dk: F.Docker, e: str, pe: dict, L: dict) -> dict:
    from lab.eos_transport import TransportError
    c = OneNode(t, e)
    rec: dict = {"limits": pe["limits"], "log_source": L["agent_log"]}
    isp1, isp2 = (x["isp_ip"] for x in pe["tested"][:2])
    t1 = pe["tested"][0]
    f1 = IL.Frr(t1["container"], t1["isp_asn"], t1["edge_ip"])
    iso = [IL.Frr(s["container"], s["isp_asn"], s["edge_ip"]) for s in pe["isolate"]]
    settle, poll, pool = L["settle_s"], L["poll_s"], L["extra_prefix_pool"]

    def summ():
        return c.run("c", ["show ip bgp summary"])[0]

    def rte():
        return c.run("c", [f"show ip route {IL.DEFAULT}"])[0]

    def log():
        return agent_log(dk, e, L)

    rec["pre_rows"] = ping_gate(c, pe["v4_peers"], L)
    ready = IL.wait_bgp_ready(c, pe["v4_peers"], L)
    rec["bgp_ready"] = {k: v for k, v in ready.items()}
    rec["pre_rows"].append(("pre BGP running and every IPv4 ISP peer Established", ready["ok"], ready["detail"][:300]))
    if not all(ok for _, ok, _ in rec["pre_rows"]):
        rec["diag"] = IL.diagnose(c, pe["v4_peers"], t1["edge_iface"])
        return rec
    try:
        for f in iso:
            f.shut(True)
        c.run("c", ["configure", *pe["lab_lines"], "end"])
        log0 = set(log())
        f1.set_extras(IL.extra_prefixes(pool, pe["limits"]["extra_a"]))
        s = IL.wait(summ, lambda x: IL.peer_row(x, isp1).get("prefixReceived") == pe["limits"]["extra_a"] + 1
                    and IL.peer_row(x, isp2).get("peerState") == "Established", settle, poll)
        r = IL.wait(rte, lambda x: IL.default_nexthops(x) == [isp1], settle, poll)
        rec["a"] = {"summary": s, "route": r, "new_log": [ln for ln in log() if ln not in log0]}

        f1.shut(True)
        rd = IL.wait(rte, lambda x: IL.default_nexthops(x) == [isp2], settle, poll)
        f1.shut(False)
        IL.wait(summ, lambda x: IL.peer_row(x, isp1).get("peerState") == "Established", settle, poll)
        rb = IL.wait(rte, lambda x: IL.default_nexthops(x) == [isp1], settle, poll)
        rec["d"] = {"route_isp1_down": rd, "route_isp1_back": rb}

        logb0 = set(log())
        f1.set_extras(IL.extra_prefixes(pool, pe["limits"]["extra_b"]))
        s = IL.wait(summ, lambda x: IL.peer_row(x, isp1).get("prefixReceived") == pe["limits"]["extra_b"] + 1, settle, poll)
        time.sleep(poll)
        rec["b"] = {"summary": s, "new_log": [ln for ln in log() if ln not in logb0]}

        logc0 = set(log())
        f1.set_extras(IL.extra_prefixes(pool, pe["limits"]["extra_c"]))
        s1 = IL.wait(summ, lambda x: IL.peer_row(x, isp1).get("peerState") != "Established", settle, poll)
        time.sleep(L["hold_s"])
        s2 = summ()
        nb = c.run("c", [f"show ip bgp neighbors {isp1}"], "text")[0]["output"]
        rec["c"] = {"summary_after_breach": s1, "summary_after_hold": s2,
                    "neighbor_lines": [ln.strip() for ln in nb.splitlines() if re.search(r"(?i)reset|maximum|idle|limit", ln)][:6],
                    "new_log": [ln for ln in log() if ln not in logc0]}
    except (TransportError, subprocess.SubprocessError, ValueError) as ex:
        rec["error"] = f"{type(ex).__name__}: {ex}"[:400]
    finally:
        rec["restore"] = restore(c, pe, f1, iso, L)
    return rec


def restore(c, pe: dict, f1, iso: list, L: dict) -> dict:
    """Every step tried, every error kept: extras withdrawn, rendered limit lines back, the breached session cleared,
    the isolated sessions back, then every IPv4 ISP peer Established."""
    from lab.eos_transport import TransportError
    errs = {}
    steps = [("extras", lambda: f1.set_extras([])),
             ("rendered limits", lambda: c.run("c", ["configure", *pe["restore_lines"], "end"])),
             ("clear", lambda: c.run("c", [L["clear_cmd"].format(ip=pe["tested"][0]["isp_ip"])], "text")),
             ("isolated back", lambda: [f.shut(False) for f in iso])]
    for name, fn in steps:
        try:
            fn()
        except (TransportError, subprocess.SubprocessError) as ex:
            errs[name] = f"{type(ex).__name__}: {ex}"[:200]
    try:
        r = IL.wait_bgp_ready(c, pe["v4_peers"], L)
    except TransportError as ex:
        errs["wait"] = f"{type(ex).__name__}: {ex}"[:200]
        r = {"summary": None}
    return {"errors": errs, "summary": r.get("summary"), "established_s": r.get("established_s")}


def setup(out: Path, lab: dict) -> int:
    """Bring-up step (before the border post-checks): lab flags, then every FRR ISP node of the plan gets
    its link addresses and its BGP config (prep_frr), so the rendered ISP sessions of the edges can come up. Nothing on
    the edges is changed beyond the lab flags. Idempotent (run applies the same again)."""
    plan = json.loads((out / "isp_plan.json").read_text())
    dk = F.Docker(plan["container_prefix"], out / "raw" / "docker.jsonl")
    rec: dict = {"time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        rec["lab_flags"] = F.lab_flags(dk, plan, lab)
        rec["frr"] = {n: prep_frr(dk, n, p, lab["isp"]) for n, p in plan["isp"].items()}
    except (RuntimeError, subprocess.SubprocessError) as e:
        rec["error"] = f"{type(e).__name__}: {e}"[:400]
    (out / "isp_setup.json").write_text(json.dumps(rec, indent=1))
    ok = not rec.get("error")
    print(f"SUMMARY: {'PASS' if ok else 'FAIL'} ISP setup: FRR BGP config on {sorted(plan['isp'])}"
          + ("" if ok else f"; {rec['error'][:200]}"))
    print(f"RESULT: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def run(out: Path, lab: dict, insecure: bool, transport: str = "docker") -> int:
    from lab.eos_transport import TransportError, lab_transport
    L = lab["isp"]
    plan = json.loads((out / "isp_plan.json").read_text())
    t = lab_transport(transport, plan["targets"], plan["container_prefix"], L["timeout_s"], out / "raw", insecure)
    dk = F.Docker(plan["container_prefix"], out / "raw" / "docker.jsonl")
    ph: dict = {"time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "edges": {}}
    try:
        ph["lab_flags"] = F.lab_flags(dk, plan, lab)
        ph["frr"] = {n: prep_frr(dk, n, p, L) for n, p in plan["isp"].items()}
    except (RuntimeError, subprocess.SubprocessError) as e:
        ph["prep_error"] = f"{type(e).__name__}: {e}"[:400]
    for e, pe in plan["edges"].items():
        if ph.get("prep_error"):
            ph["edges"][e] = {"error": ph["prep_error"]}
            continue
        try:
            ph["edges"][e] = run_edge(t, dk, e, pe, L)
        except (TransportError, subprocess.SubprocessError, RuntimeError) as ex:
            ph["edges"][e] = {"error": f"{type(ex).__name__}: {ex}"[:400]}
        r = ph["edges"][e].get("bgp_ready") or {}
        print(f"SUMMARY: {e} BGP ready after {r.get('ready_s')} s ({r.get('inactive_replies')} inactive replies), "
              f"ISP peers Established after {r.get('established_s')} s")
    (out / "isp_phases.json").write_text(json.dumps(ph, indent=1))
    lines, ok = judge(out, L["warning_log_regex"])
    print("\n".join(lines))
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=["plan", "setup", "run", "verdict"])
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--lab", type=Path, default=LAB)
    ap.add_argument("--configs-dir", type=Path)
    ap.add_argument("--topology", type=Path, help="lab topology input JSON (lab/contracts/lab_topology_input.md)")
    ap.add_argument("--edges", nargs="+")
    ap.add_argument("--insecure", action="store_true")
    ap.add_argument("--transport", choices=["docker", "eapi"], default="docker", help="docker exec Cli (default: eAPI on Management1 never answered on cEOS) or eAPI")
    a = ap.parse_args(argv)
    lab = F.load_lab(a.lab)
    if a.action == "plan":
        if not (a.configs_dir and a.topology):
            ap.error("plan needs --configs-dir and --topology")
        try:
            plan = build_plan(F.load_configs(a.configs_dir), json.loads(a.topology.read_text()), lab, a.edges)
        except (ValueError, KeyError) as e:
            print(f"ERROR {type(e).__name__}: {e}", file=sys.stderr)
            return 2
        a.out.mkdir(parents=True, exist_ok=True)
        (a.out / "isp_plan.json").write_text(json.dumps(plan, indent=1))
        for n, p in plan["isp"].items():
            d = a.out / "frr" / n
            d.mkdir(parents=True, exist_ok=True)
            (d / "frr.conf").write_text(p["conf"])
            (d / "daemons").write_text(IL.FRR_DAEMONS)
            (d / "vtysh.conf").write_text("service integrated-vtysh-config\n")
        for e, pe in plan["edges"].items():
            print(f"SUMMARY: plan {e} tested {[(x['router'], x['isp_ip']) for x in pe['tested']]} "
                  f"isolated {[x['isp_ip'] for x in pe['isolate']]} lab limits {pe['limits']}")
        return 0
    if a.action == "setup":
        return setup(a.out, lab)
    if a.action == "run":
        return run(a.out, lab, a.insecure, a.transport)
    lines, ok = judge(a.out, lab["isp"]["warning_log_regex"])
    print("\n".join(lines))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
