"""lab change-acceptance rows, lab side (on the lab host): change-acceptance tests CAC-2, CAC-3.

  python3 -m lab.fullab.cac_lab cac2 --topology T --configs-dir R --cac2-dir D --design design.json --out OUT
  python3 -m lab.fullab.cac_lab cac3 --topology T --cables cables.json --out OUT [--no-miscable]

CAC-2 lab  D = OUT/cac2 of `lab.fullab.cac cac2` (base/, merged/, reverted/, info.json: renders of the affected devices).
           Before any push: reverted/ == base/ byte for byte, and base/ == the booted lab renders R (the lab is at the
           baseline). Day-2 push (lab/day2/push.py through lab.fullab.ops, commit-confirm, verify = fabric sessions) of the
           merged configs to the affected devices: `pushed` on the devices whose render changed, `no-change` on the others;
           then the reverted configs: `pushed` on the same devices; then a repush of the reverted configs: `no-change` on
           every affected device; a dry-run of every lab cEOS against the baseline: `no-change` on all.
           Platform filter (as lab.fullab.ops): cEOS rejects some
           render lines inside
           a configure session ('% Unavailable command (not supported on this hardware platform)', e.g. storm-control),
           so every intended config is probed by the switch itself (ops.platform_filter, aborted session) and only the
           lines it reports are removed; a probe error, a change that alters the removed set, or a filter that removes the
           change's own line stops the row before any push (a run that pushed unfiltered configs failed every leaf session).
CAC-3      expected cabling = Infrahub DcimCable (cables.json, exported by `lab.fullab.cac cables`) restricted to the lab
           nodes, plus the topology host links (test/traffic hosts sit on Infrahub access ports; no cable object). The
           topology links between Infrahub devices must equal those cables. Observed: cEOS `show lldp neighbors`; FRR
           nodes (ISPs, hosts) send no LLDP, so their ports are read from the LLDPDUs they receive (python3 AF_PACKET in
           the container, for the live LLDP transmit interval + capture_margin_s). Report = every port whose observed
           neighbour (device, port) differs from the expected one.
           (1) clean check: the report must be empty; (2) miscable, lab only: the host ends of the two single-link hosts
           of one leaf (cac_lab.yml cac3.miscable_role) are swapped by moving the veth ends between the two host network
           namespaces (throwaway privileged helper container, --pid=host); the cEOS ends are never touched (a veth end
           deleted under a running cEOS leaves its Etba bound to the old ifindex); the report must list
           exactly those two host ports; (3) restore = the same swap again; each host port has its old peer ifindex and
           bond master back, the bond has an LACP partner, and the clean check is empty again.
Output: SUMMARY: lines, CAUSE <row>: on a FAIL, RESULT <row>: PASS|FAIL; exit 0 only on PASS.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lab.checks.intent import norm_iface  # noqa: E402
from lab.clab_topology import MGMT_EOS_NAME  # noqa: E402

LAB = Path(__file__).with_name("cac_lab.yml")
CEOS = "arista_ceos"
LINUX = "linux"


def load_lab(path: Path = LAB) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


# ---------------------------------------------------------------- CAC-2 lab (pure parts)

def cac2_precheck(base: dict, reverted: dict, booted: dict) -> list[str]:
    """Causes that stop CAC-2 before any push (empty = go)."""
    out = []
    if set(base) != set(reverted):
        out.append(f"base/reverted device sets differ: {sorted(set(base) ^ set(reverted))[:5]}")
    nb = sorted(n for n in base if reverted.get(n) != base[n])
    if nb:
        out.append(f"reverted render != baseline on {nb[:5]}")
    nl = sorted(n for n in base if n not in booted)
    if nl:
        out.append(f"affected devices not in the lab: {nl[:5]}")
    nd = sorted(n for n in base if n in booted and booted[n] != base[n])
    if nd:
        out.append(f"lab not at the baseline: booted render != Infrahub baseline on {nd[:5]}")
    return out


def cac2_judge(changed, affected, merged_st: dict, rev_st: dict, rep_st: dict, dry_all: dict,
               fab_ok: bool) -> tuple[bool, str]:
    """Statuses are {node: status}. changed = affected devices whose merged render differs from the baseline."""
    causes = []
    want_m = {n: ("pushed" if n in changed else "no-change") for n in affected}
    if {n: merged_st.get(n) for n in affected} != want_m or set(merged_st) - set(affected):
        causes.append(f"merged push {merged_st} != {want_m}")
    if {n: rev_st.get(n) for n in affected} != want_m or set(rev_st) - set(affected):
        causes.append(f"revert push {rev_st} != {want_m}")
    bad = sorted(n for n in affected if rep_st.get(n) != "no-change")
    if bad:
        causes.append(f"repush not no-change on {bad[:5]}")
    bad = sorted(n for n, s in dry_all.items() if s != "no-change")
    if bad:
        causes.append(f"dry-run vs baseline not no-change on {bad[:5]}")
    if not changed:
        causes.append("no affected device changed by the merge")
    if not fab_ok:
        causes.append("fabric not Established after the revert")
    return not causes, "; ".join(causes)


def cac2_intended(t, i_base: dict, i_merged: dict, changed, prefix: str, workers: int, change_line: str):
    """Platform-filtered intended configs: (base for every node, merged for every node, record, causes). causes non-empty
    = do not push: probe errors, a changed device whose removed lines differ between base and merged (the change must
    not move a platform line), or the change line itself removed / missing from the filtered merged config."""
    from lab.fullab.ops import filter_summary, platform_filter
    base_f, rem_b, err_b = platform_filter(t, i_base, prefix, workers)
    mer_f, rem_m, err_m = platform_filter(t, {n: i_merged[n] for n in changed}, prefix, workers)
    causes = []
    if err_b or err_m:
        causes.append(f"platform probe errors (not removed): {dict(list({**err_b, **err_m}.items())[:3])}")
    moved = sorted(n for n in changed if rem_m.get(n, []) != rem_b.get(n, []))
    if moved:
        causes.append(f"the change alters the platform-removed lines on {moved[:5]}")
    lost = sorted(n for n in changed if change_line not in {ln.strip() for ln in mer_f.get(n, "").splitlines()})
    if lost:
        causes.append(f"change line {change_line!r} not in the filtered merged config of {lost[:5]}")
    rec = {"base": filter_summary(rem_b, err_b), "merged": filter_summary(rem_m, err_m), "removed": rem_b}
    return base_f, {**base_f, **mer_f}, rec, causes


def cac2_push(t, base_f: dict, merged_f: dict, affected, waves, nodes, prefix, timer, verify, workers) -> dict:
    """The CAC-2 lab sequence on platform-filtered configs: merged, revert, repush (affected waves), dry-run of every
    node vs the baseline. {step: WaveReport}."""
    from lab.fullab import ops as O
    return {"merged": O.push_all(t, merged_f, waves, prefix, timer, verify, False, workers),
            "revert": O.push_all(t, base_f, waves, prefix, timer, verify, False, workers),
            "repush": O.push_all(t, base_f, waves, prefix, timer, verify, False, workers),
            "dry": O.push_all(t, base_f, [sorted(nodes)], prefix, timer, verify, True, workers)}


def dry_diffs(rep, limit: int = 200) -> dict[str, list[str]]:
    """{node: session diff lines} of every node a dry-run did not find no-change (the '+'/'-' lines of `show
    session-config diffs`, or the push message when there is no diff), so a FAIL shows what differs."""
    out = {}
    for n, s in sorted(rep.node_status.items()):
        if s == "no-change":
            continue
        r = rep.results.get(n)
        d = [ln for ln in ((r.diff if r else "") or "").splitlines() if ln[:1] in "+-" and ln[:3] not in ("+++", "---")]
        out[n] = d[:limit] if d else [f"({s}) {(r.message if r else '')[:200]}"]
    return out


# ---------------------------------------------------------------- CAC-3 (pure parts)

def _end(topo_nodes: dict, node: str, iface: str) -> tuple[str, str]:
    return node, (norm_iface(iface) if topo_nodes[node]["kind"] == CEOS else iface)


def expected_links(topo: dict, cables: list) -> tuple[dict, list[str], list[tuple]]:
    """(expected {(node, port): (peer, peer_port)}, problems, host links). Infrahub cables with both ends in the lab
    must equal the topology links between Infrahub devices; topology links with an end on a non-Infrahub node (test /
    traffic hosts) are taken from the topology."""
    nodes = {n["name"]: n for n in topo["nodes"]}
    infra = {d for pair in cables for d, _ in pair} | {n for n, v in nodes.items() if v["kind"] == CEOS}
    cab = {frozenset([_end(nodes, *a), _end(nodes, *b)]) for a, b in cables if a[0] in nodes and b[0] in nodes}
    top, hosts = set(), []
    for ln in topo["links"]:
        a, b = _end(nodes, ln["a"]["node"], ln["a"]["interface"]), _end(nodes, ln["b"]["node"], ln["b"]["interface"])
        if a[0] in infra and b[0] in infra:
            top.add(frozenset([a, b]))
        else:
            hosts.append((a, b))
    probs = []
    if cab - top:
        probs.append(f"Infrahub cables not in the lab topology: {sorted(sorted(x) for x in cab - top)[:4]}")
    if top - cab:
        probs.append(f"lab topology links without an Infrahub cable: {sorted(sorted(x) for x in top - cab)[:4]}")
    exp = {}
    for a, b in [tuple(sorted(x)) for x in cab] + hosts:
        for me, other in ((a, b), (b, a)):
            if me in exp:
                probs.append(f"port with two links: {me}")
            exp[me] = other
    return exp, probs, hosts


def parse_ceos_lldp(node: str, doc: dict) -> dict:
    out: dict = {}
    for e in (doc or {}).get("lldpNeighbors") or []:
        out.setdefault((node, norm_iface(e["port"])), set()).add((e.get("neighborDevice"), norm_iface(e.get("neighborPort") or "")))
    return out


def parse_lldpdu(hexdata: str) -> tuple[str | None, str | None]:
    """(system name, port id) of one LLDPDU (bytes after the ethertype)."""
    b, i, name, port = bytes.fromhex(hexdata), 0, None, None
    while i + 2 <= len(b):
        h = int.from_bytes(b[i:i + 2], "big")
        t, n = h >> 9, h & 0x1FF
        v = b[i + 2:i + 2 + n]
        if t == 0:
            break
        if t == 5:
            name = v.decode(errors="replace")
        elif t == 2 and v:
            port = v[1:].decode(errors="replace") if v[0] in (1, 5, 7) else v[1:].hex(":")
        i += 2 + n
    return name, port


def parse_capture(node: str, doc: dict) -> dict:
    """{(node, iface): {(sysname, port)}} of a capture reply {iface: [lldpdu hex, ...]}."""
    out: dict = {}
    for ifc, frames in (doc or {}).items():
        for f in frames:
            s, p = parse_lldpdu(f)
            if s:
                out.setdefault((node, ifc), set()).add((s, norm_iface(p or "")))
    return out


def lldp_report(exp: dict, obs: dict, kinds: dict[str, str]) -> list[dict]:
    """Ports whose observed neighbours differ from the expected peer. A port is checked when its peer sends LLDP (a
    cEOS); a cEOS port facing an FRR node must see nothing. A neighbour on a port with no expected link is reported."""
    rep = []
    for me, peer in sorted(exp.items()):
        if kinds[peer[0]] == CEOS:
            want = {(peer[0], norm_iface(peer[1]))}
        elif kinds[me[0]] == CEOS:
            want = set()
        else:
            continue                                     # FRR - FRR: no LLDP sender on either end
        have = obs.get(me, set())
        if have != want:
            rep.append({"node": me[0], "port": me[1], "expected": sorted(want), "observed": sorted(have)})
    for me, have in sorted(obs.items()):
        if me not in exp and kinds.get(me[0]) == CEOS and have and me[1] != MGMT_EOS_NAME:   # mgmt bridge: not a link
            rep.append({"node": me[0], "port": me[1], "expected": [], "observed": sorted(have)})
    return rep


def pick_miscable(topo: dict, role: str) -> tuple[str, list[tuple[str, str, str]]]:
    """(leaf, [(leaf port, host, host iface) x2]): the first cEOS of `role` (name order) with two host links whose hosts
    have one link each."""
    nodes = {n["name"]: n for n in topo["nodes"]}
    cnt: dict = {}
    for ln in topo["links"]:
        for e in (ln["a"], ln["b"]):
            cnt[e["node"]] = cnt.get(e["node"], 0) + 1
    for leaf in sorted(n for n, v in nodes.items() if v["kind"] == CEOS and (v.get("groups") or {}).get("role") == role):
        hl = []
        for ln in topo["links"]:
            for me, o in ((ln["a"], ln["b"]), (ln["b"], ln["a"])):
                if me["node"] == leaf and nodes[o["node"]]["kind"] == LINUX and cnt[o["node"]] == 1:
                    hl.append((norm_iface(me["interface"]), o["node"], o["interface"]))
        if len(hl) >= 2:
            return leaf, sorted(hl)[:2]
    raise ValueError(f"no {role} with two single-link hosts in the lab topology")


def lldp_interval(text: str) -> int:
    m = re.search(r"(?m)^LLDP transmit interval\s*:\s*(\d+) seconds", text)
    if not m:
        raise ValueError("no 'LLDP transmit interval' in show lldp")
    return int(m.group(1))


def link_state(text: str) -> dict:
    """{'peer_ifindex', 'master'} from `ip -o link show IFACE` ('2112: eth1@if2113: ... master bond0 ...')."""
    m = re.search(r"^\d+: [^@:]+@if(\d+):", text.strip())
    ma = re.search(r"\bmaster (\S+)", text)
    return {"peer_ifindex": int(m.group(1)) if m else None, "master": ma.group(1) if ma else None}


def lacp_partner(bonding: str, iface: str) -> bool:
    """/proc/net/bonding/<bond>: the slave section of `iface` has a non-zero partner MAC (LACP partner seen)."""
    sec = bonding.split(f"Slave Interface: {iface}\n", 1)
    if len(sec) < 2:
        return False
    part = sec[1].split("Slave Interface:", 1)[0]
    m = re.search(r"(?ms)details partner lacp pdu:.*?system mac address: ([0-9a-f:]{17})", part)
    return bool(m) and m.group(1) != "00:00:00:00:00:00"


def swap_script(pa: int, pb: int, ia: str, ib: str, ma: str | None, mb: str | None, tmp: str) -> str:
    """Shell for the helper container: move host A's `ia` into host B as `ib` and host B's `ib` into host A as `ia`,
    re-enslaved to each host's own bond master. Symmetric: the same script again restores the wiring."""
    ta, tb = f"{tmp}a", f"{tmp}b"
    A, B = f"nsenter -t {pa} -n ip link", f"nsenter -t {pb} -n ip link"
    s = ["set -e"]
    for X, i, t, p in ((A, ia, ta, pb), (B, ib, tb, pa)):
        s += [f"{X} set {i} nomaster || true", f"{X} set {i} down", f"{X} set {i} name {t}", f"{X} set {t} netns {p}"]
    s += [f"{B} set {ta} name {ib}", f"{A} set {tb} name {ia}"]
    for X, i, m in ((A, ia, ma), (B, ib, mb)):
        if m:
            s.append(f"{X} set {i} master {m}")
        s.append(f"{X} set {i} up")
    return "\n".join(s)


