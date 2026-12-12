"""lab failure rows on the cEOS lab: FAIL-1 pod spine stop, FAIL-2 pod spine drain then stop, FAIL-3 super-spine stop.

Flow: host A -> host B of the failure-domain plan (lab/fullab/failure_domain.py: pod A leaf, pod B host, one VRF), measured
by a timed ping (lab/fullab/loss_meter.py). The element a row stops is the one the flow crosses, found live: tcpdump on the
pod A leaf uplinks while the meter runs gives the pod spine (FAIL-1, FAIL-2); tcpdump on that spine's super-spine links
gives the super-spine (FAIL-3). Only an element whose topology role is the row's victim_role is stopped.
  FAIL-1  docker stop of the pod spine; loss <= failover_max_loss_ms; traffic resumed.
  FAIL-2  EOS maintenance (unit System quiesce) on the pod spine; drained = every neighbor of it routes the flow's VTEPs
          with no next hop over a link to it; then docker stop; loss over drain + stop <= drain_max_loss_ms. Not drained
          within drain_timeout_s: no stop, the drain is removed, the row FAILs with that cause.
  FAIL-3  docker stop of the super-spine; loss <= failover_max_loss_ms; cross-pod traffic resumed.
Limits: the design JSON (FabricDesign; failover_lab.yml limit_keys); a missing key fails the row
(no default).
Reported, not judged: BFD multihop detect time of the renders, time from docker start to every fabric session
Established again (reconvergence).
Restore window (every row): loss from docker start to the later of the restore end and the
restarted switch's BGP convergence end <= restore_limit_key (failover_max_loss_ms); the switch's own `show bgp
convergence | json`, polled every convergence_poll_s, RECORDs converged vs timer expired (and when) and the time to all
its sessions Established; RAW lines print each first/changed reply. Missing limit, meter or reading: FAIL.
On-boot maintenance (every row with a stop): the restarted switch boots in on-boot maintenance (rendered
default unit profile), so the restore window is a drained boot. After every session is Established the row reads unit
System (onBootMaintenance true, onBootExitTime RECORDed), ends it with quiesce + no quiesce (onboot_undrain), measures
the loss across that undrain (<= restore_limit_key) and waits for state active; a missing reading, no on-boot after the
restart or no active fails the row and stops the later rows (row_broken).
Restore (every row, also on error): docker start, containerlab tools veth create for every topology link of the element
(docker start does not restore containerlab links), Cli ready, lab flags, every fabric session with a lab peer
Established. A failed restore fails the row; later rows do not run.

  python3 -m lab.fullab.failover plan --configs-dir R --topology T --design D --out OUT
  python3 -m lab.fullab.failover run --out OUT [--only FAIL-1,FAIL-2,FAIL-3]
  python3 -m lab.fullab.failover verdict --out OUT
  python3 -m lab.fullab.failover preproof --container C --design D --out OUT   (on one cEOS container)
Output: SUMMARY: PASS|FAIL|RECORD lines, CAUSE <row>: on a FAIL, RESULT <row>: PASS|FAIL, RESULT: PASS|FAIL; exit 0 on PASS.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lab.checks.intent import norm_iface  # noqa: E402
from lab.clab_topology import clab_interface  # noqa: E402
from lab.fullab import failure_domain as F  # noqa: E402

LAB = Path(__file__).with_name("failover_lab.yml")
ROWS = ("FAIL-1", "FAIL-2", "FAIL-3")
CEOS = "arista_ceos"
CONV_KEY = "bgp_convergence_time"      # FabricDesign attribute the BGP templates render


def load_lab(path: Path = LAB) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


# ---------------------------------------------------------------- plan (pure)

def design_limit(design: dict, key: str) -> int | None:
    """FabricDesign value of `key` as an integer ms, or None when absent / not a number (the row then FAILs)."""
    v = design.get(key) if isinstance(design, dict) else None
    if isinstance(v, dict):          # tolerate the {value: x} attribute shape
        v = v.get("value")
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
        return None
    return int(v)


def bfd_detect_ms(text: str) -> int | None:
    """Multihop BFD detect time of a render: max(interval, min-rx) x multiplier (both ends rendered alike)."""
    m = re.search(r"(?m)^router bfd\n(?:   .*\n)*?   multihop interval (\d+) min-rx (\d+) multiplier (\d+)$", text)
    return max(int(m.group(1)), int(m.group(2))) * int(m.group(3)) if m else None


def node_links(topo: dict, node: str) -> list[dict]:
    """Every topology link of `node`: {iface, eth, peer, peer_iface, peer_eth} (eth = containerlab interface)."""
    nodes = {n["name"]: n for n in topo["nodes"]}
    out = []
    for ln in topo["links"]:
        for me, other in ((ln["a"], ln["b"]), (ln["b"], ln["a"])):
            if me["node"] == node:
                out.append({"iface": norm_iface(me["interface"]) if nodes[node]["kind"] == CEOS else me["interface"],
                            "eth": clab_interface(topo, nodes[node], me["interface"]), "peer": other["node"],
                            "peer_iface": other["interface"],
                            "peer_eth": clab_interface(topo, nodes[other["node"]], other["interface"])})
    return out


def build_plan(configs: dict[str, str], topo: dict, lab: dict, fdlab: dict, design: dict) -> dict:
    fp = F.build_plan(configs, topo, fdlab)
    nodes = {n["name"]: n for n in topo["nodes"]}
    role = {n: (x.get("groups") or {}).get("role") for n, x in nodes.items()}
    ceos = sorted(n for n, x in nodes.items() if x["kind"] == CEOS)
    links = {n: node_links(topo, n) for n in ceos}
    limits = {r: {"key": lab["limit_keys"][r], "ms": design_limit(design, lab["limit_keys"][r])} for r in ROWS}
    # restore window: loss limit and the convergence timer the restarted switch renders
    limits["restore"] = {"key": lab["restore_limit_key"], "ms": design_limit(design, lab["restore_limit_key"])}
    return {
        "lab_name": topo["lab_name"], "container_prefix": fp["container_prefix"], "vrf": fp["vrf"],
        "host_a": fp["host_a"], "host_b": fp["host_b"], "leaf_a": fp["leaf_a"], "udp_port": fp["udp_port"],
        "leaf_a_vtep": fp["leaf_a_vtep"], "vtep_dev": fp["vtep_dev"], "role": role, "ceos": ceos, "links": links,
        "victim_role": dict(lab["victim_role"]), "limits": limits,
        "pod": {n: (x.get("groups") or {}).get("pod") for n, x in nodes.items()},
        "asn": {d: F.leaf_facts(configs[d])["asn"] for d in ceos if d in configs},
        "bfd_detect_ms": {d: bfd_detect_ms(configs[d]) for d in ceos if d in configs},
        "convergence_time_s": design_limit(design, CONV_KEY),
    }


def candidates(plan: dict, node: str, peer_role: str) -> list[dict]:
    """Links of `node` whose peer has `peer_role` (capture points of a locate stage)."""
    return [ln for ln in plan["links"][node] if plan["role"].get(ln["peer"]) == peer_role]


def drain_lines(lab: dict, key: str, plan: dict, victim: str) -> list[str]:
    return [ln.format(asn=plan["asn"][victim]) for ln in lab[key]]


def warm_path(dk, plan: dict, lab: dict, now=time.monotonic, sleep=time.sleep) -> dict:
    """Before the meter: host A pings host B in bursts until one whole burst is answered (path, ARP, MAC and EVPN
    routes warm), at most warm_timeout_s. The meter's baseline-clean rule is unchanged; this only keeps start-up
    effects out of it."""
    a, b, n = plan["host_a"], plan["host_b"], int(lab["warm_pings"])
    t0, tries = now(), 0
    while True:
        tries += 1
        o = dk.sh(a["name"], f"ping -n -c {n} -i {lab['ping_interval_s']} -W 1 {b['ip']} 2>&1; true", check=False)
        m = re.search(r"(\d+) packets transmitted, (\d+) (?:packets )?received", o)
        if m and int(m.group(1)) == n and int(m.group(2)) == n:
            return {"ok": True, "tries": tries, "s": round(now() - t0, 1)}
        if now() - t0 > lab["warm_timeout_s"]:
            return {"ok": False, "tries": tries, "s": round(now() - t0, 1), "last": (m.group(0) if m else o[-120:])}
        sleep(lab["drain_poll_s"] / 5)


def veth_argv(plan: dict, victim: str) -> list[list[str]]:
    """containerlab tools veth create per topology link of the victim (both ends by container name)."""
    p = plan["container_prefix"]
    return [["containerlab", "tools", "veth", "create", "-a", f"{p}{victim}:{ln['eth']}", "-b", f"{p}{ln['peer']}:{ln['peer_eth']}"]
            for ln in plan["links"][victim]]


# ---------------------------------------------------------------- evidence readers (pure)

def locate_hits(pcaps: dict[str, bytes], a_ip: str, b_ip: str, udp_port: int) -> dict[str, int]:
    """{link key: VXLAN frames whose inner packet is an echo request a_ip -> b_ip}."""
    out = {}
    for k, data in pcaps.items():
        n = 0
        for lt, fr in F.read_pcap(data):
            inner = ((F.decode(fr, lt, udp_port) or {}).get("vxlan") or {}).get("inner")
            n += bool(inner and F.echo_requests([inner], a_ip, b_ip))
        out[k] = n
    return out


def pick(hits: dict[str, int], links: list[dict]) -> str | None:
    """The peer of the link with the most hits (None without a hit). Key = node:eth."""
    best = max(links, key=lambda ln: hits.get(ln["eth"], 0), default=None)
    return best["peer"] if best and hits.get(best["eth"], 0) > 0 else None


def lpm(doc: dict, ip: str) -> tuple[str, dict] | None:
    """Longest-prefix match of `ip` in a `show ip route` reply (vrfs.default.routes)."""
    routes = ((doc.get("vrfs") or {}).get("default") or {}).get("routes")
    if not isinstance(routes, dict):
        raise ValueError("reply has no vrfs.default.routes mapping")
    a, best = ipaddress.ip_address(ip), None
    for p, r in routes.items():
        try:
            net = ipaddress.ip_network(p, strict=False)
        except ValueError:
            continue
        if a in net and (best is None or net.prefixlen > best[0].prefixlen):
            best = (net, p, r)
    return (best[1], best[2]) if best else None


def drain_targets(plan: dict, victim: str) -> dict[str, dict]:
    """{flow leaf: {'avoid': [its interfaces whose paths cross the victim], 'vteps': [the flow's far VTEPs]}}.
    Flow leaves: the pod A leaf and every pod B leaf serving host B's subnet. A leaf of the victim's pod avoids its
    links to the victim; a leaf of another pod avoids its links to pod spines that share a super-spine with the victim
    (the only way across to the victim's pod in that plane goes through the victim)."""
    links, role, pod = plan["links"], plan["role"], plan["pod"]
    ss = lambda d: {ln["peer"] for ln in links.get(d, []) if role.get(ln["peer"]) == "super_spine"}  # noqa: E731
    ss_v = ss(victim)
    far = {plan["leaf_a"]: sorted(plan["vtep_dev"])}
    far |= {d: [plan["leaf_a_vtep"]] for d in plan["vtep_dev"].values()}
    out = {}
    for x, vteps in sorted(far.items()):
        avoid = [norm_iface(ln["iface"]) for ln in links.get(x, []) if ln["peer"] == victim or (
            pod.get(x) != pod.get(victim) and role.get(ln["peer"]) == "pod_spine" and ss(ln["peer"]) & ss_v)]
        out[x] = {"avoid": sorted(avoid), "vteps": vteps}
    return out


def drain_state(routes: dict[str, dict], targets: dict[str, dict]) -> tuple[bool, list[str]]:
    """Drained = for every neighbor and flow VTEP: a route with next hops, none over an interface to the victim."""
    bad = []
    for nb, t in sorted(targets.items()):
        doc = routes.get(nb)
        if doc is None:
            bad.append(f"{nb}: no route reply")
            continue
        for v in t["vteps"]:
            hit = lpm(doc, v)
            if not hit:
                bad.append(f"{nb} {v}: no route")
                continue
            vias = {norm_iface(x.get("interface") or "") for x in (hit[1].get("vias") or [])}
            if not vias or vias & set(t["avoid"]):
                bad.append(f"{nb} {v} ({hit[0]}): via {sorted(vias)}")
    return bool(targets) and not bad, bad


# ---------------------------------------------------------------- restore window: BGP convergence (pure)

def conv_status(doc: dict) -> dict:
    """Facts of a `show bgp convergence | json` reply, VRF default (shape recorded on cEOS 4.36.2F:
    vrfs.default.{config.afiSafiWaitForConvergence, status.{convergenceState, convergenceTimer, convergenceTimeout,
    slowPeerTimeout, outstandingEors, outstandingKeepalives, peers.{totalPeers, establishedPeers, pendingPeers,
    disabledPeers}}, peersNotConverged}). A reply without status.convergenceState or the peer counts raises ValueError."""
    v = ((doc or {}).get("vrfs") or {}).get("default") if isinstance(doc, dict) else None
    st = (v or {}).get("status")
    peers = (st or {}).get("peers") if isinstance(st, dict) else None
    if not isinstance(st, dict) or not isinstance(st.get("convergenceState"), str) or not isinstance(peers, dict) \
            or not all(isinstance(peers.get(k), int) for k in ("totalPeers", "establishedPeers")):
        raise ValueError("reply has no vrfs.default.status.convergenceState / peers.{totalPeers,establishedPeers}")
    return {"state": st["convergenceState"], "established": peers["establishedPeers"], "total": peers["totalPeers"],
            "pending": peers.get("pendingPeers"), "disabled": peers.get("disabledPeers"),
            "timer": st.get("convergenceTimer"), "timeout_s": st.get("convergenceTimeout"),
            "slow_peer_s": st.get("slowPeerTimeout"), "outstanding_eors": st.get("outstandingEors"),
            "outstanding_keepalives": st.get("outstandingKeepalives"),
            "af_wait": ((v.get("config") or {}).get("afiSafiWaitForConvergence")),
            "not_converged": v.get("peersNotConverged")}


def conv_kind(state, lab: dict) -> str | None:
    """'converged' / 'timer expired' for a final convergenceState (lab yml convergence_states), else None: any value
    not listed (also a new one) is not converged."""
    cs = lab["convergence_states"]
    return "converged" if state in cs["converged"] else "timer expired" if state in cs["timer_expired"] else None


def conv_final(state, lab: dict) -> bool:
    return conv_kind(state, lab) is not None


def conv_summary(samples: list[dict], lab: dict) -> dict:
    """From the polled samples ({t: s from docker start, state facts | error}): outcome (converged / timer expired /
    not converged (last state X) / no reading), end_s = first final state, all_established_s = first sample with every
    configured peer Established (the switch's own count), state transitions, read errors, last AF wait map."""
    ok = [x for x in samples if "error" not in x]
    out = {"samples": len(ok), "read_errors": len(samples) - len(ok), "transitions": [], "end_s": None,
           "all_established_s": None, "af_wait": None, "last": None}
    if not ok:
        return {**out, "outcome": "no reading"}
    for x in ok:
        if not out["transitions"] or out["transitions"][-1]["state"] != x["state"]:
            out["transitions"].append({"t": x["t"], "state": x["state"], "established": x["established"],
                                       "total": x["total"]})
        if out["all_established_s"] is None and x["total"] and x["established"] == x["total"]:
            out["all_established_s"] = x["t"]
        if out["end_s"] is None and conv_final(x["state"], lab):
            out["end_s"], out["outcome"] = x["t"], conv_kind(x["state"], lab)
    last = ok[-1]
    out["af_wait"], out["last"] = last.get("af_wait"), {k: last.get(k) for k in ("state", "established", "total",
                                                                                   "not_converged")}
    out.setdefault("outcome", f"not converged (last state {last['state']})")
    return out


class ConvergenceWatch:
    """Polls `show bgp convergence | json` on the restarted switch from docker start (read errors while it boots are
    samples too) until a final state, or once restored is set, until bound_s from the start (bound 0 = stop now,
    None = stop at the restore). Keeps the first reply and every reply whose state changed (raw, for the run log)."""

    def __init__(self, read, poll_s: float, lab: dict, now=time.monotonic, sleep=time.sleep):
        self.read, self.poll_s, self.lab, self.now, self.sleep = read, float(poll_s), lab, now, sleep
        self.restored = threading.Event()
        self.bound_s: float | None = None
        self.samples: list[dict] = []
        self.raw: list[dict] = []
        self.thread = None
        self.error: str | None = None

    def run(self, bound_s: float | None = None) -> dict:
        try:
            self._run(bound_s)
        except Exception as e:  # noqa: BLE001 - e.g. a missing lab key: a CAUSE in the result, never a dead thread
            self.error = f"poller stopped: {type(e).__name__}: {e}"[:300]
        return self.result()

    def _run(self, bound_s: float | None) -> None:
        if bound_s is not None or self.bound_s is None:
            self.bound_s = bound_s
        t0, last = self.now(), object()
        while True:
            t = round(self.now() - t0, 1)
            try:
                doc = self.read()
            except Exception as e:  # noqa: BLE001 - a switch still booting is a sample, never a crash
                self.samples.append({"t": t, "error": f"{type(e).__name__}: {e}"[:200]})
                doc = None
            if doc is not None:
                try:
                    s = conv_status(doc)
                    self.samples.append({"t": t, **s})
                    if s["state"] != last:
                        self.raw.append({"t": t, "state": s["state"], "reply": doc})
                    last = s["state"]
                    if conv_final(s["state"], self.lab):
                        break
                except ValueError as e:
                    self.samples.append({"t": t, "error": f"shape: {e}"})
                    if last != "shape":
                        self.raw.append({"t": t, "state": None, "reply": doc})
                    last = "shape"
            if self.restored.is_set() and (self.bound_s is None or self.now() - t0 >= self.bound_s):
                break
            self.sleep(self.poll_s)

    def result(self) -> dict:
        out = {"cmd": self.lab.get("convergence_cmd"), "raw": self.raw}
        try:
            out["summary"] = conv_summary(self.samples, self.lab) if self.error is None else None
        except Exception as e:  # noqa: BLE001 - same: report, do not crash the row's finally
            self.error = f"summary: {type(e).__name__}: {e}"[:300]
        if self.error:
            out["summary"] = {**conv_summary([], {}), "read_errors": len(self.samples)}
            out["error"] = self.error
        return out

    def start(self, bound_s: float | None) -> None:
        self.bound_s = bound_s
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def finish(self, ok: bool, timeout: float) -> dict:
        """The restore ended: keep polling to the bound when it succeeded, stop at once when it failed."""
        if not ok:
            self.bound_s = 0
        self.restored.set()
        if self.thread:
            self.thread.join(timeout=timeout)
        return self.result()


def raw_lines(rid: str, victim: str, rec: dict) -> list[str]:
    """Run-log lines with every kept `show bgp convergence` reply verbatim (JSON) and the final text form, so the lab
    run records the shape of the states not yet seen."""
    cmd = rec.get("cmd") or load_lab()["convergence_cmd"]
    out = [f"RAW {rid} {victim} {cmd} | json at {r['t']} s: {json.dumps(r['reply'])}" for r in rec.get("raw") or []]
    if rec.get("text"):
        out.append(f"RAW {rid} {victim} {cmd} (text): " + " / ".join(x.strip() for x in rec["text"].splitlines()
                                                                         if x.strip()))
    return out


def restore_window_rows(rid: str, plan: dict, v, rs: dict) -> list:
    """Restore window: loss <= the restore limit (fail closed on a missing limit, meter or
    convergence reading); the restarted switch's BGP convergence outcome and time to all sessions Established RECORDed."""
    lim = (plan.get("limits") or {}).get("restore") or {"key": "restore_limit_key", "ms": None}
    ct = plan.get("convergence_time_s")
    rows = [row(f"{rid} restore loss limit {lim['key']} in the design JSON", lim["ms"] is not None,
                f"{lim['ms']} ms" if lim["ms"] is not None else f"design JSON has no {lim['key']}: no default"),
            row(f"{rid} {CONV_KEY} in the design JSON", ct is not None,
                f"{ct} s" if ct is not None else f"design JSON has no {CONV_KEY}: no default")]
    m = rs.get("meter") or {}
    if lim["ms"] is not None:
        good = bool(m.get("ok")) and isinstance(m.get("loss_ms"), int)
        rows.append(row(f"{rid} loss during the restore <= {lim['key']} ({lim['ms']} ms)",
                        good and m["loss_ms"] <= lim["ms"],
                        f"{m.get('loss_ms')} ms ({m.get('missing')} of {m.get('transmitted')} pings), longest reply gap "
                        f"{m.get('longest_gap_ms')} ms" if good else f"no restore meter result ({m.get('why')})"))
    cv = rs.get("convergence") or {}
    sm = cv.get("summary") or {}
    rows.append(row(f"{rid} BGP convergence read from the restarted switch", sm.get("samples", 0) > 0 and not cv.get("error"),
                    f"{sm.get('samples', 0)} readings, {sm.get('read_errors', 0)} read errors"
                    + (f"; {cv['error']}" if cv.get("error") else "")))
    end = f"{sm.get('outcome')} at {sm.get('end_s')} s" if sm.get("end_s") is not None else sm.get("outcome")
    rows.append(row(f"{rid} BGP convergence on the restarted {plan['role'].get(v)} {v}", None,
                    f"{end} from docker start ({CONV_KEY} {ct} s); all sessions Established at "
                    f"{sm.get('all_established_s')} s; states {[(x['t'], x['state']) for x in sm.get('transitions', [])]}"
                    f"; AF wait {sm.get('af_wait')}; last {sm.get('last')}; loss during the restore "
                    f"{m.get('loss_ms')} ms"))
    return rows



def _drain_filters():
    """The drain role's parser (one on-boot parser for the playbook and the lab rows)."""
    import importlib.util
    path = ROOT / "ansible" / "roles" / "eos_drain" / "filter_plugins" / "eos_drain.py"
    spec = importlib.util.spec_from_file_location("eos_drain_filters_for_failover", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def onboot_undrain(run, lab: dict, meter, summarize, now=time.monotonic, sleep=time.sleep) -> dict:
    """End the restarted victim's on-boot maintenance. run(cmds, fmt) runs on the victim. Reads unit
    System (must be on-boot: fail closed otherwise), starts the meter, pushes quiesce + no quiesce under unit System
    (plain configure), polls until onBootMaintenance false and state active (<= onboot_end_timeout_s), lets routes settle
    onboot_settle_s, stops the meter. {ok, before, after, active_s, meter, error}."""
    D = _drain_filters()
    rec: dict = {"ok": False}

    def read():
        return D.onboot_info(run([lab["onboot_cmd"]], "json")[0])
    try:
        rec["before"] = read()
    except Exception as e:  # noqa: BLE001 - any transport error is a missing reading
        rec["error"] = f"on-boot state unreadable: {type(e).__name__}: {e}"[:300]
        return rec
    if rec["before"]["state"] != "onboot":
        rec["error"] = f"unit System not in on-boot maintenance after the restart: {rec['before']['state']}"
        return rec
    meter.start()
    t0 = now()
    try:
        run(["configure", *D.onboot_end_lines("end"), "end"], "json")
        while True:
            rec["after"] = read()
            if rec["after"]["state"] == "off" and rec["after"]["unit_state"] == "active":
                rec["active_s"] = round(now() - t0, 1)
                break
            if now() - t0 > lab["onboot_end_timeout_s"]:
                rec["error"] = (f"unit System not active {lab['onboot_end_timeout_s']} s after quiesce + no quiesce: "
                                f"{rec['after']}")
                break
            sleep(lab["onboot_poll_s"])
        if "error" not in rec:
            sleep(lab["onboot_settle_s"])
    except Exception as e:  # noqa: BLE001 - fail closed on any push/read error
        rec["error"] = f"on-boot end failed: {type(e).__name__}: {e}"[:300]
    finally:
        rec["meter"] = summarize(meter.stop(), None, lab["resume_s"])
    rec["ok"] = "error" not in rec
    return rec


def onboot_rows(rid: str, plan: dict, rs: dict) -> list:
    """On-boot rows: on-boot after the restart, ended to active, loss across the undrain <= the restore
    limit (fail closed on a missing record or meter); RECORD onBootExitTime and both windows."""
    lim = (plan.get("limits") or {}).get("restore") or {"key": "restore_limit_key", "ms": None}
    ob = rs.get("onboot")
    if not isinstance(ob, dict):
        return [row(f"{rid} on-boot maintenance after the restart", False, "no on-boot reading (not run)")]
    b, a, m = ob.get("before") or {}, ob.get("after") or {}, ob.get("meter") or {}
    rows = [row(f"{rid} on-boot maintenance after the restart", b.get("state") == "onboot",
                f"state {b.get('state')}, unit {b.get('unit_state')}, profile {b.get('profile')}, exit {b.get('exit_utc')}"
                + (f"; {ob['error']}" if ob.get("error") and b.get("state") != "onboot" else ""))]
    if b.get("state") != "onboot":
        return rows
    rows.append(row(f"{rid} on-boot ended by quiesce + no quiesce (state active)", bool(ob.get("ok")),
                    f"active after {ob.get('active_s')} s; after {a}" + (f"; {ob['error']}" if ob.get("error") else "")))
    if lim["ms"] is not None:
        good = bool(m.get("ok")) and isinstance(m.get("loss_ms"), int)
        rows.append(row(f"{rid} loss across the on-boot undrain <= {lim['key']} ({lim['ms']} ms)",
                        good and m["loss_ms"] <= lim["ms"],
                        f"{m.get('loss_ms')} ms ({m.get('missing')} of {m.get('transmitted')} pings), longest reply gap "
                        f"{m.get('longest_gap_ms')} ms" if good else f"no undrain meter result ({m.get('why')})"))
    rows.append(row(f"{rid} on-boot windows", None,
                    f"onBootExitTime {b.get('exit_utc')} ({b.get('exit_time')}); restore window loss "
                    f"{(rs.get('meter') or {}).get('loss_ms')} ms (docker start -> all Established "
                    f"{rs.get('reconverge_s')} s, switch on-boot drained); undrain {m.get('loss_ms')} ms "
                    f"(quiesce + no quiesce -> active {ob.get('active_s')} s)"))
    return rows


def row_broken(ev: dict) -> bool:
    """A stopped row leaves the fabric unfit for the next row unless the restore passed and the victim's on-boot
    maintenance was ended to active."""
    if ev.get("stopped") is None:
        return False
    rs = ev.get("restore") or {}
    return not (rs.get("ok") and (rs.get("onboot") or {}).get("ok"))


# ---------------------------------------------------------------- verdict (pure)

def row(name, ok, detail):
    return F.row(name, ok, detail)


def row_rows(rid: str, plan: dict, ev: dict) -> list:
    lim = plan["limits"][rid]
    rows = [row(f"{rid} loss limit {lim['key']} in the design JSON", lim["ms"] is not None,
                f"{lim['ms']} ms" if lim["ms"] is not None
                else f"design JSON has no {lim['key']}: no default")]
    if ev.get("skipped"):
        return rows + [row(f"{rid} run", False, ev["skipped"])]
    pre = ev.get("pre") or {}
    rows.append(row(f"{rid} fabric Established before the row", bool(pre.get("ok")),
                    f"after {pre.get('s')} s; not Established {pre.get('bad', [])[:5]}"))
    w = ev.get("warm")
    rows.append(row(f"{rid} path host A -> host B warm before the meter", bool(w and w.get("ok")),
                    f"{w}" if w else "warm-up not run"))
    if not (w and w.get("ok")):
        return rows
    v = ev.get("victim")
    want = plan["victim_role"][rid]
    rows.append(row(f"{rid} flow crosses the stopped element ({want})", bool(v) and plan["role"].get(v) == want,
                    f"victim {v} (role {plan['role'].get(v)}); hits {ev.get('locate')}"))
    if rid == "FAIL-2":
        d = ev.get("drain") or {}
        rows.append(row(f"{rid} drained before the stop (maintenance unit System quiesce)", bool(d.get("ok")),
                        f"after {d.get('s')} s; still via the victim {d.get('bad', [])[:4]}"
                        + (f"; config error {d['error']}" if d.get("error") else "")))
        if "left" in d:
            rows.append(row(f"{rid} no drain line left on the victim", not d["left"], f"left {d['left']}"))
    m = ev.get("meter") or {}
    if m:
        rows.append(row(f"{rid} meter baseline clean", m.get("ok") and m.get("baseline_received", 0) > 0
                        and m.get("baseline_missing") == 0,
                        f"received {m.get('baseline_received')}, missing {m.get('baseline_missing')} before the event"
                        + ("" if m.get("ok") else f"; {m.get('why')}")))
        if lim["ms"] is not None:
            rows.append(row(f"{rid} measured loss <= {lim['ms']} ms", m.get("ok") and m["loss_ms"] <= lim["ms"],
                            f"{m.get('loss_ms')} ms ({m.get('missing')} of {m.get('transmitted')} pings at "
                            f"{m.get('interval_ms')} ms), longest reply gap {m.get('longest_gap_ms')} ms"))
        rows.append(row(f"{rid} {'cross-pod ' if rid == 'FAIL-3' else ''}traffic resumed after the stop",
                        bool(m.get("resumed")), f"unanswered at the end {m.get('unanswered_at_end')}"))
    elif ev.get("victim") and (rid != "FAIL-2" or (ev.get("drain") or {}).get("ok")):
        rows.append(row(f"{rid} measured loss", False, "no meter result"))
    st = ev.get("stopped")
    if st is not None:
        rs = ev.get("restore") or {}
        rows.append(row(f"{rid} restore: every fabric session Established again", bool(rs.get("ok")),
                        f"reconvergence {rs.get('reconverge_s')} s from docker start; "
                        + (rs.get("error") or f"not Established {rs.get('bad', [])[:5]}")))
        rows.append(row(f"{rid} reconvergence and restore loss", None,
                        f"docker start -> all sessions Established {rs.get('reconverge_s')} s; loss while it comes back "
                        f"{(rs.get('meter') or {}).get('loss_ms')} ms; BFD multihop detect "
                        f"{plan['bfd_detect_ms'].get(v)} ms (render)"))
        rows += restore_window_rows(rid, plan, v, rs)
        rows += onboot_rows(rid, plan, rs)
    if ev.get("error"):
        rows.append(row(f"{rid} run completed", False, ev["error"][:300]))
    return rows


def verdict(plan: dict, evs: dict) -> tuple[list[str], bool]:
    lines, ok_all = [], bool(evs)
    for rid in ROWS:
        if rid not in evs:
            continue
        rs = row_rows(rid, plan, evs[rid])
        lines += [f"SUMMARY: {r} {n}: {d}" for n, r, d in rs]
        ok = any(r == "PASS" for _, r, _ in rs) and not any(r == "FAIL" for _, r, _ in rs)
        if not ok:
            n, _, d = next(x for x in rs if x[1] == "FAIL")
            lines.append(f"CAUSE {rid}: {n}: {d}"[:300])
        lines.append(f"RESULT {rid}: {'PASS' if ok else 'FAIL'}")
        ok_all &= ok
    return lines + [f"RESULT: {'PASS' if ok_all else 'FAIL'}"], ok_all


def judge(out: Path) -> tuple[list[str], bool]:
    plan = json.loads((out / "plan.json").read_text())
    evs = {r: json.loads((out / f"{r}.json").read_text()) for r in ROWS if (out / f"{r}.json").exists()}
    return verdict(plan, evs)


# ---------------------------------------------------------------- live (on the lab host)

def _fabric(plan: dict, topo: dict, configs: dict, timeout: float, only=None) -> dict:
    """Every underlay/overlay session with a lab peer Established (lab.fullab.bringup fabric-wait, docker exec Cli);
    only = a node: just its sessions and its peers' sessions towards it (node_checks)."""
    from concurrent.futures import ThreadPoolExecutor

    from lab.checks.eos_checks import check_device
    from lab.checks.intent import build_intent
    from lab.fullab import bringup as U
    bl = U.load_lab()
    present, _ = U.fabric_checks(configs, topo)
    if only:
        present = node_checks(with_link_peer(present, topo), configs, only)
    t = U._cli(topo, bl)
    intent = build_intent({n: configs[n] for n in plan["ceos"]})

    def read(checks):
        by: dict = {}
        for c in checks:
            by.setdefault(c["node"], []).append(c)
        with ThreadPoolExecutor(bl["fabric_workers"]) as ex:
            return [r for rs in ex.map(lambda kv: check_device(t, kv[0], kv[1], intent[kv[0]]), by.items()) for r in rs]
    w = U.wait_fabric(read, present, timeout, bl["fabric_poll_s"])
    return {"ok": w["ok"] and bool(present), "s": w["s"], "bad": w["bad"][:40], "sessions": len(present)}


def _locate(dk, plan: dict, lab: dict, node: str, links: list[dict], tag: str, out: Path) -> dict[str, int]:
    cap = {"capture_s": lab["locate_capture_s"], "capture_packets": lab["locate_packets"], "capture_snaplen": 256}
    run = [(ln, *F.capture(dk, node, ln["eth"], f"udp port {plan['udp_port']}", f"{tag}-{ln['eth']}", cap)) for ln in links]
    pcaps = {}
    for ln, p, f in run:
        p.wait(timeout=lab["locate_capture_s"] + 30)
        try:
            F.fetch(dk, node, f, out / "pcap" / f"{tag}-{ln['eth']}.pcap")
            pcaps[ln["eth"]] = (out / "pcap" / f"{tag}-{ln['eth']}.pcap").read_bytes()
        except (RuntimeError, ValueError):
            pcaps[ln["eth"]] = b""
    return locate_hits({k: v for k, v in pcaps.items() if v}, plan["host_a"]["ip"], plan["host_b"]["ip"], plan["udp_port"])


def _sh(argv: list[str], timeout: int) -> dict:
    p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    return {"argv": " ".join(argv), "rc": p.returncode, "err": (p.stdout + p.stderr).strip()[-300:]}


def node_checks(present: list[dict], configs: dict[str, str], node: str) -> list[dict]:
    """The fabric checks of one node: its own sessions plus every lab peer's session towards it (underlay on a link to
    it is read by the peer's own check; overlay by the peer address = one of the node's addresses)."""
    from lab.fullab.border_checks import lab_addresses
    addrs = lab_addresses({d: t for d, t in configs.items()})
    nodes = {node} if isinstance(node, str) else set(node)
    return [c for c in present if c["node"] in nodes or addrs.get(c.get("peer") or "") in nodes
            or c["type"] == "bgp-underlay" and c.get("link_peer") in nodes]


def with_link_peer(present: list[dict], topo: dict) -> list[dict]:
    """Underlay checks with link_peer = the node at the other end of the check's interface (topology)."""
    other = {}
    for ln in topo["links"]:
        for me, o in ((ln["a"], ln["b"]), (ln["b"], ln["a"])):
            other[(me["node"], norm_iface(me["interface"]))] = o["node"]
    return [{**c, "link_peer": other.get((c["node"], c.get("iface")))} if c["type"] == "bgp-underlay" else c
            for c in present]


def link_actions(links: list[dict], node: str, present: set[tuple[str, str]]) -> dict:
    """What to do per topology link given which ends exist (present = {(node, eth)}): both ends -> keep; one end ->
    delete it and create the pair; none -> create. bounce = the node runs with a missing link end (a cEOS waits for
    its containerlab interfaces only at boot: restart it, then create every pair right after the start)."""
    keep, delete, create = [], [], []
    for ln in links:
        a, b = (node, ln["eth"]) in present, (ln["peer"], ln["peer_eth"]) in present
        if a and b:
            keep.append(ln)
            continue
        if a:
            delete.append((node, ln["eth"]))
        if b:
            delete.append((ln["peer"], ln["peer_eth"]))
        create.append(ln)
    return {"keep": keep, "delete": delete, "create": create, "bounce": bool(create)}


STALE_SOCKET = re.compile(r"sendmsg failed for (\S+) with errno 6")   # Etba log: per-interface socket on a deleted veth


def link_probe_cmd(configs: dict[str, str], node: str, peer: str) -> str | None:
    """EOS ping from the node's Loopback0 to the peer's Loopback0: one hop over their direct link (fabric eBGP
    advertises each Loopback0; the shortest path between neighbors is the link). None when either has no Loopback0."""
    from lab.checks.intent import parse_config
    a, b = (parse_config(configs[x])["loopbacks"].get("Loopback0") if x in configs else None for x in (node, peer))
    return f"ping {b} source Loopback0 repeat 3 timeout 1" if a and b else None


def link_ok(text: str) -> bool:
    """A link probe passed: at least 2 of the 3 echo replies (one may be lost to ARP/ND on a fresh link)."""
    from lab.eos_transport import parse_ping_summary
    r = parse_ping_summary(text or "")
    return bool(r) and r[1] >= 2


def stale_ends(log: str, ends: set[str]) -> set[str]:
    """Interfaces of `ends` the Etba log reports with the stale-socket error (sendmsg errno 6)."""
    return {m.group(1) for m in STALE_SOCKET.finditer(log or "")} & set(ends)


def repair_plan(dead: dict[str, list[str]], stale: dict[str, set[str]]) -> list[tuple[str, str]]:
    """[(peer, action)]: for a peer whose link probe failed, first an EOS shutdown/no shutdown of its link interfaces
    ('bounce'), then an Etba agent restart ('etba') if the probe still fails; a peer whose Etba log shows the stale
    socket goes straight to 'etba' (seen on cEOS 4.36.2F; not yet checked: a bounce does not rebind the socket)."""
    out = []
    for peer in sorted(dead):
        out += [(peer, "etba")] if stale.get(peer) else [(peer, "bounce"), (peer, "etba")]
    return out


def _running(c: str) -> bool:
    p = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", c], capture_output=True, text=True, timeout=60)
    return p.returncode == 0 and p.stdout.strip() == "true"


def restore_node(topo: dict, configs: dict, node: str, out: Path, scope: str = "node", probes=None) -> dict:
    """Bring one cEOS back with all its topology links: (stop if it runs with a missing link), docker start if not
    running, containerlab tools veth create for every missing link (stale single ends deleted first), Cli ready, lab
    flags (INPUT ACCEPT, docker default routes deleted, mgmt netns ACCEPT), then the fabric sessions Established
    (scope node: its own and its peers' sessions towards it; all: every session with a lab peer), then probes() if
    given ((ok, detail), waited with the fabric timeout). {'ok', 'reconverge_s', 'error', ...}."""
    from lab.fullab import bringup as U
    bl = U.load_lab()
    pre = bl["container_prefix"].format(lab_name=topo["lab_name"])
    dk = F.Docker(pre, out / "raw" / "docker.jsonl")
    links = node_links(topo, node)
    c = pre + node
    rec: dict = {"node": node, "steps": [], "links": len(links)}
    t0 = time.monotonic()

    def ends():
        have = set()
        for n in {node, *[ln["peer"] for ln in links]}:
            if _running(pre + n):
                have |= {(n, x.split("@")[0]) for x in dk.sh(n, "ls /sys/class/net", check=False).split()}
        return have
    run_ = _running(c)
    act = link_actions(links, node, ends())
    rec["before"] = {"running": run_, "missing_links": len(act["create"])}
    if run_ and act["bounce"]:
        rec["steps"].append(_sh(["docker", "stop", "-t", "10", c], 300))
        run_ = False
        act = link_actions(links, node, ends())
    if not run_:
        s = _sh(["docker", "start", c], 300)
        rec["steps"].append(s)
        if s["rc"] != 0:
            return {**rec, "ok": False, "error": f"docker start {node} rc {s['rc']}: {s['err'][:150]}"}
        act = link_actions(links, node, ends())
    for n, eth in act["delete"]:
        dk.sh(n, f"ip link del {eth}", check=False)
    rec["deleted"] = [f"{n}:{e}" for n, e in act["delete"]]
    bad = []
    for ln in act["create"]:
        s = _sh(["containerlab", "tools", "veth", "create", "-a", f"{c}:{ln['eth']}", "-b", f"{pre}{ln['peer']}:{ln['peer_eth']}"], 120)
        rec["steps"].append(s)
        if s["rc"] != 0:
            bad.append(f"{ln['eth']}-{ln['peer']}:{ln['peer_eth']} rc {s['rc']}: {s['err'][:80]}")
    rec["created"] = len(act["create"]) - len(bad)
    if bad:
        return {**rec, "ok": False, "error": f"veth create failed {len(bad)}: {bad[:3]}"}
    sub = U.sub_topology(topo, [node])
    r = U.ready_all(sub, bl)
    rec["ready"] = r
    if not all(x["ready"] for x in r.values()):
        return {**rec, "ok": False, "error": f"{node} Cli not ready within {bl['cli_up_timeout_s']} s"}
    rec["flags"] = U.flags_all(sub, bl, configs, out / "raw")
    rep = repair_links(dk, U._cli(topo, bl, out / "raw"), topo, configs, node, links,
                       {**bl, "link_probe_wait_s": load_lab()["link_probe_wait_s"]})
    rec["links_check"] = rep
    if not rep["ok"]:
        return {**rec, "ok": False, "error": f"dataplane over the recreated links not back: {rep['dead']} "
                                             f"(tried {rep['tried']})"[:300]}
    fixed = sorted({p for p, _ in rep["tried"]})
    w = _fabric({"ceos": sorted(n["name"] for n in topo["nodes"] if n["kind"] == CEOS)}, topo, configs,
                bl["fabric_timeout_s"], only=[node, *fixed] if scope == "node" else None)
    rec.update(ok=w["ok"], bad=w["bad"], reconverge_s=round(time.monotonic() - t0, 1), sessions=w["sessions"])
    if not w["ok"]:
        rec["error"] = f"fabric not Established {bl['fabric_timeout_s']} s after the restore: {w['bad'][:4]}"
        return rec
    if probes is not None:
        t1 = time.monotonic()
        while True:
            pok, pmsg = probes()
            if pok or time.monotonic() - t1 > bl["fabric_timeout_s"]:
                break
            time.sleep(bl["fabric_poll_s"])
        rec.update(probes_ok=pok, probes=pmsg, probes_s=round(time.monotonic() - t1, 1))
        if not pok:
            rec.update(ok=False, error=f"probes not back {bl['fabric_timeout_s']} s after the fabric: {pmsg}"[:300])
    return rec


def repair_links(dk, t, topo: dict, configs: dict, node: str, links: list[dict], bl: dict,
                 sleep=time.sleep, now=time.monotonic) -> dict:
    """Probe every recreated link (Loopback0 ping to each cEOS peer, polled up to fabric_timeout_s for the first
    pass); repair each dead link's peer (repair_plan), re-probing after each step. Root cause (found in the lab): the peer's
    Etba keeps a per-interface socket on the veth end that died with the stopped node; the new end of the same
    name is never rebound, so link-local BGP/BFD come up but routed packets through the peer are dropped.
    {'ok', 'dead', 'tried': [(peer, action)], 'probes': {peer: [ok, ...]}}."""
    from lab.eos_transport import TransportError
    peers = sorted({ln["peer"] for ln in links if ln["peer"] in configs})
    ends = {p: {ln["peer_eth"] for ln in links if ln["peer"] == p} for p in peers}
    rec: dict = {"probes": {p: [] for p in peers}, "tried": []}

    def probe(p):
        cmd = link_probe_cmd(configs, node, p)
        if cmd is None:
            return True
        try:
            ok = link_ok(t.run(node, [cmd], "text")[0]["output"])
        except TransportError:
            ok = False
        rec["probes"][p].append(ok)
        return ok
    t0, dead = now(), set(peers)
    while dead:
        dead = {p for p in dead if not probe(p)}
        if not dead or now() - t0 >= bl["link_probe_wait_s"]:
            break
        sleep(bl["fabric_poll_s"])
    stale = {}
    for p in dead:
        log = dk.sh(p, "f=$(ls -t /var/log/agents | grep -E '^Etba-[0-9]+$' | head -1); tail -c 20000 /var/log/agents/$f",
                    check=False)
        stale[p] = stale_ends(log, ends[p])
    rec["stale"] = {p: sorted(v) for p, v in stale.items()}
    for p, act in repair_plan({p: [] for p in dead}, stale):
        if p not in dead:
            continue
        rec["tried"].append((p, act))
        if act == "bounce":
            ifs = [norm_iface(ln["peer_iface"]) for ln in links if ln["peer"] == p]
            t.run(p, ["configure", *[x for i in ifs for x in (f"interface {i}", "   shutdown", "   no shutdown")], "end"])
        else:
            old = dk.sh(p, "pgrep -x Etba", check=False).split()
            dk.sh(p, "pkill -x Etba", check=False)        # ProcMgr restarts the agent
            t1 = now()
            while now() - t1 < bl["cli_up_timeout_s"]:
                new = dk.sh(p, "pgrep -x Etba", check=False).split()
                if new and new != old:
                    break
                sleep(bl["fabric_poll_s"])
        t1 = now()
        while now() - t1 < bl["link_probe_wait_s"]:
            if probe(p):
                dead.discard(p)
                break
            sleep(bl["fabric_poll_s"])
    rec.update(ok=not dead, dead=sorted(dead))
    return rec


def restore(dk, t, plan: dict, lab: dict, topo: dict, configs: dict, victim: str, out: Path) -> dict:
    """A FAIL row's restore: restore_node with the whole-fabric wait."""
    return restore_node(topo, configs, victim, out, scope="all")


def run_row(rid: str, plan: dict, lab: dict, topo: dict, configs: dict, fdlab: dict, out: Path) -> dict:
    from lab.eos_transport import CliTransport, TransportError
    from lab.fullab.loss_meter import Meter, summarize
    pre = plan["container_prefix"]
    dk = F.Docker(pre, out / "raw" / "docker.jsonl")
    t = CliTransport(pre, plan["ceos"], timeout=60, raw_dir=out / "raw" / rid)
    ev: dict = {"row": rid, "time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    ev["pre"] = _fabric(plan, topo, configs, lab["pre_fabric_timeout_s"])
    if not ev["pre"]["ok"]:
        return ev
    F.host_setup(dk, plan["host_a"], plan["host_b"]["subnet"], fdlab)
    F.host_setup(dk, plan["host_b"], plan["host_a"]["subnet"], fdlab)
    ev["warm"] = warm_path(dk, plan, lab)
    if not ev["warm"]["ok"]:
        return ev
    meter = Meter(["docker", "exec", pre + plan["host_a"]["name"]], plan["host_b"]["ip"], lab["ping_interval_s"])
    victim = drained = None
    meter.start()
    try:
        time.sleep(lab["warmup_s"])
        leaf = plan["leaf_a"]
        ups = candidates(plan, leaf, "pod_spine")
        h1 = _locate(dk, plan, lab, leaf, ups, f"{rid}-leaf", out)
        ev["locate"] = {leaf: h1}
        spine = pick(h1, ups)
        victim = spine
        if rid == "FAIL-3" and spine:
            sl = candidates(plan, spine, "super_spine")
            h2 = _locate(dk, plan, lab, spine, sl, f"{rid}-spine", out)
            ev["locate"][spine] = h2
            victim = pick(h2, sl)
        ev["victim"] = victim
        if not victim or plan["role"].get(victim) != plan["victim_role"][rid]:
            ev["victim"] = victim
            meter.stop()
            return ev
        t_event = time.monotonic()
        if rid == "FAIL-2":
            tg = drain_targets(plan, victim)
            d: dict = {"targets": tg}
            drained = True   # set before the push: a push rejected part-way leaves its first lines (seen in the lab: route-map
            # and profile left on DC1-POD01-S3), so the remove and the marker check must run either way
            try:
                t.run(victim, ["configure", *drain_lines(lab, "drain_add", plan, victim), "end"])
                t1 = time.monotonic()
                while True:
                    ok, bad = drain_state({nb: t.run(nb, ["show ip route"])[0] for nb in tg}, tg)
                    d.update(ok=ok, bad=bad[:20], s=round(time.monotonic() - t1, 1))
                    if ok or time.monotonic() - t1 > lab["drain_timeout_s"]:
                        break
                    time.sleep(lab["drain_poll_s"])
                d["maintenance"] = t.run(victim, ["show maintenance"], "text")[0]["output"][-1500:]
            except (TransportError, ValueError) as e:
                d.update(ok=False, error=f"{type(e).__name__}: {e}"[:300])
            ev["drain"] = d
            if not d.get("ok"):
                meter.stop()
                return ev
            time.sleep(lab["drain_settle_s"])
        ev["stopped"] = _sh(["docker", "stop", "-t", str(lab["stop_timeout_s"]), pre + victim], 300)
        ev["stopped"]["t_s"] = round(time.monotonic() - t_event, 2)
        time.sleep(lab["hold_s"])
        ev["meter"] = summarize(meter.stop(), t_event, lab["resume_s"])
    except (TransportError, RuntimeError, ValueError, OSError, subprocess.SubprocessError) as e:
        ev["error"] = f"{type(e).__name__}: {e}"[:400]
        try:
            meter.stop()
        except Exception:  # noqa: BLE001 - the meter may not have started
            pass
    finally:
        if ev.get("stopped") is not None:
            m2 = Meter(["docker", "exec", pre + plan["host_a"]["name"]], plan["host_b"]["ip"], lab["ping_interval_s"])
            m2.start()
            # restore window: the restarted switch's own BGP convergence, polled from docker start
            tc = CliTransport(pre, plan["ceos"], timeout=lab["convergence_poll_s"] * 4, raw_dir=out / "raw" / rid / "conv")
            ct = plan.get("convergence_time_s")
            cw = ConvergenceWatch(lambda: tc.run(victim, [lab["convergence_cmd"]])[0], lab["convergence_poll_s"], lab)
            cw.start(None if ct is None else ct + lab["convergence_grace_s"])
            try:
                ev["restore"] = restore(dk, t, plan, lab, topo, configs, victim, out)
            except (TransportError, RuntimeError, ValueError, OSError, subprocess.SubprocessError) as e:
                ev["restore"] = {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
            conv = cw.finish(bool(ev["restore"].get("ok")), (ct or 0) + lab["convergence_grace_s"]
                             + lab["convergence_poll_s"] * 8)
            try:
                conv["text"] = tc.run(victim, [lab["convergence_cmd"]], "text")[0]["output"][-3000:]
            except TransportError as e:
                conv["text"] = f"unreadable: {e}"[:200]
            ev["restore"]["convergence"] = conv
            ev["restore"]["meter"] = summarize(m2.stop(), None, lab["resume_s"])   # docker start -> later of both ends
            if ev["restore"].get("ok"):   # every session Established: end the on-boot maintenance
                m3 = Meter(["docker", "exec", pre + plan["host_a"]["name"]], plan["host_b"]["ip"],
                           lab["ping_interval_s"])
                ev["restore"]["onboot"] = onboot_undrain(lambda c, f="json": t.run(victim, c, f), lab, m3, summarize)
        if drained and ev.get("stopped") is None:   # FAIL-2 not stopped: remove the drain lines
            try:
                t.run(victim, ["configure", *drain_lines(lab, "drain_remove", plan, victim), "end"])
            except TransportError as e:
                ev["error"] = f"drain not removed on {victim}: {e}"[:300]
        if drained:   # stopped: the restart booted the startup-config; either way no drain line may be left
            try:
                txt = t.run(victim, ["show running-config"], "text")[0]["output"]
                ev.setdefault("drain", {})["left"] = [ln for ln in txt.splitlines() if lab["drain_marker"] in ln][:5]
            except TransportError as e:
                ev.setdefault("drain", {})["left"] = [f"unreadable: {e}"[:200]]
    return ev


def run(out: Path, lab: dict, only: list[str], topo_p: Path, configs_d: Path, fdlab: dict) -> int:
    plan = json.loads((out / "plan.json").read_text())
    topo = json.loads(Path(topo_p).read_text())
    configs = F.load_configs(configs_d)
    broken = None
    for rid in [r for r in ROWS if r in only]:
        if plan["limits"][rid]["ms"] is None:
            ev = {"row": rid, "skipped": f"no {plan['limits'][rid]['key']} in the design JSON: row not run"}
        elif broken:
            ev = {"row": rid, "skipped": f"not run: the restore or on-boot end of {broken} failed (fabric not intact)"}
        else:
            ev = run_row(rid, plan, lab, topo, configs, fdlab, out)
            if row_broken(ev):   # restore failed or the victim never left on-boot maintenance
                broken = ev.get("victim")
        (out / f"{rid}.json").write_text(json.dumps(ev, indent=1, default=str))
        for ln in verdict(plan, {rid: ev})[0][:-1]:
            print(ln, flush=True)
        for ln in raw_lines(rid, ev.get("victim"), (ev.get("restore") or {}).get("convergence") or {}):
            print(ln, flush=True)
    lines, ok = judge(out)
    print(lines[-1])
    return 0 if ok else 1


def probe_check(design: Path, rendered: Path, node: str):
    """probes() for restore_node: probe_success == 1 for every rendered probe module of the node (Prometheus of the
    monitoring stack, lab.fullab.monitoring_rows)."""
    from lab.fullab import bringup as U
    from lab.fullab import monitoring_rows as R
    from monitoring.probes import success_selector
    d = json.loads(design.read_text())
    ds = yaml.safe_load((rendered / "grafana-datasource.yml").read_text())["datasources"][0]
    P = R.Prom(U.load_lab()["monitoring"]["project"], ds["url"].rsplit(":", 1)[1].split("/")[0])
    mods = sorted(d["monitoring_probes"]["modules"])
    return lambda: R.mon2(P.q(success_selector(d)), {node}, mods)


def restore_main(a) -> int:
    topo = json.loads(a.topology.read_text())
    configs = F.load_configs(a.configs_dir)
    a.out.mkdir(parents=True, exist_ok=True)
    try:
        if a.node not in {n["name"] for n in topo["nodes"] if n["kind"] == CEOS}:
            raise ValueError(f"{a.node} is not a cEOS of the lab topology")
        if a.rendered and not a.design:
            raise ValueError("--rendered needs --design")
        pr = probe_check(a.design, a.rendered, a.node) if a.rendered else None
        rec = restore_node(topo, configs, a.node, a.out, "node", pr)
    except (ValueError, KeyError, OSError, RuntimeError, subprocess.SubprocessError) as e:
        rec = {"node": a.node, "ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
    (a.out / f"restore-{a.node}.json").write_text(json.dumps(rec, indent=1, default=str))
    print(f"SUMMARY: {a.node} before {rec.get('before')}; veth created {rec.get('created')}/{rec.get('links')}, "
          f"deleted stale {rec.get('deleted')}")
    print(f"SUMMARY: {a.node} sessions Established {rec.get('sessions')} after {rec.get('reconverge_s')} s; probes "
          f"{rec.get('probes', 'not checked')}")
    if not rec.get("ok"):
        print(f"CAUSE restore: {rec.get('error')}")
    print(f"RESULT restore: {'PASS' if rec.get('ok') else 'FAIL'}")
    return 0 if rec.get("ok") else 1


def preproof(container: str, design_p: Path, out: Path, lab: dict, transport=None, sh=None,
             now=time.monotonic, sleep=time.sleep) -> dict:
    """Single-container check of the restore-window reading: on one running cEOS (full container name)
    with the startup-isolation lines and one configured neighbor, docker restart it and poll `show bgp convergence`
    with the rows' poller (ConvergenceWatch, bound bgp_convergence_time of the design JSON + convergence_grace_s).
    PASS when a convergence state was read after the restart; RECORD and RAW lines as the rows print them."""
    from lab.eos_transport import CliTransport, TransportError
    sh = sh or _sh
    rec: dict = {"container": container, "time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        design = json.loads(Path(design_p).read_text())
    except (OSError, ValueError) as e:
        design, rec["error"] = {}, f"design JSON unreadable: {type(e).__name__}: {e}"[:200]
    ct = design_limit(design, CONV_KEY)
    t = transport or CliTransport("", [container], timeout=lab["convergence_poll_s"] * 4, raw_dir=out / "raw")
    rows = [row(f"preproof {CONV_KEY} in the design JSON", ct is not None,
                f"{ct} s" if ct is not None else f"design JSON has no {CONV_KEY}: no default")]
    if ct is not None and "error" not in rec:
        rec["restart"] = sh(["docker", "restart", "-t", str(lab["stop_timeout_s"]), container], 300)
        rows.append(row("preproof docker restart", rec["restart"]["rc"] == 0, rec["restart"]["argv"] + " rc "
                        + str(rec["restart"]["rc"]) + (f": {rec['restart']['err']}" if rec["restart"]["rc"] else "")))
        if rec["restart"]["rc"] == 0:
            w = ConvergenceWatch(lambda: t.run(container, [lab["convergence_cmd"]])[0], lab["convergence_poll_s"], lab,
                                 now=now, sleep=sleep)
            w.restored.set()
            conv = w.run(bound_s=ct + lab["convergence_grace_s"])
            try:
                conv["text"] = t.run(container, [lab["convergence_cmd"]], "text")[0]["output"][-3000:]
            except TransportError as e:
                conv["text"] = f"unreadable: {e}"[:200]
            rec["convergence"] = conv
            sm = conv["summary"]
            rows.append(row("preproof convergence state read after the restart", sm["samples"] > 0 and not conv.get("error"),
                            f"{sm['samples']} readings, {sm['read_errors']} read errors"
                            + (f"; {conv['error']}" if conv.get("error") else "")))
            end = f"{sm['outcome']} at {sm['end_s']} s" if sm.get("end_s") is not None else sm["outcome"]
            rows.append(row(f"preproof BGP convergence on {container}", None,
                            f"{end} from the restart end ({CONV_KEY} {ct} s); all sessions Established at "
                            f"{sm['all_established_s']} s; states {[(x['t'], x['state']) for x in sm['transitions']]}; "
                            f"AF wait {sm['af_wait']}; last {sm['last']}"))
    if rec.get("error"):
        rows.append(row("preproof run", False, rec["error"]))
    ok = any(r == "PASS" for _, r, _ in rows) and not any(r == "FAIL" for _, r, _ in rows)
    lines = [f"SUMMARY: {r} {n}: {d}" for n, r, d in rows]
    lines += raw_lines("preproof", container, rec.get("convergence") or {})
    if not ok:
        n, _, d = next(x for x in rows if x[1] == "FAIL")
        lines.append(f"CAUSE preproof: {n}: {d}"[:300])
    lines.append(f"RESULT preproof: {'PASS' if ok else 'FAIL'}")
    rec.update(ok=ok, lines=lines)
    out.mkdir(parents=True, exist_ok=True)
    (out / "preproof.json").write_text(json.dumps(rec, indent=1, default=str))
    return rec


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=["plan", "run", "verdict", "restore", "preproof"])
    ap.add_argument("--container", help="preproof: full name of one running cEOS container")
    ap.add_argument("--node", help="restore: the cEOS to bring back with its links")
    ap.add_argument("--rendered", type=Path, help="restore: rendered monitoring dir (probe check; needs --design)")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--lab", type=Path, default=LAB)
    ap.add_argument("--configs-dir", type=Path)
    ap.add_argument("--topology", type=Path)
    ap.add_argument("--design", type=Path,
                    help="design JSON (out/design.json shape) with the loss limits")
    ap.add_argument("--only", default=",".join(ROWS))
    a = ap.parse_args(argv)
    lab, fdlab = load_lab(a.lab), F.load_lab()
    if a.action == "preproof":
        if not (a.container and a.design):
            ap.error("preproof needs --container, --design and --out")
        rec = preproof(a.container, a.design, a.out, lab)
        print("\n".join(rec["lines"]))
        return 0 if rec["ok"] else 1
    if a.action == "restore":
        if not (a.node and a.configs_dir and a.topology):
            ap.error("restore needs --node, --configs-dir and --topology")
        return restore_main(a)
    if a.action == "plan":
        if not (a.configs_dir and a.topology and a.design):
            ap.error("plan needs --configs-dir, --topology and --design")
        try:
            design = json.loads(a.design.read_text()) if a.design.exists() else {}
            plan = build_plan(F.load_configs(a.configs_dir), json.loads(a.topology.read_text()), lab, fdlab, design)
        except (ValueError, KeyError, OSError) as e:
            print(f"ERROR {type(e).__name__}: {e}", file=sys.stderr)
            print("RESULT plan: FAIL")
            return 2
        plan["inputs"] = {"topology": str(a.topology.resolve()), "configs": str(a.configs_dir.resolve()),
                          "design": str(a.design.resolve()), "design_found": a.design.exists()}
        a.out.mkdir(parents=True, exist_ok=True)
        (a.out / "plan.json").write_text(json.dumps(plan, indent=1))
        print(f"SUMMARY: plan flow {plan['host_a']['name']} {plan['host_a']['ip']} -> {plan['host_b']['name']} "
              f"{plan['host_b']['ip']} (VRF {plan['vrf']}, leaf {plan['leaf_a']}); limits "
              f"{ {r: v['ms'] for r, v in plan['limits'].items()} } ms; BFD multihop detect "
              f"{sorted({v for v in plan['bfd_detect_ms'].values() if v})} ms")
        print("RESULT plan: PASS")
        return 0
    if a.action == "run":
        only = [x for x in a.only.split(",") if x]
        if set(only) - set(ROWS):
            ap.error(f"--only takes {ROWS}")
        p = json.loads((a.out / "plan.json").read_text())["inputs"]
        return run(a.out, lab, only, Path(p["topology"]), Path(p["configs"]), fdlab)
    lines, ok = judge(a.out)
    print("\n".join(lines))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
