"""Live test of the ISP neighbor route limits on cEOS against FRR route sources.

The ISP policy under test is rendered from the real edge_config template (tests/render_harness.py) with the design
values of the lab input (lab/checks/isp_limits_lab.yml) laid over the fixture's FabricDesign fields, so the
limits are small enough to cross in a lab. The rendered ISP neighbor lines are kept as they are; only the peer
addresses are mapped onto the lab FRR addresses.

  python3 -m lab.checks.isp_limits build --lab lab/checks/isp_limits_lab.yml --out DIR
      writes DIR/ceos-boot.cfg (startup lines), DIR/ceos-isp.cfg (ISP policy pushed over eAPI),
      DIR/frr-<n>/{frr.conf,daemons,vtysh.conf} and DIR/plan.json
  python3 -m lab.checks.isp_limits run --lab ... --out DIR --ceos ADDR
      pushes ceos-isp.cfg, runs the phases (FRR changes by docker exec vtysh), reads over eAPI, prints
      SUMMARY: lines and RESULT: PASS|FAIL; readings go to DIR/phases.json

Phases (run order a, d, b, c; the extra prefix counts derive from the limits, nothing is fixed here):
  a  ISP1 sends the default + n_a extras (received below the warning): only the default is accepted, session up
  d  ISP1 shut on FRR: the default moves to ISP2; ISP1 back: the default returns to ISP1
  b  ISP1 sends n_b extras (received above the warning, below maximum-routes): warning logged, session up
  c  ISP1 sends n_c extras (received above maximum-routes): the design expects the session torn down; the
     observed state is recorded either way (EOS counting and teardown semantics are unverified)

Credentials come from EOS_USERNAME / EOS_PASSWORD. Exit 0 only on RESULT: PASS.
"""
from __future__ import annotations

import argparse
import copy
import importlib.util
import ipaddress
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
LIMIT_FIELDS = ("isp_max_routes", "isp_max_routes_warning_percent", "isp_max_accepted_routes")
DEFAULT = "0.0.0.0/0"


# ---------------------------------------------------------------- input and render

def load_lab(path: Path) -> dict:
    lab = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    missing = [f for f in LIMIT_FIELDS if f not in (lab.get("design_override") or {})]
    if missing:
        raise ValueError(f"lab input lacks design_override fields: {missing}")
    if len(lab["lab"]["frr_ips"]) < lab["isp_routers"] or len(lab["lab"]["frr_containers"]) < lab["isp_routers"]:
        raise ValueError("lab input: one FRR address and container per ISP router")
    return lab


def override_design(data: dict, override: dict) -> dict:
    """Lay the lab values over every FabricDesign edge; a field name unknown to the fixture is refused, so the lab
    input can only name real Infrahub fields."""
    out = copy.deepcopy(data)
    edges = out["FabricDesign"]["edges"]
    if not edges:
        raise ValueError("fixture has no FabricDesign")
    for e in edges:
        node = e["node"]
        for k, v in override.items():
            if k not in node:
                raise ValueError(f"design field {k} not in the fixture's FabricDesign")
            node[k] = {"value": v}
    return out