def cac3_judge(clean0: list, swapped: list | None, ports: set, clean1: list, restore: dict, probs: list) -> tuple[bool, str]:
    """swapped None = the miscable step did not run (a clean-check failure stops it)."""
    causes = list(probs)
    if clean0:
        causes.append(f"clean check before the miscable reports {len(clean0)} port(s): {clean0[:3]}")
    got = {(r["node"], r["port"]) for r in swapped or []}
    if swapped is None:
        causes.append("miscable step not run")
    elif got != ports:
        causes.append(f"miscable report {sorted(got)[:6]} != the swapped ports {sorted(ports)}")
    if not restore.get("ok"):
        causes.append(f"restore: {restore.get('error')}")
    if clean1:
        causes.append(f"clean check after the restore reports {len(clean1)} port(s): {clean1[:3]}")
    return not causes, "; ".join(causes)


# ---------------------------------------------------------------- live

CAPTURE = r"""
import json, select, socket, sys, time
s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3))
end, seen = time.time() + float(sys.argv[1]), {}
while True:
    left = end - time.time()
    if left <= 0 or not select.select([s], [], [], left)[0]:
        break
    d, a = s.recvfrom(65535)
    if a[2] != socket.PACKET_OUTGOING and d[12:14] == b"\x88\xcc":
        seen.setdefault(a[0], set()).add(d[14:].hex())
print(json.dumps({k: sorted(v) for k, v in seen.items()}))
"""


