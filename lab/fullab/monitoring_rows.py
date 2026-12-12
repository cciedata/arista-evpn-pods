"""MON-1..5 on the running lab: the monitoring stack (role monitoring_stack, live targets) against the lab cEOS.

  python3 -m lab.fullab.monitoring_rows <1..5> --design design.json --rendered DIR --topology T --configs-dir R --out OUT

  1  gNMI: up{job=<rendered gNMIc scrape job>} == 1 and every lab cEOS has gNMI series (distinct `source` of the
     interface oper-status metric = the lab cEOS set).
  2  blackbox: probe_success == 1 for every lab cEOS and every rendered probe module.
  3  healthy lab: after the longest `for:` of monitoring_alerts, no alert firing except bgp_session_down for a peer
     that is on no lab node (RECORD, listed; the peer is not in the lab). The firing set is the baseline of 4 and 5.
  4  one border EVPN overlay neighbor shut (lab-only line): bgp_session_down newly fires for that device and peer
     (and the peer's side) only; after the unshut it clears.
  5  one cEOS docker stop: probe_failed newly fires for that device only; after the restore (lab.fullab.failover
     restore_node: docker start, its containerlab links, lab flags, its sessions Established) it clears.
  6  EVPN route counts per route type (monitoring.evpn): a series per route type of monitoring_evpn_counts for every lab
     cEOS whose render runs a BGP EVPN overlay (evpn job), and the evpn-marked probe targets are exactly those devices;
     on one sampled device per lab `monitoring.evpn_samples` regex, CLI JSON counts (docker exec Cli,
     keys of count_key), then a direct exporter scrape, then the CLI again: exporter == CLI for evpn_exact_types and
     both CLI reads equal (idle lab), within evpn_tolerance for the other types; the rendered EVPN panel present in
     every rendered dashboard in Grafana (API, admin password from GRAFANA_ADMIN_PASSWORD) with the rendered queries.
Every value comes from the design (design.json: monitoring.design.parse_design of the Infrahub reply), the rendered
files and the renders; bringup_lab.yml `monitoring` holds the lab waits. Prometheus is read inside its container
(docker exec ... wget, as the role's own post-checks). Output: SUMMARY lines, RESULT: PASS|FAIL; exit 0 only on PASS.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import re
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from lab.checks.intent import parse_config  # noqa: E402
from lab.fullab import bringup as U  # noqa: E402
from lab.fullab.border_checks import lab_addresses  # noqa: E402
from monitoring import evpn  # noqa: E402
from monitoring.design import seconds  # noqa: E402
from monitoring.metrics import SOURCE, metrics  # noqa: E402
from monitoring.probes import TARGETS_FILE, success_selector  # noqa: E402
from monitoring.rules import ALERTS  # noqa: E402
from monitoring.targets import TargetsError  # noqa: E402


# ---------------------------------------------------------------- Prometheus replies (pure)

def vector(reply: dict) -> list[tuple[dict, str]]:
    if (reply or {}).get("status") != "success":
        raise ValueError(f"Prometheus query failed: {str(reply)[:200]}")
    return [(r["metric"], r["value"][1]) for r in reply["data"]["result"]]


def peer_label(d: dict) -> str:
    """The bgp_session_state label that carries the neighbor address (the label whose name says address/neighbor)."""
    labels = metrics(d)["bgp_session_state"]["labels"]
    hit = [x for x in labels if re.search(r"(?i)neighbor|peer|address", x)]
    if len(hit) != 1:
        raise ValueError(f"no single neighbor-address label in bgp_session_state labels {labels}")
    return hit[0]


def alert_keys(d: dict) -> dict[str, str]:
    """{alert: the label that tells two alerts of one device apart}: the neighbor address for bgp_session_down, the
    probe instance for probe_failed, the interface for the interface alerts (from monitoring.metrics)."""
    from monitoring.metrics import interface_label
    iface = interface_label(metrics(d))
    return {"bgp_session_down": peer_label(d), "probe_failed": "instance", "fabric_link_down": iface,
            "interface_errors": iface, "scrape_down": "instance", "telemetry_stale": SOURCE}


def firing(reply: dict, keys: dict[str, str]) -> set[tuple[str, str, str]]:
    """{(alertname, source, key)} of firing ALERTS (key per alert_keys)."""
    return {(m["alertname"], m.get(SOURCE, ""), m.get(keys.get(m["alertname"], ""), ""))
            for m, v in vector(reply) if m.get("alertstate") == "firing" and v == "1"}


def mon1(up: dict, sources: dict, lab: set[str]) -> tuple[bool, str]:
    u = [v for _, v in vector(up)]
    s = {m.get(SOURCE) for m, _ in vector(sources)}
    ok = u == ["1"] and s == lab
    return ok, f"gNMIc scrape up {u}; devices with gNMI series {len(s & lab)}/{len(lab)}; missing {sorted(lab - s)[:8]}"


def mon2(reply: dict, lab: set[str], modules: list[str]) -> tuple[bool, str]:
    got = {(m.get(SOURCE), m.get("module")): v for m, v in vector(reply)}
    bad = sorted(f"{s}/{mo}={got.get((s, mo), 'absent')}" for s in lab for mo in modules if got.get((s, mo)) != "1")
    return not bad, f"probe_success==1 {len(lab) * len(modules) - len(bad)}/{len(lab) * len(modules)}; bad {bad[:8]}"


def absent_peer(alert: tuple[str, str, str], addrs: dict[str, str]) -> bool:
    """bgp_session_down whose neighbor address is on no lab node: the peer is not in the lab."""
    name, _src, key = alert
    if name != "bgp_session_down":
        return False
    try:
        return str(ipaddress.ip_address(key.split("%")[0])) not in addrs
    except ValueError:
        return False


def mon3(fire: set, addrs: dict[str, str]) -> tuple[bool, str, set]:
    rec = {a for a in fire if absent_peer(a, addrs)}
    bad = sorted(fire - rec)
    return not bad, f"firing {len(fire)}: {len(rec)} RECORD (peer not in the lab), unexpected {bad[:6]}", fire


def mon_new(fire: set, base: set, alert: str, allowed: set[tuple[str, str]]) -> tuple[bool, str]:
    """New firing `alert` alerts (not in the baseline): at least one, and each (source, key) in allowed; a key of ''
    in allowed admits any key of that source."""
    new = {a for a in fire - base if a[0] == alert}
    ok_one = lambda a: (a[1], a[2]) in allowed or (a[1], "") in allowed  # noqa: E731
    bad = sorted(a for a in new if not ok_one(a))
    return bool(new) and not bad, f"new {alert} {sorted(new)[:4]}; outside the expected {bad[:4]}"


def overlay_pick(configs: dict[str, str], topo: dict, lab: dict) -> tuple[str, str, str, str, str]:
    """(device, asn, peer ip, peer device, device's own overlay source address): the first border device (name order)
    with an EVPN overlay neighbor on a lab node."""
    rx = re.compile(lab["monitoring"]["border_pod_regex"])
    ceos = sorted(n["name"] for n in topo["nodes"] if n["kind"] == U.CEOS)
    addrs = lab_addresses({d: configs[d] for d in ceos})
    for dev in (d for d in ceos if rx.search(d)):
        f = parse_config(configs[dev])
        for ip, _asn in f["overlay"]:
            if ip in addrs and addrs[ip] != dev:
                peer = addrs[ip]
                back = [p for p, _ in parse_config(configs[peer])["overlay"] if addrs.get(p) == dev]
                if len(back) == 1:
                    return dev, f["asn"], ip, peer, back[0]
    raise ValueError("no border device with an EVPN overlay neighbor on a lab node")


# ---------------------------------------------------------------- MON-6 EVPN route counts (pure)

def exposition_counts(text: str, metric: str, type_label: str) -> dict[str, int]:
    """{route type: value} of one exporter reply (Prometheus text format)."""
    rx = re.compile(rf'^{re.escape(metric)}\{{{re.escape(type_label)}="([^"]+)"\}} (\d+)$', re.M)
    return {t: int(v) for t, v in rx.findall(text)}


def cli_counts(docs: list[dict], d: dict) -> dict[str, int]:
    """{route type: keys of count_key} of the CLI JSON results, in route_types order."""
    e = d["monitoring_evpn_counts"]
    out = {}
    for t, doc in zip(e["route_types"], docs):
        v = (doc or {}).get(e["count_key"])
        if not isinstance(v, dict):
            raise ValueError(f"{t}: CLI result has no {e['count_key']!r}")
        out[t] = len(v)
    return out


def mon6_series(reply: dict, lab: set[str], types: list[str], type_label: str) -> tuple[bool, list[str]]:
    """Every (lab cEOS, route type) has a series; returns the missing pairs."""
    got = {(m.get(SOURCE), m.get(type_label)) for m, _ in vector(reply)}
    miss = sorted(f"{s}/{t}" for s in lab for t in types if (s, t) not in got)
    return not miss, miss


def mon6_compare(cli1: dict, exp: dict, cli2: dict, exact: list[str], tol: int) -> list[str]:
    """Differences that fail the row: a route type missing from the exporter, an exact type that differs from the CLI
    or that changed between the two CLI reads, another type outside the tolerance of both CLI reads."""
    bad = []
    for t in cli1:
        if t not in exp:
            bad.append(f"{t}: no exporter value")
        elif t in exact:
            if not (cli1[t] == exp[t] == cli2.get(t)):
                bad.append(f"{t}: cli {cli1[t]} exporter {exp[t]} cli-after {cli2.get(t)}")
        elif min(abs(exp[t] - cli1[t]), abs(exp[t] - cli2.get(t, cli1[t]))) > tol:
            bad.append(f"{t}: cli {cli1[t]} exporter {exp[t]} cli-after {cli2.get(t)} (tolerance {tol})")
    return bad


def evpn_samples(ceos: set[str], regexes: list[str]) -> list[str]:
    out = []
    for rx in regexes:
        hit = sorted(n for n in ceos if re.search(rx, n))
        if not hit:
            raise ValueError(f"no lab cEOS matches evpn sample regex {rx!r}")
        out.append(hit[0])
    return out


def panel_problems(dashboards: dict[str, dict], d: dict) -> list[str]:
    """{uid: Grafana /api/dashboards/uid reply}: each rendered dashboard holds the rendered EVPN panel and queries."""
    from monitoring.dashboards import dashboards as rendered
    title = d["monitoring_evpn_counts"]["panel_title"]
    bad = []
    for uid, want in rendered(d).items():
        wp = [p for p in want["panels"] if p["title"] == title]
        got = (dashboards.get(uid) or {}).get("dashboard") or {}
        gp = [p for p in got.get("panels", []) if p.get("title") == title]
        if len(wp) != 1 or len(gp) != 1:
            bad.append(f"{uid}: EVPN panel rendered {len(wp)}, in Grafana {len(gp)}")
        elif [t["expr"] for t in gp[0].get("targets", [])] != [t["expr"] for t in wp[0]["targets"]]:
            bad.append(f"{uid}: EVPN panel queries differ from the render")
    return bad


# ---------------------------------------------------------------- live

class Prom:
    def __init__(self, project: str, port: str):
        self.port = port
        p = subprocess.run(["docker", "ps", "-q", "--filter", f"label=com.docker.compose.project={project}",
                            "--filter", "label=com.docker.compose.service=prometheus"], capture_output=True, text=True)
        ids = p.stdout.split()
        if len(ids) != 1:
            raise RuntimeError(f"want one prometheus container of project {project}, found {ids}")
        self.c = ids[0]

    def q(self, query: str) -> dict:
        url = f"http://127.0.0.1:{self.port}/api/v1/query?query={urllib.parse.quote(query)}"
        p = subprocess.run(["docker", "exec", self.c, "wget", "-qO-", url], capture_output=True, text=True, timeout=60)
        if p.returncode != 0:
            raise RuntimeError(f"prometheus query rc {p.returncode}: {p.stderr[:200]}")
        return json.loads(p.stdout)

    def get(self, url: str, header: str = "") -> str:
        """GET from inside the Prometheus container (the stack network); header e.g. 'Authorization: Basic ...'."""
        argv = ["docker", "exec", self.c, "wget", "-qO-"] + (["--header", header] if header else []) + [url]
        p = subprocess.run(argv, capture_output=True, text=True, timeout=120)
        if p.returncode != 0:
            raise RuntimeError(f"GET {url.split('?')[0]} rc {p.returncode}: {p.stderr[:200]}")
        return p.stdout


def wait_for(fn, timeout: float, poll: float, now=time.monotonic, sleep=time.sleep):
    t0 = now()
    while True:
        r = fn()
        if r[0] or now() - t0 >= timeout:
            return r, round(now() - t0, 1)
        sleep(poll)


def mon6_target_problems(sd: list[dict], d: dict, overlay: set[str]) -> list[str]:
    """The probe target entries the evpn job keeps (eAPI module + overlay label) name exactly the overlay devices."""
    e = d["monitoring_evpn_counts"]
    got = {x["labels"][SOURCE] for x in sd if x["labels"].get("__param_module") == e["probe_module"]
           and x["labels"].get(evpn.OVERLAY_LABEL) == evpn.OVERLAY_VALUE}
    return ([f"not an evpn target: {n}" for n in sorted(overlay - got)]
            + [f"evpn target without an EVPN overlay in its render: {n}" for n in sorted(got - overlay)])


def mon6(d: dict, rendered: Path, P: "Prom", topo: dict, lab: dict, M: dict, ceos: set[str],
         configs: dict[str, str]) -> tuple[bool, str]:
    import base64
    import os
    e = d["monitoring_evpn_counts"]
    types = list(e["route_types"])
    sel = evpn.route_selector(d)
    overlay = evpn.overlay_devices(sorted(ceos), configs)  # the lab cEOS whose render runs a BGP EVPN overlay
    (ok_s, miss), _ = wait_for(lambda: mon6_series(P.q(sel), overlay, types, e["type_label"]), M["settle_s"], M["poll_s"])
    prom = yaml.safe_load((rendered / "prometheus.yml").read_text())
    job = next(j for j in prom["scrape_configs"] if j["job_name"] == e["job_name"])
    exporter = next(r["replacement"] for r in job["relabel_configs"] if r.get("target_label") == "__address__")
    sd = yaml.safe_load((rendered / TARGETS_FILE).read_text())  # written next to the rendered configs
    tgt = {x["labels"][SOURCE]: x["targets"][0] for x in sd if x["labels"]["__param_module"] == e["probe_module"]}
    tbad = mon6_target_problems(sd, d, overlay)
    t = U._cli(topo, lab)
    cmp_bad, per = [], []
    for n in evpn_samples(overlay, M["evpn_samples"]):
        c1 = cli_counts(t.run(n, list(e["route_types"].values())), d)
        url = f"http://{exporter}{e['path']}?target={urllib.parse.quote(tgt[n])}"
        x = exposition_counts(P.get(url), e["metric"], e["type_label"])
        c2 = cli_counts(t.run(n, list(e["route_types"].values())), d)
        b = mon6_compare(c1, x, c2, M["evpn_exact_types"], M["evpn_tolerance"])
        cmp_bad += [f"{n} {y}" for y in b]
        per.append(f"{n} " + ",".join(f"{k}={x.get(k)}" for k in types))
    g = d["grafana_listen_port"]
    hdr = "Authorization: Basic " + base64.b64encode(
        f"{d['grafana_admin_user']}:{os.environ['GRAFANA_ADMIN_PASSWORD']}".encode()).decode()
    from monitoring.dashboards import dashboards as rendered_dash
    got: dict = {}

    def grafana():  # the file provider rescans its folder: wait until it holds the rendered panels
        got.clear()
        for uid in rendered_dash(d):
            try:
                got[uid] = json.loads(P.get(f"http://grafana:{g}/api/dashboards/uid/{uid}", hdr))
            except (RuntimeError, ValueError):  # not provisioned yet (404) or not JSON: absent, retried
                pass
        p = panel_problems(got, d)
        return not p, p
    (_, pan), _ = wait_for(grafana, M["settle_s"], M["poll_s"])
    ok = ok_s and not cmp_bad and not pan and not tbad
    return ok, (f"evpn devices {len(overlay)}/{len(ceos)} cEOS, target problems {tbad[:4]}; "
                f"series {len(overlay) * len(types) - len(miss)}/{len(overlay) * len(types)} (missing {miss[:6]}); "
                f"samples {'; '.join(per)}; differences {cmp_bad[:4]}; panels {len(got) - len({p.split(':')[0] for p in pan})}"
                f"/{len(got)} {pan[:3]}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("row", type=int, choices=[1, 2, 3, 4, 5, 6])
    for k in ("--design", "--rendered", "--topology", "--configs-dir", "--out"):
        ap.add_argument(k, type=Path, required=True)
    ap.add_argument("--lab", type=Path, default=U.LAB)
    a = ap.parse_args(argv)
    lab = U.load_lab(a.lab)
    M = lab["monitoring"]
    d = json.loads(a.design.read_text())
    topo = json.loads(a.topology.read_text())
    configs = U._configs(a.configs_dir)
    ceos = {n["name"] for n in topo["nodes"] if n["kind"] == U.CEOS}
    addrs = lab_addresses({x: configs[x] for x in ceos})
    a.out.mkdir(parents=True, exist_ok=True)
    base_f = a.out / "alerts_baseline.json"
    try:
        ds = yaml.safe_load((a.rendered / "grafana-datasource.yml").read_text())["datasources"][0]
        P = Prom(M["project"], ds["url"].rsplit(":", 1)[1].split("/")[0])
        keys = alert_keys(d)
        fire = lambda: firing(P.q('ALERTS{alertstate="firing"}'), keys)  # noqa: E731
        fors = {n: seconds(d["monitoring_alerts"][n]["for"]) for n in ALERTS}
        if a.row == 1:
            job = d["prometheus_scrape"]["job_name"]
            m = metrics(d)["if_oper_status"]["name"]
            (ok, msg), s = wait_for(lambda: mon1(P.q(f'up{{job="{job}"}}'), P.q(f"count by ({SOURCE}) ({m})"), ceos),
                                    M["settle_s"], M["poll_s"])
            ev = "gnmi_up.json"
        elif a.row == 2:
            mods = sorted(d["monitoring_probes"]["modules"])
            (ok, msg), s = wait_for(lambda: mon2(P.q(success_selector(d)), ceos, mods), M["settle_s"], M["poll_s"])
            ev = "probe_success.json"
        elif a.row == 6:
            ok, msg = mon6(d, a.rendered, P, topo, lab, M, ceos, {x: configs[x] for x in ceos if x in configs})
            s, ev = 0, "evpn_counts.json"
        elif a.row == 3:
            time.sleep(max(fors.values()))
            ok, msg, f = mon3(fire(), addrs)
            base_f.write_text(json.dumps(sorted(f)))
            s, ev = max(fors.values()), "alerts_healthy.json"
        else:
            base = {tuple(x) for x in json.loads(base_f.read_text())} if base_f.exists() else set()
            if a.row == 4:
                dev, asn, ip, peer, src = overlay_pick(configs, topo, lab)
                t = U._cli(topo, lab)
                t.run(dev, ["configure", f"router bgp {asn}", f"neighbor {ip} shutdown", "end"])
                allowed = {(dev, ip), (peer, src)}
                (ok, msg), s = wait_for(lambda: mon_new(fire(), base, "bgp_session_down", allowed),
                                        fors["bgp_session_down"] + M["settle_s"], M["poll_s"])
                t.run(dev, ["configure", f"router bgp {asn}", f"no neighbor {ip} shutdown", "end"])
                gone = lambda: (not {x for x in fire() - base if x[0] == "bgp_session_down"}, "")  # noqa: E731
                (cleared, _), s2 = wait_for(gone, fors["bgp_session_down"] + M["settle_s"], M["poll_s"])
                msg = f"{dev} neighbor {ip} ({peer}) shut: {msg}; cleared after unshut {cleared} in {s2} s"
                ok, ev = ok and cleared, "alerts_bgp_down.json"
            else:
                dev = sorted(n for n in ceos if re.search(M["stop_role_regex"], n))[-1]
                c = lab["container_prefix"].format(lab_name=topo["lab_name"]) + dev
                subprocess.run(["docker", "stop", c], check=True, capture_output=True, timeout=300)
                (ok, msg), s = wait_for(lambda: mon_new(fire(), base, "probe_failed", {(dev, "")}),
                                        fors["probe_failed"] + M["settle_s"], M["poll_s"])
                # restore = docker start + every containerlab link of the node + lab flags + its sessions
                # Established (lab.fullab.failover restore_node; a bare docker start leaves the links down)
                from lab.fullab.failover import restore_node
                rs = restore_node(topo, configs, dev, a.out / "restore", "node")
                (a.out / f"restore-{dev}.json").write_text(json.dumps(rs, indent=1, default=str))
                gone = lambda: (not {x for x in fire() - base if x[0] == "probe_failed"}, "")  # noqa: E731
                (cleared, _), s2 = wait_for(gone, fors["probe_failed"] + M["settle_s"], M["poll_s"])
                msg = (f"{dev} stopped: {msg}; restore {'ok' if rs.get('ok') else 'FAILED: ' + str(rs.get('error'))[:120]} "
                       f"(veth {rs.get('created')}/{rs.get('links')}, sessions {rs.get('reconverge_s')} s); "
                       f"cleared after the restore {cleared} in {s2} s")
                ok, ev = ok and bool(rs.get("ok")) and cleared, "alerts_probe_failed.json"
    except (RuntimeError, ValueError, KeyError, subprocess.SubprocessError, OSError, TargetsError) as e:
        ok, msg, s, ev = False, f"ERROR {type(e).__name__}: {e}"[:300], 0, f"mon{a.row}_error.json"
    (a.out / ev).write_text(json.dumps({"row": a.row, "ok": ok, "detail": msg, "s": s}, indent=1))
    print(f"SUMMARY: MON-{a.row} {msg} ({s} s)")
    print(f"RESULT: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