def _harness():
    spec = importlib.util.spec_from_file_location("render_harness", ROOT / "tests" / "render_harness.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def render(lab: dict) -> str:
    fixture = json.loads((ROOT / lab["fixture"]).read_text(encoding="utf-8"))
    return _harness().render(lab["transform"], override_design(fixture["data"], lab["design_override"]))


def _block(text: str, header: str) -> list[str]:
    """Top-level block starting at the exact header line, up to its '!' line (exclusive)."""
    lines = text.splitlines()
    if header not in lines:
        raise ValueError(f"rendered config has no '{header}'")
    i = lines.index(header)
    out = [header]
    for ln in lines[i + 1:]:
        if not ln.startswith(" "):
            break
        out.append(ln)
    return out


def extract_isp(text: str, routers: int) -> dict:
    """ISP policy and the first IPv4 neighbor of each of the first `routers` ISP routers, as rendered."""
    m = re.search(r"^router bgp (\S+)$", text, re.M)
    if not m:
        raise ValueError("rendered config has no router bgp")
    asn = m.group(1)
    bgp = _block(text, f"router bgp {asn}")
    rid = next((ln.strip() for ln in bgp if ln.strip().startswith("router-id ")), None)
    top = [ln for ln in bgp[1:] if ln.startswith("   ") and not ln.startswith("    ")]
    v4 = re.compile(r"^   neighbor (\d+\.\d+\.\d+\.\d+) (.*)$")
    nbr: dict[str, list[str]] = {}
    for ln in top:
        mm = v4.match(ln)
        if mm:
            nbr.setdefault(mm.group(1), []).append(mm.group(2))
    peers, seen = [], set()
    for ip, attrs in nbr.items():
        if not any(a.startswith("maximum-routes ") for a in attrs):
            continue      # the limit lines are what marks an ISP peer in the render
        desc = next((a.split()[1] for a in attrs if a.startswith("description ")), ip)
        if desc in seen:
            continue
        seen.add(desc)
        remote = next(a.split()[1] for a in attrs if a.startswith("remote-as "))
        rm_in = next(a.split()[1] for a in attrs if a.startswith("route-map ") and a.endswith(" in"))
        rm_out = next(a.split()[1] for a in attrs if a.startswith("route-map ") and a.endswith(" out"))
        mr = next(a for a in attrs if a.startswith("maximum-routes ")).split()
        ma = next(a for a in attrs if a.startswith("maximum-accepted-routes ")).split()
        peers.append({"router": desc, "rendered_ip": ip, "remote_as": remote, "attrs": attrs,
                      "route_map_in": rm_in, "route_map_out": rm_out,
                      "max_routes": int(mr[1]), "warning_percent": int(mr[3]), "max_accepted": int(ma[1])})
        if len(peers) == routers:
            break
    if len(peers) < routers:
        raise ValueError(f"render has {len(peers)} ISP routers with limit lines, lab needs {routers}")
    policy, plists = [], []
    for rm in sorted({p["route_map_in"] for p in peers} | {p["route_map_out"] for p in peers}):
        blk = _block(text, f"route-map {rm} permit 1")
        policy.append(blk)
        plists += [ln.split()[-1] for ln in blk if ln.strip().startswith("match ip address prefix-list ")]
    lists = [_block(text, f"ip prefix-list {pl}") for pl in sorted(set(plists))]
    af = [ln for ln in bgp if ln == "   address-family ipv4"]
    return {"asn": asn, "router_id": rid, "no_default_af": "   no bgp default ipv4-unicast" in bgp,
            "af_activate": bool(af), "peers": peers, "prefix_lists": lists, "route_maps": policy}


def limits(peer: dict) -> dict:
    """Extra prefix counts per phase, derived from the rendered limits (received = extras + the default)."""
    mx, warn = peer["max_routes"], peer["warning_percent"]
    wcount = mx * warn // 100
    a = max(1, wcount // 2 - 1)
    b = (wcount + mx) // 2
    c = mx + max(2, mx // 4)
    if not (a + 1 < wcount < b + 1 < mx < c + 1):
        raise ValueError(f"limits too small for distinct phases: max {mx}, warning {warn} %")
    return {"max_routes": mx, "warning_percent": warn, "warning_count": wcount, "max_accepted": peer["max_accepted"],
            "extra_a": a, "extra_b": b, "extra_c": c}


def extra_prefixes(pool: str, n: int) -> list[str]:
    nets = ipaddress.ip_network(pool).subnets(new_prefix=24)
    out = []
    for _ in range(n):
        try:
            out.append(str(next(nets)))
        except StopIteration:
            raise ValueError(f"extra_prefix_pool {pool} holds fewer than {n} /24s") from None
    return out


# ---------------------------------------------------------------- config build

def ceos_boot(text: str, lab: dict) -> list[str]:
    """Startup lines: the rendered routing model line, the lab scaffolding and the lab data interface."""
    L = lab["lab"]
    plen = ipaddress.ip_network(L["data_subnet"]).prefixlen
    model = [ln for ln in text.splitlines() if ln.startswith("service routing protocols model ")]
    return model + list(L["boot_lines"]) + [f"interface {L['ceos_data_interface']}", "   no switchport",
                                             f"   ip address {L['ceos_data_ip']}/{plen}"]


def ceos_isp(ext: dict, lab: dict) -> list[str]:
    """The rendered ISP policy and neighbor lines, peer addresses mapped onto the lab FRR addresses."""
    out = []
    for blk in ext["prefix_lists"] + ext["route_maps"]:
        out += blk
    out.append(f"router bgp {ext['asn']}")
    if ext["router_id"]:
        out.append(f"   {ext['router_id']}")
    if ext["no_default_af"]:
        out.append("   no bgp default ipv4-unicast")
    for p, ip in zip(ext["peers"], lab["lab"]["frr_ips"]):
        out += [f"   neighbor {ip} {a}" for a in p["attrs"]]
    if ext["af_activate"]:
        out.append("   address-family ipv4")
        out += [f"      neighbor {ip} activate" for ip in lab["lab"]["frr_ips"][:len(ext["peers"])]]
    return out


def frr_conf(ext: dict, lab: dict, n: int) -> str:
    """FRR peer n: own AS = the rendered remote-as, sends a default (a network statement, so the outbound route map
    applies to it, unlike default-originate); the backup (n > 0) prepends its AS."""
    p, L = ext["peers"][n], lab["lab"]
    me, ceos = L["frr_ips"][n], L["ceos_data_ip"]
    lines = ["frr defaults traditional", f"hostname {L['frr_containers'][n]}", "!"]
    if n:
        lines += ["route-map BACKUP-OUT permit 10", "   set as-path prepend " + " ".join([p["remote_as"]] * L["backup_prepend"]), "!"]
    lines += [f"router bgp {p['remote_as']}", f"   bgp router-id {me}", "   no bgp ebgp-requires-policy",
              "   no bgp network import-check", f"   neighbor {ceos} remote-as {ext['asn']}",
              "   address-family ipv4 unicast", f"      network {DEFAULT}", "      redistribute static"]
    if n:
        lines.append(f"      neighbor {ceos} route-map BACKUP-OUT out")
    lines += ["   exit-address-family", "!", "line vty", "!"]
    return "\n".join(lines) + "\n"


FRR_DAEMONS = "bgpd=yes\nstaticd=yes\nzebra=yes\nvtysh_enable=yes\nzebra_options=\"  -A 127.0.0.1 -s 90000000\"\n" \
              "bgpd_options=\"   -A 127.0.0.1\"\nstaticd_options=\"-A 127.0.0.1\"\n"


def build(lab: dict, out: Path) -> dict:
    text = render(lab)
    ext = extract_isp(text, lab["isp_routers"])
    lim = limits(ext["peers"][0])
    out.mkdir(parents=True, exist_ok=True)
    (out / "rendered.cfg").write_text(text + "\n")
    (out / "ceos-boot.cfg").write_text("\n".join(ceos_boot(text, lab)) + "\n")
    (out / "ceos-isp.cfg").write_text("\n".join(ceos_isp(ext, lab)) + "\n")
    for n in range(len(ext["peers"])):
        d = out / f"frr-{n + 1}"
        d.mkdir(exist_ok=True)
        (d / "frr.conf").write_text(frr_conf(ext, lab, n))
        (d / "daemons").write_text(FRR_DAEMONS)
        (d / "vtysh.conf").write_text("service integrated-vtysh-config\n")
        for f in d.iterdir():
            f.chmod(0o644)
        d.chmod(0o755)
    plan = {"asn": ext["asn"], "limits": lim,
            "peers": [{"router": p["router"], "remote_as": p["remote_as"], "lab_ip": ip, "container": c}
                      for p, ip, c in zip(ext["peers"], lab["lab"]["frr_ips"], lab["lab"]["frr_containers"])]}
    (out / "plan.json").write_text(json.dumps(plan, indent=1))
    return plan


# ---------------------------------------------------------------- verdicts (pure, offline-tested)

def peer_row(summary: dict, ip: str) -> dict:
    return summary.get("vrfs", {}).get("default", {}).get("peers", {}).get(ip, {})


def default_nexthops(route: dict) -> list[str]:
    r = route.get("vrfs", {}).get("default", {}).get("routes", {}).get(DEFAULT)
    return sorted(v.get("nexthopAddr", "") for v in (r or {}).get("vias", []))


def warning_lines(new_log: list[str], ip: str, regex: str) -> list[str]:
    rx = re.compile(regex)
    return [ln for ln in new_log if ip in ln and rx.search(ln)]


def check_a(summary: dict, route: dict, ip: str, lim: dict) -> list[tuple[str, bool, str]]:
    row = peer_row(summary, ip)
    st, rcv, acc = row.get("peerState"), row.get("prefixReceived"), row.get("prefixAccepted")
    want = lim["extra_a"] + 1
    return [
        ("a session up", st == "Established", f"peerState={st}"),
        ("a received = default + extras (below warning)", rcv == want, f"prefixReceived={rcv} want {want}"),
        ("a only the default accepted", acc == 1 and acc <= lim["max_accepted"],
         f"prefixAccepted={acc} want 1 (accepted limit {lim['max_accepted']})"),
        ("a default via ISP1", default_nexthops(route) == [ip], f"0.0.0.0/0 via {default_nexthops(route)}"),
    ]


def check_d(route_down: dict, route_back: dict, isp1: str, isp2: str) -> list[tuple[str, bool, str]]:
    down, back = default_nexthops(route_down), default_nexthops(route_back)
    return [("d ISP1 shut: default via ISP2", down == [isp2], f"0.0.0.0/0 via {down} want [{isp2}]"),
            ("d ISP1 back: default via ISP1", back == [isp1], f"0.0.0.0/0 via {back} want [{isp1}]")]


def check_b(summary: dict, new_log: list[str], ip: str, lim: dict, regex: str,
            base_hits: list[str]) -> list[tuple[str, bool, str]]:
    row = peer_row(summary, ip)
    st, rcv, acc = row.get("peerState"), row.get("prefixReceived"), row.get("prefixAccepted")
    want = lim["extra_b"] + 1
    hits = warning_lines(new_log, ip, regex)
    return [
        ("b no warning below the warning count", not base_hits, f"{len(base_hits)} warning line(s) in phase a"),
        ("b received above warning, below maximum", rcv == want and lim["warning_count"] < want < lim["max_routes"],
         f"prefixReceived={rcv} want {want} (warning {lim['warning_count']}, max {lim['max_routes']})"),
        ("b warning logged", bool(hits), (hits[0][:160] if hits else "no log line with the peer and the regex")),
        ("b session up", st == "Established", f"peerState={st}"),
        ("b only the default accepted", acc == 1, f"prefixAccepted={acc}"),
    ]


def check_c(first: dict, held: dict, ip: str, lim: dict) -> list[tuple[str, bool, str]]:
    """Design expectation: above maximum-routes the session is torn down and stays down. Recorded either way."""
    s1, s2 = peer_row(first, ip).get("peerState"), peer_row(held, ip).get("peerState")
    rcv = peer_row(first, ip).get("prefixReceived")
    return [("c above maximum-routes: session torn down and held down", s1 != "Established" and s2 != "Established",
             f"design: not Established; observed after breach={s1} (received {rcv}), after hold={s2}; "
             f"sent {lim['extra_c'] + 1} > max {lim['max_routes']}")]


def verdict(rows: list[tuple[str, bool, str]]) -> tuple[list[str], bool]:
    lines = [f"SUMMARY: {'PASS' if ok else 'FAIL'} {name}: {detail}" for name, ok, detail in rows]
    ok = bool(rows) and all(r[1] for r in rows)
    return lines + [f"RESULT: {'PASS' if ok else 'FAIL'}"], ok


# ---------------------------------------------------------------- live run

class Frr:
    """FRR peer changes by docker exec vtysh."""

    def __init__(self, container: str, asn: str, ceos_ip: str):
        self.c, self.asn, self.ceos, self.have = container, asn, ceos_ip, []

    def vtysh(self, cmds: list[str]) -> None:
        args = ["docker", "exec", self.c, "vtysh", "-c", "configure terminal"]
        for c in cmds:
            args += ["-c", c]
        subprocess.run(args, check=True, capture_output=True, text=True, timeout=120)

    def set_extras(self, prefixes: list[str]) -> None:
        drop = [f"no ip route {p} blackhole" for p in self.have if p not in prefixes]
        add = [f"ip route {p} blackhole" for p in prefixes if p not in self.have]
        for i in range(0, len(drop + add), 100):
            self.vtysh((drop + add)[i:i + 100])
        self.have = list(prefixes)

    def shut(self, down: bool) -> None:
        self.vtysh([f"router bgp {self.asn}", f"{'' if down else 'no '}neighbor {self.ceos} shutdown"])


class _Stop(Exception):
    """A precondition failed; the verdict rows already say why."""


def wait_bgp_ready(t, ips: list[str], L: dict, now=time.monotonic, sleep=time.sleep) -> dict:
    """After the push, configuring `router bgp` starts the Bgp agent: until it runs, `show ip bgp summary` answers
    eAPI 1000 'could not run command' (data errors ['BGP inactive'], which the transport does not carry, so any
    code 1000 on this one command counts as not ready). Poll until it answers within bgp_ready_timeout_s, then until
    every ISP peer is Established within established_timeout_s; record the times."""
    from lab.eos_transport import CommandError
    poll, t0 = L["poll_s"], now()
    rec = {"ok": False, "ready_s": None, "established_s": None, "inactive_replies": 0, "detail": "", "summary": None}
    deadline = t0 + L["bgp_ready_timeout_s"]
    while True:
        try:
            s = t.run("c", ["show ip bgp summary"])[0]
            if rec["ready_s"] is None:
                rec["ready_s"] = round(now() - t0, 1)
                deadline = now() + L["established_timeout_s"]
            rec["summary"] = s
            states = {ip: peer_row(s, ip).get("peerState") for ip in ips}
            if all(v == "Established" for v in states.values()):
                rec.update(ok=True, established_s=round(now() - t0, 1), detail=f"peers {states}")
                return rec
            rec["detail"] = f"BGP ready after {rec['ready_s']} s; peers not Established within " \
                            f"{L['established_timeout_s']} s: {states}"
        except CommandError as e:
            if e.code != 1000:
                raise
            rec["inactive_replies"] += 1
            rec["detail"] = f"show ip bgp summary still failing after {L['bgp_ready_timeout_s']} s: {e}"
        if now() > deadline:
            return rec
        sleep(poll)


def diag_commands(ips: list[str], intf: str) -> list[str]:
    return ([f"show interfaces {intf}", "show ip interface brief", "show arp", "show ip route"]
            + [f"ping {ip} repeat 2 timeout 1" for ip in ips] + [f"show ip bgp neighbors {ip}" for ip in ips])


def diagnose(t, ips: list[str], intf: str) -> dict:
    """Data-path dump when the ISP peers stay down, one command per call so one error does not hide the rest."""
    from lab.eos_transport import TransportError
    out = {}
    for c in diag_commands(ips, intf):
        try:
            out[c] = t.run("c", [c], "text")[0]["output"]
        except TransportError as e:
            out[c] = f"ERROR {type(e).__name__}: {e}"
    return out


def diag_summary(d: dict, ips: list[str], intf: str) -> list[str]:
    from lab.eos_transport import parse_ping_summary
    lines = []
    it = d.get(f"show interfaces {intf}", "")
    st = re.search(r"^\S+ is .*$", it, re.M)
    mac = re.search(r"address is (\S+)", it)
    lines.append(f"{intf}: {st.group(0) if st else it[:80]}; mac {mac.group(1) if mac else '?'}")
    arp = d.get("show arp", "")
    for ip in ips:
        m = re.search(rf"^{re.escape(ip)}\s+\S+\s+(\S+)", arp, re.M)
        lines.append(f"arp {ip}: {m.group(1) if m else 'none'}")
        p = d.get(f"ping {ip} repeat 2 timeout 1", "")
        pr = None if p.startswith("ERROR ") else parse_ping_summary(p)
        lines.append(f"ping {ip}: " + (f"{pr[1]}/{pr[0]}" if pr else ("ERROR" if p.startswith("ERROR ") else p[:80])))
        b = d.get(f"show ip bgp neighbors {ip}", "")
        keep = [x.strip() for x in b.splitlines() if re.search(r"BGP state is|(?i:last .*(error|notification)|reset)", x)]
        lines.append(f"bgp {ip}: " + ("; ".join(keep[:3]) if keep else b[:80].replace("\n", " ")))
    return [f"SUMMARY: diag {ln[:200]}" for ln in lines]


def wait(read, cond, settle: float, poll: float):
    end, last = time.monotonic() + settle, None
    while True:
        last = read()
        if cond(last) or time.monotonic() > end:
            return last
        time.sleep(poll)


def run(lab: dict, out: Path, ceos: str) -> int:
    from lab.eos_transport import EapiTransport, TransportError
    plan = json.loads((out / "plan.json").read_text())
    lim, L = plan["limits"], lab["lab"]
    isp1, isp2 = (p["lab_ip"] for p in plan["peers"][:2])
    f1 = Frr(plan["peers"][0]["container"], plan["peers"][0]["remote_as"], L["ceos_data_ip"])
    t = EapiTransport({"c": ceos}, os.environ["EOS_USERNAME"], os.environ["EOS_PASSWORD"], verify_tls=False,
                      timeout=60, raw_dir=out / "raw")
    rec: dict = {"limits": lim}
    settle, poll = L["settle_s"], L["poll_s"]

    def summ():
        return t.run("c", ["show ip bgp summary"])[0]

    def rte():
        return t.run("c", [f"show ip route {DEFAULT}"])[0]

    def log():
        return t.run("c", ["show logging"], "text")[0]["output"].splitlines()

    try:
        cfg = (out / "ceos-isp.cfg").read_text().splitlines()
        t.run("c", ["configure", *cfg, "end"])
    except TransportError as e:
        print(f"SUMMARY: FAIL rendered ISP config rejected by EOS: {e}")
        print("RESULT: FAIL")
        return 1
    pool = L["extra_prefix_pool"]
    rows: list = []
    try:
        ready = wait_bgp_ready(t, [isp1, isp2], L)
        rec["bgp_ready"] = {k: v for k, v in ready.items() if k != "ok"}
        print(f"SUMMARY: bgp ready after {ready['ready_s']} s ({ready['inactive_replies']} inactive replies), "
              f"ISP peers Established after {ready['established_s']} s")
        if not ready["ok"]:
            rows.append(("BGP running and ISP peers Established", False, ready["detail"]))
            rec["diag"] = diagnose(t, [isp1, isp2], L["ceos_data_interface"])
            print("\n".join(diag_summary(rec["diag"], [isp1, isp2], L["ceos_data_interface"])))
            raise _Stop
        log0 = log()
        f1.set_extras(extra_prefixes(pool, lim["extra_a"]))
        s = wait(summ, lambda x: peer_row(x, isp1).get("prefixReceived") == lim["extra_a"] + 1
                 and peer_row(x, isp2).get("peerState") == "Established", settle, poll)
        r = wait(rte, lambda x: default_nexthops(x) == [isp1], settle, poll)
        loga = [ln for ln in log() if ln not in set(log0)]
        base_hits = warning_lines(loga, isp1, L["warning_log_regex"])
        rec["a"] = {"summary": s, "route": r}
        rows += check_a(s, r, isp1, lim)

        f1.shut(True)
        rd = wait(rte, lambda x: default_nexthops(x) == [isp2], settle, poll)
        f1.shut(False)
        wait(summ, lambda x: peer_row(x, isp1).get("peerState") == "Established", settle, poll)
        rb = wait(rte, lambda x: default_nexthops(x) == [isp1], settle, poll)
        rec["d"] = {"route_isp1_down": rd, "route_isp1_back": rb}
        rows += check_d(rd, rb, isp1, isp2)

        logb0 = set(log())
        f1.set_extras(extra_prefixes(pool, lim["extra_b"]))
        s = wait(summ, lambda x: peer_row(x, isp1).get("prefixReceived") == lim["extra_b"] + 1, settle, poll)
        time.sleep(poll)
        newb = [ln for ln in log() if ln not in logb0]
        rec["b"] = {"summary": s, "new_log": newb}
        rows += check_b(s, newb, isp1, lim, L["warning_log_regex"], base_hits)

        logc0 = set(log())
        f1.set_extras(extra_prefixes(pool, lim["extra_c"]))
        s1 = wait(summ, lambda x: peer_row(x, isp1).get("peerState") != "Established", settle, poll)
        time.sleep(L["hold_s"])
        s2 = summ()
        nb = t.run("c", [f"show ip bgp neighbors {isp1}"], "text")[0]["output"]
        reason = [ln.strip() for ln in nb.splitlines() if re.search(r"(?i)reset|maximum|idle|limit", ln)][:6]
        newc = [ln for ln in log() if ln not in logc0]
        rec["c"] = {"summary_after_breach": s1, "summary_after_hold": s2, "neighbor_lines": reason, "new_log": newc}
        rows += check_c(s1, s2, isp1, lim)
        for ln in reason:
            print(f"SUMMARY: c record neighbor: {ln[:160]}")
        for ln in newc[:4]:
            print(f"SUMMARY: c record log: {ln[:160]}")
    except _Stop:
        pass
    except (TransportError, subprocess.SubprocessError) as e:
        rows.append(("run completed", False, f"{type(e).__name__}: {str(e)[:200]}"))
    (out / "phases.json").write_text(json.dumps(rec, indent=1))
    lines, ok = verdict(rows)
    print("\n".join(lines))
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=["build", "run"])
    ap.add_argument("--lab", type=Path, default=ROOT / "lab/checks/isp_limits_lab.yml")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--ceos")
    a = ap.parse_args(argv)
    lab = load_lab(a.lab)
    if a.action == "build":
        plan = build(lab, a.out)
        print(f"SUMMARY: built for {[p['router'] for p in plan['peers']]} limits {plan['limits']}")
        return 0
    if not a.ceos:
        ap.error("run needs --ceos")
    return run(lab, a.out, a.ceos)


if __name__ == "__main__":
    sys.exit(main())