class Lab:
    def __init__(self, topo: dict, out: Path):
        from lab.fullab import failure_domain as F
        from lab.fullab.ops import SessionCli, ceos_roles, load_lab as ops_lab
        self.topo, self.out = topo, out
        self.olab = ops_lab()
        self.pre = self.olab["container_prefix"].format(lab_name=topo["lab_name"])
        self.kinds = {n["name"]: n["kind"] for n in topo["nodes"]}
        self.ceos = sorted(ceos_roles(topo))
        self.t = SessionCli(self.pre, self.ceos, timeout=self.olab["push_cli_timeout_s"])
        self.dk = F.Docker(self.pre, out / "raw" / "docker.jsonl")

    def observe(self, lab: dict, secs: float) -> dict:
        linux = sorted(n for n, k in self.kinds.items() if k == LINUX)

        def cap(n):
            return parse_capture(n, json.loads(self.dk.sh(n, f"python3 -c '{CAPTURE}' {secs}", timeout=int(secs) + 60)
                                               or "{}"))

        def ce(n):
            return parse_ceos_lldp(n, self.t.run(n, ["show lldp neighbors"])[0])
        obs: dict = {}
        with ThreadPoolExecutor(lab["cac3"]["capture_workers"]) as ex:
            for r in ex.map(cap, linux):
                obs.update(r)
        for n in self.ceos:          # read after the capture window: the cEOS tables hold the same 30 s of LLDP
            obs.update(ce(n))
        return obs

    def pid(self, n: str) -> int:
        p = subprocess.run(["docker", "inspect", "-f", "{{.State.Pid}}", self.pre + n], capture_output=True, text=True,
                           timeout=60)
        return int(p.stdout.strip())

    def helper(self, script: str) -> dict:
        img = self.topo["kinds"][LINUX]["image"]
        p = subprocess.run(["docker", "run", "--rm", "--privileged", "--pid=host", "--network", "none", "--entrypoint", "sh",
                            img, "-c", script], capture_output=True, text=True, timeout=120)
        return {"rc": p.returncode, "err": (p.stdout + p.stderr).strip()[-300:]}


def run_cac2(a, lab: dict) -> int:
    from lab.fullab import ops as O
    topo = json.loads(a.topology.read_text())
    L = Lab(topo, a.out)
    P, T = O.design_knobs(json.loads(a.design.read_text()))
    O.check_knobs(P, T, L.olab)
    booted = {n: c for n, c in O._configs(a.configs_dir).items() if n in L.ceos}
    base, merged, rev = (O._configs(a.cac2_dir / d) for d in ("base", "merged", "reverted"))
    info = json.loads((a.cac2_dir / "info.json").read_text())
    stop = cac2_precheck(base, rev, booted)
    if set(merged) != set(base):
        stop.append(f"merged/base device sets differ: {sorted(set(merged) ^ set(base))[:5]}")
    print(f"SUMMARY: CAC-2 lab: change {info.get('device')} {info.get('interface')}; affected {sorted(base)[:6]}; "
          f"precheck {'ok' if not stop else stop}")
    if stop:
        print(f"CAUSE CAC-2 lab: {'; '.join(stop)}"[:400])
        print("RESULT CAC-2 lab: FAIL")
        return 1
    affected = sorted(base)
    changed = sorted(n for n in affected if merged[n] != base[n])
    fab = O.Fabric(L.t, booted, topo, L.olab)
    i_base = O._intended(topo, booted)
    i_merged = {**i_base, **O._intended(topo, {**booted, **merged})}
    waves = O.plan_waves(topo, L.olab, affected)
    W = L.olab["max_workers"]
    st = lambda rep: dict(sorted(rep.node_status.items()))  # noqa: E731
    base_f, merged_f, frec, stop = cac2_intended(L.t, i_base, i_merged, changed, P, W, f"description {info['new']}")
    print(f"SUMMARY: CAC-2 lab platform filter: base {frec['base']}; merged {frec['merged']}")
    if stop:
        O._write(a.out, "cac2-lab.json", {"info": info, "changed": changed, "platform_filter": frec, "stop": stop})
        print(f"CAUSE CAC-2 lab: {'; '.join(stop)}"[:400])
        print("RESULT CAC-2 lab: FAIL")
        return 1
    seq = cac2_push(L.t, base_f, merged_f, affected, waves, L.ceos, P, T, fab.verify, W)
    m, r, rp, dry = seq["merged"], seq["revert"], seq["repush"], seq["dry"]
    fab_ok, fab_bad = fab.all_up(L.ceos)
    ok, why = cac2_judge(changed, affected, st(m), st(r), st(rp), st(dry), fab_ok)
    O._write(a.out, "cac2-lab.json", {"info": info, "changed": changed, "platform_filter": frec, "merged": st(m), "revert": st(r),
                                      "repush": st(rp), "dry_all": O.statuses(dry), "dry_diffs": dry_diffs(dry),
                                      "fabric_bad": fab_bad[:40],
                                      "messages": {n: x.message[:160] for n, x in {**m.results, **r.results}.items()}})
    print(f"SUMMARY: CAC-2 lab: merged push {O.statuses(m)}; revert push {O.statuses(r)}")
    print(f"SUMMARY: CAC-2 lab: repush {O.statuses(rp)}; dry-run all {len(L.ceos)} vs baseline: "
          f"{ {k: len(v) for k, v in O.statuses(dry).items()} }; fabric {'all Established' if fab_ok else fab_bad[:4]}")
    if not ok:
        dd = dry_diffs(dry)
        if dd:
            print(f"SUMMARY: CAC-2 lab dry-run diffs (cac2-lab.json dry_diffs): "
                  f"{ {n: v[:3] for n, v in list(dd.items())[:2]} }"[:300])
        print(f"CAUSE CAC-2 lab: {why}"[:400])
    print(f"RESULT CAC-2 lab: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def run_cac3(a, lab: dict) -> int:
    C = lab["cac3"]
    topo = json.loads(a.topology.read_text())
    cables = json.loads(a.cables.read_text())["cables"]
    L = Lab(topo, a.out)
    exp, probs, hosts = expected_links(topo, cables)
    secs = lldp_interval(L.t.run(L.ceos[0], ["show lldp"], "text")[0]["output"]) + C["capture_margin_s"]
    rec: dict = {"problems": probs, "capture_s": secs, "expected_ports": len(exp), "host_links": len(hosts)}
    clean0 = lldp_report(exp, L.observe(lab, secs), L.kinds)
    rec["clean_before"] = clean0
    swapped, ports, restore, clean1 = None, set(), {"ok": True, "error": None}, []
    checked = sum(1 for me, p in exp.items() if L.kinds[p[0]] == CEOS or L.kinds[me[0]] == CEOS)
    print(f"SUMMARY: CAC-3 expected {len(exp)} port ends ({len(hosts)} host links from the topology, the rest Infrahub "
          f"cables); checked {checked}; capture {secs} s; cabling problems {probs[:2] or 'none'}")
    print(f"SUMMARY: CAC-3 clean check: {len(clean0)} port(s) reported {[(r['node'], r['port']) for r in clean0][:4]}")
    if not a.no_miscable and not clean0 and not probs:
        leaf, hl = pick_miscable(topo, C["miscable_role"])
        (pa_port, ha, ia), (pb_port, hb, ib) = hl
        ports = {(ha, ia), (hb, ib)}
        before = {h: link_state(L.dk.sh(h, f"ip -o link show {i}")) for h, i in ((ha, ia), (hb, ib))}
        script = swap_script(L.pid(ha), L.pid(hb), ia, ib, before[ha]["master"], before[hb]["master"], C["tmp_prefix"])
        rec["miscable"] = {"leaf": leaf, "links": hl, "before": before}
        s1 = L.helper(script)
        try:
            if s1["rc"] != 0:
                raise RuntimeError(f"swap rc {s1['rc']}: {s1['err']}")
            swapped = lldp_report(exp, L.observe(lab, secs), L.kinds)
            print(f"SUMMARY: CAC-3 miscable (lab only): host ends of {leaf} {pa_port}-{ha} {ia} and {pb_port}-{hb} {ib} "
                  f"swapped; reported {[(r['node'], r['port'], r['observed']) for r in swapped][:4]}")
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as e:
            restore["error"] = f"{type(e).__name__}: {e}"[:200]
            swapped = []
        s2 = L.helper(script) if s1["rc"] == 0 else {"rc": 0, "err": "swap not applied"}
        end = time.monotonic() + C["restore_wait_s"]
        while True:
            after = {h: link_state(L.dk.sh(h, f"ip -o link show {i}", check=False)) for h, i in ((ha, ia), (hb, ib))}
            lacp = {h: lacp_partner(L.dk.sh(h, f"cat /proc/net/bonding/{before[h]['master']}", check=False), i)
                    if before[h]["master"] else True for h, i in ((ha, ia), (hb, ib))}
            if (after == before and all(lacp.values())) or time.monotonic() > end:
                break
            time.sleep(C["restore_poll_s"])
        rok = s2["rc"] == 0 and after == before and all(lacp.values()) and not restore["error"]
        restore = {"ok": rok, "error": restore["error"] or (None if rok else
                   f"swap back rc {s2['rc']} {s2['err'][:120]}; links {after} want {before}; LACP partner {lacp}"),
                   "after": after, "lacp": lacp}
        clean1 = lldp_report(exp, L.observe(lab, secs), L.kinds)
        print(f"SUMMARY: CAC-3 restore: links back {after == before}, LACP partner {lacp}; clean check after: "
              f"{len(clean1)} port(s) reported")
    elif a.no_miscable:
        swapped, ports = [], set()
    rec.update(swapped=swapped, restore=restore, clean_after=clean1)
    (a.out / "cac3.json").parent.mkdir(parents=True, exist_ok=True)
    (a.out / "cac3.json").write_text(json.dumps(rec, indent=1, default=str))
    ok, why = cac3_judge(clean0, swapped, ports, clean1, restore, probs)
    if not ok:
        print(f"CAUSE CAC-3: {why}"[:400])
    print(f"RESULT CAC-3: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("row", choices=["cac2", "cac3"])
    ap.add_argument("--lab", type=Path, default=LAB)
    ap.add_argument("--topology", type=Path, required=True)
    ap.add_argument("--configs-dir", type=Path)
    ap.add_argument("--cac2-dir", type=Path)
    ap.add_argument("--design", type=Path)
    ap.add_argument("--cables", type=Path)
    ap.add_argument("--no-miscable", action="store_true", help="CAC-3: the clean check only (no swap)")
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args(argv)
    tag = {"cac2": "CAC-2 lab", "cac3": "CAC-3"}[a.row]
    a.out.mkdir(parents=True, exist_ok=True)
    try:
        lab = load_lab(a.lab)
        if a.row == "cac2":
            if not (a.configs_dir and a.cac2_dir and a.design):
                raise ValueError("cac2 needs --configs-dir, --cac2-dir and --design")
            return run_cac2(a, lab)
        if not a.cables:
            raise ValueError("cac3 needs --cables")
        return run_cac3(a, lab)
    except (ValueError, KeyError, OSError, RuntimeError, subprocess.SubprocessError) as e:
        print(f"ERROR {type(e).__name__}: {e}"[:600], file=sys.stderr)
        print(f"CAUSE {tag}: {type(e).__name__}: {e}"[:300])
        print(f"RESULT {tag}: FAIL")
        return 2


if __name__ == "__main__":
    sys.exit(main())
