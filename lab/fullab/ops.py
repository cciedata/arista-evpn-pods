"""lab Day-2 operations rows OPS-1..OPS-4 on the cEOS lab, through lab/day2/push.py (configure session + commit timer).

  OPS-1  push to every lab cEOS in waves with commit-confirm. A dry-run first lists the nodes whose running config
         differs from the intended one; the push must give `pushed` on exactly those and `no-change` on the rest; a
         repush must give `no-change` on all; every fabric session with a lab peer Established afterwards.
  OPS-2  rollback: a change whose verify fails (the fabric uplinks of one leaf shut) is left unconfirmed, the commit
         timer runs out, EOS rolls back: the change was live, then no session holds a timer and the running config
         equals the one before; the leaf's fabric sessions come back.
  OPS-3  Infrahub end to end, lab side (the Infrahub side is lab/fullab/ops_infrahub.py on the Infrahub host): renders of the
         affected devices after the add and after the delete; the add goes to the changed devices only, a dry-run of
         every lab cEOS is then no-change, the two test hosts get the new VLAN and ping across pods; the delete renders
         equal the base renders, they are pushed, and a dry-run of every lab cEOS against the base is no-change.
  OPS-4  drift: a manual change (one description line) on one switch; a dry-run of every lab cEOS flags that switch only,
         with that line; a repush corrects it (dry-run no-change afterwards).

  python3 -m lab.fullab.ops ops1|ops2|ops4 --topology T --configs-dir R --design design.json --out OUT
  python3 -m lab.fullab.ops ops3 ... --add-dir A --del-dir D --info info.json
  python3 -m lab.fullab.ops renders-check --configs-dir R --add-dir A --del-dir D --info info.json
  python3 -m lab.fullab.ops preproof --container C --design design.json --out OUT   (one cEOS)

Intended config of a lab cEOS = the Infrahub render with the two lab edits (lab.fullab.bringup.lab_configs), i.e. the
startup-config the lab booted. Session prefix and commit timer: FabricDesign day2_session_prefix / day2_commit_timer, read from the design JSON (shape of out/design.json); a missing key fails the row, no default.
lab/fullab/ops_lab.yml holds lab knobs only. EOS access: docker exec Cli (SessionCli below).
Credentials: EOS_USERNAME, EOS_PASSWORD_HASH (the lab user line of the intended config). Output: SUMMARY: lines,
RESULT OPS-n: PASS|FAIL. Exit 0 only on PASS.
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
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lab.checks.intent import parse_config  # noqa: E402
from lab.day2.push import SESSION_RE, TIMER_RE, push_config  # noqa: E402
from lab.day2.waves import run_waves  # noqa: E402
from lab.eos_transport import CliTransport, TransportTimeout, UnknownNodeError, parse_ping_summary  # noqa: E402

LAB = Path(__file__).with_name("ops_lab.yml")
CEOS = "arista_ceos"
HASH_RE = re.compile(r"(secret sha512 )\S+")


def load_lab(path: Path = LAB) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


# ---------------------------------------------------------------- pure helpers

def timer_s(timer: str) -> int:
    h, m, s = (int(x) for x in timer.split(":"))
    return h * 3600 + m * 60 + s


DESIGN_KEYS = ("day2_session_prefix", "day2_commit_timer")     # FabricDesign


def design_knobs(design: dict) -> tuple[str, str]:
    """(session prefix, commit timer) from the FabricDesign JSON; a missing or empty key raises (row FAIL, no default)."""
    missing = [k for k in DESIGN_KEYS if not design.get(k)]
    if missing:
        raise ValueError(f"FabricDesign keys missing in the design JSON: {missing}")
    return str(design["day2_session_prefix"]), str(design["day2_commit_timer"])


def check_knobs(prefix: str, timer: str, lab: dict) -> None:
    """Session prefix / commit timer usable: push.py's own rules, and the timer must outlast the verify window (else a
    good change would roll back while verify still polls)."""
    if not SESSION_RE.fullmatch(prefix or ""):
        raise ValueError(f"bad session prefix {prefix!r}")
    if not TIMER_RE.fullmatch(timer or ""):
        raise ValueError(f"bad commit timer {timer!r}, want hh:mm:ss")
    need = lab["verify_settle_s"] + lab["verify_timeout_s"] + lab["timer_margin_s"]
    if timer_s(timer) <= need:
        raise ValueError(f"commit timer {timer} must exceed verify_settle_s + verify_timeout_s + timer_margin_s = {need} s")


def norm_running(text: str) -> list[str]:
    """Running config lines without comments and blank lines (EOS prints a time/command header as '!' comments)."""
    return [ln.rstrip() for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("!")]


def ceos_roles(topo: dict) -> dict[str, str]:
    return {n["name"]: (n.get("groups") or {}).get("role") for n in topo["nodes"] if n["kind"] == CEOS}


def plan_waves(topo: dict, lab: dict, only=None) -> list[list[str]]:
    """Push waves by Infrahub role (ops_lab.yml waves.roles, in order); canary = the first node alone. Every node must
    fall in a wave; `only` restricts the nodes (OPS-3: the changed devices)."""
    roles = ceos_roles(topo)
    names = sorted(roles) if only is None else sorted(only)
    unknown = [n for n in names if n not in roles]
    if unknown:
        raise ValueError(f"not lab cEOS nodes: {unknown}")
    waves, seen = [], set()
    for rs in lab["waves"]["roles"]:
        w = [n for n in names if roles[n] in rs and n not in seen]
        if w:
            waves.append(w)
            seen |= set(w)
    left = [n for n in names if n not in seen]
    if left:
        raise ValueError(f"nodes whose role is in no wave of ops_lab.yml: {[(n, roles[n]) for n in left]}")
    if lab["waves"].get("canary") and waves and len(waves[0]) > 1:
        waves = [[waves[0][0]], waves[0][1:], *waves[1:]]
    return waves


HUNK_RE = re.compile(r"^@@ [^@]* @@ ?(.*)$")


def block_of(text: str, line: str) -> str | None:
    """The unindented header line of the one block of `text` holding the indented `line` (None if absent or not unique)."""
    hits, head = set(), None
    for ln in text.splitlines():
        if ln and not ln[0].isspace():
            head = ln.strip()
        elif ln.strip() == line and head:
            hits.add(head)
    return hits.pop() if len(hits) == 1 else None


def diff_changes(diff: str, config: str | None = None) -> list[tuple[str | None, str, str]]:
    """[(section, '+'|'-', line)] of an EOS session diff. section = the nearest unindented line seen in the hunk
    (context or changed), else the hunk header's context text (`@@ ... @@ interface X`), else, with `config` (the
    session side, i.e. the intended config), the block holding the hunk's indented '+' line; a '-' line takes the section
    of the hunk it is in. Seen in the lab: EOS printed the Loopback0 description pair without its 'interface' line (section None)."""
    hunks, cur = [], None
    for ln in diff.splitlines():
        m = HUNK_RE.match(ln)
        if m:
            cur = {"ctx": m.group(1).strip() or None, "rows": []}
            hunks.append(cur)
            continue
        if not ln or ln.startswith(("+++", "---")) or ln[0] not in "+- ":
            continue
        if cur is None:
            cur = {"ctx": None, "rows": []}
            hunks.append(cur)
        sign, body = ln[0], ln[1:]
        if not body.strip() or body.strip() == "!":
            continue
        cur["rows"].append((sign, body))
    out = []
    for h in hunks:
        section = h["ctx"]
        if config is not None and section is None and h["rows"] and h["rows"][0][1][:1].isspace():
            section = next((block_of(config, b.strip()) for sg, b in h["rows"] if sg == "+" and b[:1].isspace()), None)
        for sign, body in h["rows"]:
            if not body[0].isspace():
                section = body.strip()
            if sign in "+-":
                out.append((section, sign, body.strip()))
    return out


def one_line_change(changes, section: str, removed: str) -> bool:
    """True when the changes are that one config line: `removed` taken out of `section`, at most its replacement put in
    (a -/+ pair of the same command keyword in the same section), nothing else."""
    if not changes or any(s != section for s, _, _ in changes):
        return False
    key = removed.split()[0]
    minus = [b for _, sg, b in changes if sg == "-"]
    plus = [b for _, sg, b in changes if sg == "+"]
    return minus == [removed] and len(plus) <= 1 and all(b.split()[0] == key for b in plus)


def shut_ifaces(text: str, ifaces) -> str:
    """The config with each listed interface shut ('no shutdown' -> 'shutdown', or 'shutdown' added)."""
    want, out, cur, done = set(ifaces), [], None, set()
    for ln in text.splitlines():
        if ln and not ln[0].isspace():
            cur = ln.split()[1] if ln.startswith("interface ") and len(ln.split()) > 1 else None
            out.append(ln)
            if cur in want:
                out.append("   shutdown")
                done.add(cur)
            continue
        if cur in want and ln.strip() in ("no shutdown", "shutdown"):
            continue
        out.append(ln)
    missing = sorted(want - done)
    if missing:
        raise ValueError(f"interfaces not in the config: {missing}")
    return "\n".join(out) + "\n"


def uplinks(text: str) -> list[str]:
    """Fabric uplinks of a rendered leaf: enabled routed IPv6-unnumbered Ethernet ports (intent.parse_config)."""
    up = parse_config(text)["routed_ifaces"]
    if not up:
        raise ValueError("no fabric uplink in the config")
    return up


def drift_cmds(text: str, desc: str) -> tuple[str, list[str]]:
    """(interface, commands) of the OPS-4 manual change: `description <desc>` on the first Loopback of the config."""
    m = re.search(r"(?m)^interface (Loopback\d+)$", text)
    if not m:
        raise ValueError("no Loopback interface in the config for the drift line")
    return m.group(1), ["configure", f"interface {m.group(1)}", f"description {desc}", "end"]


def ops3_renders(base: dict, add: dict, dele: dict, vlan: int, pre: dict | None = None) -> tuple[list[str], bool, list[str]]:
    """(lines, ok, changed): the add renders differ from the base on >= 1 device, each changed one carries `vlan N`;
    every device rendered after the add is rendered after the delete and equals its base render (clean removal)."""
    missing = sorted(n for n in set(add) | set(dele) if n not in base)
    changed = sorted(n for n in add if n in base and add[n] != base[n])
    no_vlan = [n for n in changed if not re.search(rf"(?m)^vlan {vlan}$", add[n])]
    not_del = sorted(set(add) - set(dele))
    del_diff = sorted(n for n in dele if n in base and dele[n] != base[n])
    pre_diff = sorted(n for n in (pre or {}) if pre[n] != base.get(n))
    ok = bool(changed) and not missing and not no_vlan and not not_del and not del_diff and not pre_diff
    lines = [f"SUMMARY: OPS-3 renders: Infrahub before the add == lab base renders: {not pre_diff} {pre_diff[:5]}",f"SUMMARY: OPS-3 renders: {len(add)} rendered after the add, {len(changed)} changed {changed[:12]}",
             f"SUMMARY: OPS-3 renders: without vlan {vlan}: {no_vlan[:5]}; not in base: {missing[:5]}; "
             f"not re-rendered after the delete: {not_del[:5]}; delete render != base: {del_diff[:5]}",
             f"RESULT OPS-3 renders: {'PASS' if ok else 'FAIL'}"]
    return lines, ok, changed


def ops3_hosts(topo: dict, add_cfgs: dict, vlan: int, flab: dict) -> list[dict]:
    """The two failure-domain test hosts (groups.role = host_role, two pods) on the new VLAN: address = SVI subnet
    network + host_offset, gateway = the leaf SVI, bond when the leaf port is a LACP member (failure_domain.host_setup)."""
    from lab.fullab import failure_domain as F
    hosts = sorted(n["name"] for n in topo["nodes"] if n["kind"] == "linux"
                   and (n.get("groups") or {}).get("role") == flab["host_role"])
    pods = {n["name"]: (n.get("groups") or {}).get("pod") for n in topo["nodes"]}
    if len(hosts) != 2 or len({pods[h] for h in hosts}) != 2:
        raise ValueError(f"want two test hosts in two pods, topology has {[(h, pods[h]) for h in hosts]}")
    out = []
    for h in hosts:
        leaf, liface, hiface = F._host_attach(topo, h)
        if leaf not in add_cfgs:
            raise ValueError(f"{leaf} (leaf of {h}) has no render after the add")
        f = F.leaf_facts(add_cfgs[leaf])
        svi = f["svi"].get(vlan)
        if not svi:
            raise ValueError(f"{leaf}: no SVI for VLAN {vlan} after the add")
        mem = f["members"].get(liface)
        port = mem["pc"] if mem else liface
        if vlan not in f["trunk"].get(port, []):
            raise ValueError(f"{leaf} {port}: VLAN {vlan} not allowed towards {h}")
        net = ipaddress.ip_interface(svi["cidr"]).network
        bond = flab["host_bond"] if mem else None
        out.append({"name": h, "pod": pods[h], "leaf": leaf, "iface": hiface, "lacp": bool(mem), "bond": bond,
                    "vlan": vlan, "dev": f"{bond or hiface}.{vlan}", "ip": F._offset(svi["cidr"], flab["host_offset"]),
                    "prefixlen": net.prefixlen, "gw": svi["cidr"].split("/")[0], "subnet": str(net), "vrf": svi["vrf"]})
    if out[0]["subnet"] == out[1]["subnet"] or out[0]["vrf"] != out[1]["vrf"]:
        raise ValueError(f"host subnets must differ and share one VRF: {[(h['subnet'], h['vrf']) for h in out]}")
    return out


# ---------------------------------------------------------------- EOS access

COMMENT_RE = re.compile(r"^\s*!.*\S.*$")   # '! Command: show running-config', '! device: ...'; a bare '!' is kept


def script_lines(cmds: list) -> list[tuple[str, int | None]]:
    """(Cli script line, index of the cmds element it came from) as SessionCli sends them: '! text' comment lines left
    out, a {'cmd', 'input'} element (RCF code block) expanded to its lines (index None for its input lines)."""
    out = []
    for i, c in enumerate(cmds):
        if isinstance(c, str):
            if not COMMENT_RE.match(c):
                out.append((c, i))
        else:
            out.append((c["cmd"], i))
            out += [(ln, None) for ln in c["input"].splitlines()]
    return out


UNSUPPORTED_RE = re.compile(r"% Unavailable command \(not supported on this hardware platform\) at line (\d+)")
ERROR_AT_RE = re.compile(r"(% [^%\n]*?) at line (\d+)")
PLATFORM_NOTE = "not supported on cEOS (lab)"


def unsupported_lines(t, node: str, text: str, prefix: str, tries: int = 3) -> tuple[str, list[str], list[str]]:
    """(config to push, removed lines, other errors) for one switch, read from the switch itself:
    the config is loaded into a probe session that is aborted (nothing committed); every line the switch answers
    '% Unavailable command (not supported on this hardware platform) at line N' for is removed, only that occurrence,
    and the probe repeats until the switch reports none (at most `tries`). Any other '%' error is returned, not removed,
    so the push still fails on it. A switch that reports nothing gets the full config."""
    from lab.day2.push import intended_lines, load_commands
    lines = intended_lines(text)
    removed: list[str] = []
    for k in range(tries):
        cmds = load_commands(lines)
        head = [f"configure session {prefix}-probe-{k}", "rollback clean-config"]
        sl = script_lines([*head, *cmds, "abort"])
        reply = t.probe(node, [*head, *cmds, "abort"])
        bad_n = sorted({int(m.group(1)) for m in UNSUPPORTED_RE.finditer(reply)})
        other = [f"{m.group(1).strip()} at line {m.group(2)}: {sl[int(m.group(2)) - 1][0].strip() if 0 < int(m.group(2)) <= len(sl) else '?'}"
                 for m in ERROR_AT_RE.finditer(reply) if not UNSUPPORTED_RE.match(m.group(0))]
        if not bad_n:
            return "\n".join(lines) + "\n", removed, other
        drop = set()
        for n in bad_n:
            if not 0 < n <= len(sl) or sl[n - 1][1] is None or sl[n - 1][1] < len(head):
                return "\n".join(lines) + "\n", removed, other + [f"unsupported at line {n}: not a config line of the push"]
            drop.add(sl[n - 1][1] - len(head))
        flat = [c for c in cmds]
        keep, gone = [], []
        for i, c in enumerate(flat):
            (gone if i in drop else keep).append(c)
        removed += [g.strip() for g in gone if isinstance(g, str)]
        lines = [x for c in keep for x in ([c] if isinstance(c, str) else [c["cmd"], *c["input"].rstrip("\n").splitlines()])]
    return "\n".join(lines) + "\n", removed, ["unsupported lines still reported after " + str(tries) + " probes"]


def platform_filter(t, intended: dict, prefix: str, workers: int) -> tuple[dict, dict, dict]:
    """unsupported_lines on every node in parallel: (filtered intended, {node: removed lines}, {node: other errors})."""
    from concurrent.futures import ThreadPoolExecutor

    def one(n):
        try:
            return n, unsupported_lines(t, n, intended[n], prefix)
        except Exception as e:  # noqa: BLE001 - recorded as that node's error; its config stays unfiltered
            return n, (intended[n], [], [f"probe failed: {type(e).__name__}: {e}"[:200]])
    with ThreadPoolExecutor(max(1, workers)) as ex:
        res = dict(ex.map(one, sorted(intended)))
    return ({n: r[0] for n, r in res.items()}, {n: r[1] for n, r in res.items() if r[1]},
            {n: r[2] for n, r in res.items() if r[2]})


def filter_summary(removed: dict, other: dict) -> str:
    c = {}
    for ls in removed.values():
        for ln in ls:
            k = " ".join(ln.split()[:2])
            c[k] = c.get(k, 0) + 1
    return (f"{PLATFORM_NOTE}: {sum(map(len, removed.values()))} line(s) on {len(removed)} switch(es) {dict(sorted(c.items()))}"
            + (f"; probe errors on {sorted(other)[:4]}: {next(iter(other.values()))[:1]}" if other else ""))


def established_pick(candidates, fab) -> tuple[str, list[str]]:
    """The first candidate whose fabric sessions are all Established now; (node, skipped candidates)."""
    skipped = []
    for n in candidates:
        if not fab.bad([n]):
            return n, skipped
        skipped.append(n)
    raise ValueError(f"no candidate with every fabric session Established: {skipped[:8]}")


class SessionCli(CliTransport):
    """CliTransport for push.py: any command list that starts with `configure` (configure session <name> ...,
    `configure session <name> commit|abort`, a plain configure) runs as ONE docker exec Cli script. CliTransport alone
    runs a list as one script only when an element is exactly `configure`; each `configure session ...` line would run
    by itself with `| json`, so the session would never get its config lines. Comment lines with text ('! Command: ...',
    the header of show running-config) are not sent: docker exec Cli on cEOS 4.36.2F answered '% Invalid input' for
    them, eAPI ignores them, and a comment is never config (the session diff is unchanged)."""

    def run(self, node: str, cmds: list, fmt: str = "json") -> list:
        first = cmds[0] if cmds and isinstance(cmds[0], str) else ""
        if not first.strip().startswith("configure"):
            return super().run(node, cmds, fmt)
        if node not in self.nodes:
            raise UnknownNodeError(f"unknown node {node!r}")
        self._cli(node, "\n".join(l for l, _ in script_lines(cmds)))
        return [{} if fmt == "json" else {"output": ""} for _ in cmds]

    def probe(self, node: str, cmds: list) -> str:
        """Run a configure script and return the whole Cli reply (every '%' line), raising only on a docker failure."""
        if node not in self.nodes:
            raise UnknownNodeError(f"unknown node {node!r}")
        rc, out, err = self._exec(self.prefix + node, ["Cli", "-p", "15", "-c", "\n".join(l for l, _ in script_lines(cmds))],
                                  self.timeout)
        self.log_call({"node": node, "cli": "probe session (aborted)", "rc": rc, "stderr": err[:500]})
        if rc == 124:
            raise TransportTimeout(f"{node}: docker exec Cli over {self.timeout} s: probe session")
        return out + err


def running(t, node: str) -> str:
    return t.run(node, ["show running-config"], "text")[0]["output"]


def timer_session(t, node: str) -> str:
    return str(t.run(node, ["show configuration sessions"], "json")[0].get("commitTimerSessionName") or "")


def push_all(t, intended: dict, waves, prefix: str, timer: str, verify, dry_run: bool, workers: int):
    def one(n):
        return push_config(t, n, intended[n], session_name=prefix, commit_timer=timer, verify=verify, dry_run=dry_run)
    return run_waves(waves, one, workers)


def statuses(rep) -> dict[str, list[str]]:
    by: dict[str, list[str]] = {}
    for n, s in sorted(rep.node_status.items()):
        by.setdefault(s, []).append(n)
    return by


class Fabric:
    """Fabric sessions with a lab peer (lab.fullab.bringup.fabric_checks over the base renders), read by docker exec Cli."""

    def __init__(self, t, configs: dict, topo: dict, lab: dict, sleep=time.sleep, now=time.monotonic):
        from lab.checks.intent import build_intent
        from lab.fullab.bringup import fabric_checks
        present, _ = fabric_checks(configs, topo)
        self.by: dict[str, list] = {}
        for c in present:
            self.by.setdefault(c["node"], []).append(c)
        self.intent = build_intent({n: configs[n] for n in ceos_roles(topo)})
        self.t, self.lab, self.sleep, self.now = t, lab, sleep, now

    def bad(self, nodes) -> list[str]:
        from lab.checks.eos_checks import check_device
        out = []
        for n in nodes:
            out += [f"{r['id']} {r['result']}" for r in check_device(self.t, n, self.by.get(n, []), self.intent[n])
                    if r["result"] != "PASS"]
        return out

    def wait(self, nodes, timeout: float, poll: float, settle: float = 0) -> tuple[bool, list[str]]:
        if settle:
            self.sleep(settle)
        t0 = self.now()
        while True:
            bad = self.bad(nodes)
            if not bad or self.now() - t0 >= timeout:
                return not bad, bad
            self.sleep(poll)

    def verify(self, node: str) -> bool:
        L = self.lab
        return self.wait([node], L["verify_timeout_s"], L["verify_poll_s"], L["verify_settle_s"])[0]

    def all_up(self, nodes) -> tuple[bool, list[str]]:
        return self.wait(nodes, self.lab["fabric_timeout_s"], self.lab["fabric_poll_s"])


# ---------------------------------------------------------------- rows (transport and callables injected)

def ops1(t, intended: dict, waves, prefix, timer, verify, fabric_up, workers, seed_desc: str) -> tuple[list[str], bool, dict]:
    """Seed: one manual description line on the first node of every wave, so the push has a known change per wave
    (the lab booted the intended configs). PASS: dry-run differs on the seeded nodes (and maybe others), push = pushed
    on exactly the dry-run set and no-change elsewhere, repush = no-change on all, fabric Established."""
    nodes = [n for w in waves for n in w]
    seeded = sorted(w[0] for w in waves)
    for n in seeded:
        t.run(n, drift_cmds(intended[n], seed_desc)[1])
    pre = push_all(t, intended, [nodes], prefix, timer, verify, True, workers)
    differ = sorted(n for n in nodes if pre.node_status[n] == "dry-run")
    pre_bad = sorted(n for n in nodes if pre.node_status[n] not in ("dry-run", "no-change"))
    push = push_all(t, intended, waves, prefix, timer, verify, False, workers)
    pushed = sorted(n for n, s in push.node_status.items() if s == "pushed")
    bad = sorted(n for n, s in push.node_status.items() if s not in ("pushed", "no-change"))
    rep = push_all(t, intended, waves, prefix, timer, verify, False, workers)
    re_bad = sorted(n for n, s in rep.node_status.items() if s != "no-change")
    fab_ok, fab_bad = fabric_up(nodes)
    ok = (bool(nodes) and not pre_bad and not bad and set(seeded) <= set(differ) and pushed == differ and not re_bad
          and fab_ok)
    msg = {n: r.message[:160] for n, r in {**push.results, **rep.results}.items() if r.status not in ("pushed", "no-change")}
    lines = [f"SUMMARY: OPS-1 waves {[len(w) for w in waves]} ({len(nodes)} nodes); seeded {seeded}; dry-run: {len(differ)} differ {differ[:8]}, "
             f"errors {pre_bad[:5]}",
             f"SUMMARY: OPS-1 push: pushed {len(pushed)}, no-change {len(statuses(push).get('no-change', []))}, other {bad[:5]}; "
             f"pushed == dry-run differ: {pushed == differ}; stopped wave {push.stopped_wave}",
             f"SUMMARY: OPS-1 repush: no-change {len(nodes) - len(re_bad)}/{len(nodes)}; not no-change {re_bad[:5]}",
             f"SUMMARY: OPS-1 fabric after: {'all Established' if fab_ok else fab_bad[:5]}; messages {dict(list(msg.items())[:3])}",
             f"RESULT OPS-1: {'PASS' if ok else 'FAIL'}"]
    return lines, ok, {"waves": waves, "seeded": seeded, "dry_run": statuses(pre), "push": statuses(push), "repush": statuses(rep),
                       "fabric_bad": fab_bad[:80], "messages": msg}


def ops2(t, node, bad_text, prefix, timer, verify, node_up, lab, sleep=time.sleep, now=time.monotonic):
    before = norm_running(running(t, node))
    r = push_config(t, node, bad_text, session_name=prefix, commit_timer=timer, verify=verify, dry_run=False)
    live = norm_running(running(t, node))
    pending = timer_session(t, node)
    applied = live != before and bool(r.session) and pending == r.session
    deadline = now() + timer_s(timer) + lab["rollback_wait_s"]
    while pending and now() < deadline:
        sleep(lab["verify_poll_s"])
        pending = timer_session(t, node)
    after = norm_running(running(t, node))
    same = after == before
    up_ok, up_bad = node_up(node)
    ok = r.status == "rolled-back-pending" and applied and not pending and same and up_ok
    d = [ln for ln in difflib.unified_diff(before, after, lineterm="", n=0) if ln[:1] in "+-" and ln[:3] not in ("+++", "---")]
    lines = [f"SUMMARY: OPS-2 {node}: push {r.status} ({r.message[:120]})",
             f"SUMMARY: OPS-2 change live while the timer ran: {applied}; timer session after the wait: {pending or 'none'}",
             f"SUMMARY: OPS-2 running == before: {same} {d[:4]}; node fabric after: {'Established' if up_ok else up_bad[:4]}",
             f"RESULT OPS-2: {'PASS' if ok else 'FAIL'}"]
    return lines, ok, {"node": node, "status": r.status, "message": r.message, "session": r.session,
                       "applied": applied, "pending_after": pending, "same": same, "diff_after": d[:40], "up_bad": up_bad[:40]}


def ops4(t, intended: dict, nodes, node, desc, prefix, timer, verify, workers):
    pre = push_all(t, intended, [nodes], prefix, timer, verify, True, workers)
    pre_drift = sorted(n for n in nodes if pre.node_status[n] == "dry-run")
    lo, cmds = drift_cmds(intended[node], desc)
    t.run(node, cmds)
    det = push_all(t, intended, [nodes], prefix, timer, verify, True, workers)
    flagged = sorted(n for n in nodes if det.node_status[n] == "dry-run")
    errors = {n: f"{r.status}: {r.message[:120]}" for rep in (pre, det) for n, r in rep.results.items()
              if r.status not in ("dry-run", "no-change")}
    ch = diff_changes(det.results[node].diff, intended[node]) if node in det.results else []
    that_line = one_line_change(ch, f"interface {lo}", f"description {desc}")
    fix = push_config(t, node, intended[node], session_name=prefix, commit_timer=timer, verify=verify, dry_run=False)
    post = push_config(t, node, intended[node], session_name=prefix, commit_timer=timer, verify=verify, dry_run=True)
    gone = f"description {desc}" not in running(t, node)
    ok = (not errors and not pre_drift and flagged == [node] and that_line and fix.status == "pushed"
          and post.status == "no-change" and gone)
    lines = [f"SUMMARY: OPS-4 before the change: drift on {pre_drift[:5] or 'none'} of {len(nodes)}; dry-run errors "
             f"{dict(list(errors.items())[:2]) or 'none'}",
             f"SUMMARY: OPS-4 manual change on {node} interface {lo}; flagged {flagged[:5]}; diff lines {ch[:4]}",
             f"SUMMARY: OPS-4 that switch only: {flagged == [node]}; that line only: {that_line}",
             f"SUMMARY: OPS-4 repush {fix.status}; dry-run after {post.status}; drift line gone: {gone}",
             f"RESULT OPS-4: {'PASS' if ok else 'FAIL'}"]
    return lines, ok, {"node": node, "pre_drift": pre_drift, "flagged": flagged, "errors": errors, "changes": ch,
                       "fix": fix.status, "post": post.status, "gone": gone}


def ops3(t, dk, base_int: dict, add_int: dict, changed, waves, hosts, prefix, timer, verify, fabric_up, lab, flab,
         workers, sleep=time.sleep, now=time.monotonic):
    """base_int / add_int: intended configs of every lab cEOS before / after the add (add_int = base_int except on the
    changed devices). The delete is pushed as the base configs of the changed devices (their delete renders equal the
    base renders, checked by ops3_renders before this runs)."""
    from lab.fullab import failure_domain as F
    nodes = sorted(base_int)
    add = push_all(t, add_int, waves, prefix, timer, verify, False, workers)
    add_bad = sorted(n for n in changed if add.node_status.get(n) != "pushed")
    dry_add = push_all(t, add_int, [nodes], prefix, timer, verify, True, workers)
    add_drift = sorted(n for n in nodes if dry_add.node_status[n] != "no-change")
    L, ping_ok, ping, err = lab["ops3"], False, None, ""
    a, b = hosts
    try:
        hl = {**flab, "host_prep": []}
        F.host_setup(dk, a, b["subnet"], hl)
        F.host_setup(dk, b, a["subnet"], hl)
        deadline = now() + L["ping_timeout_s"]
        while True:
            out = dk.sh(a["name"], f"ping -c {L['ping_count']} -w {L['ping_count'] + 5} {b['ip']}", check=False,
                        timeout=L["ping_count"] + 30)
            ping = parse_ping_summary(out)
            ping_ok = bool(ping) and ping[0] > 0 and ping[1] == ping[0]
            if ping_ok or now() >= deadline:
                break
            sleep(lab["verify_poll_s"])
    except (RuntimeError, OSError) as e:
        err = f"{type(e).__name__}: {e}"[:300]
    dele = push_all(t, base_int, plan_subset(waves, changed), prefix, timer, verify, False, workers)
    del_bad = sorted(n for n in changed if dele.node_status.get(n) != "pushed")
    for h in hosts:
        try:
            dk.sh(h["name"], f"ip link del {h['dev']}", check=False)
        except (RuntimeError, OSError):
            pass
    dry_del = push_all(t, base_int, [nodes], prefix, timer, verify, True, workers)
    del_drift = sorted(n for n in nodes if dry_del.node_status[n] != "no-change")
    fab_ok, fab_bad = fabric_up(nodes)
    touched = sorted(set(add.node_status) | set(dele.node_status))
    only = touched == sorted(changed)
    ok = not add_bad and not add_drift and ping_ok and not del_bad and not del_drift and fab_ok and only and not err
    lines = [f"SUMMARY: OPS-3 add pushed to {len(changed)} changed device(s) only ({only}); not pushed {add_bad[:5]}; "
             f"dry-run all after the add: not no-change {add_drift[:5]}",
             f"SUMMARY: OPS-3 ping {a['name']} {a['ip']} -> {b['name']} {b['ip']} (VLAN {a['vlan']}, VRF {a['vrf']}): {ping} "
             f"{'PASS' if ping_ok else 'FAIL'} {err}",
             f"SUMMARY: OPS-3 delete pushed: not pushed {del_bad[:5]}; dry-run all vs base: not no-change {del_drift[:5]}; "
             f"fabric {'all Established' if fab_ok else fab_bad[:4]}",
             f"RESULT OPS-3: {'PASS' if ok else 'FAIL'}"]
    return lines, ok, {"changed": changed, "add": statuses(add), "dry_add": statuses(dry_add), "ping": ping,
                       "hosts": hosts, "delete": statuses(dele), "dry_del": statuses(dry_del), "error": err,
                       "fabric_bad": fab_bad[:80]}


def plan_subset(waves, nodes) -> list[list[str]]:
    keep = set(nodes)
    return [w2 for w2 in ([n for n in w if n in keep] for w in waves) if w2]


# ---------------------------------------------------------------- CLI

def _configs(d: Path) -> dict[str, str]:
    return {p.stem: p.read_text() for p in sorted(Path(d).glob("*.cfg"))}


def _write(out: Path, name: str, doc) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / name).write_text(HASH_RE.sub(r"\1<hash>", json.dumps(doc, indent=1, default=str)))


def _intended(topo: dict, configs: dict) -> dict[str, str]:
    from lab.fullab.bringup import lab_configs
    return lab_configs(topo, configs, os.environ["EOS_USERNAME"], os.environ["EOS_PASSWORD_HASH"])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("row", choices=["ops1", "ops2", "ops3", "ops4", "renders-check", "preproof"])
    ap.add_argument("--lab", type=Path, default=LAB)
    ap.add_argument("--topology", type=Path)
    ap.add_argument("--configs-dir", type=Path)
    ap.add_argument("--add-dir", type=Path)
    ap.add_argument("--del-dir", type=Path)
    ap.add_argument("--pre-dir", type=Path, help="OPS-3: renders of the affected devices before the add (must equal the base)")
    ap.add_argument("--info", type=Path)
    ap.add_argument("--container")
    ap.add_argument("--render", type=Path, help="preproof: a render with RCF code blocks, pushed last")
    ap.add_argument("--out", type=Path)
    ap.add_argument("--design", type=Path, help="FabricDesign JSON (shape of out/design.json)")
    a = ap.parse_args(argv)
    lab = load_lab(a.lab)
    tag = {"renders-check": "OPS-3 renders", "preproof": "preproof"}.get(a.row, a.row.upper().replace("OPS", "OPS-"))
    try:
        if a.row == "renders-check":
            info = json.loads(a.info.read_text())
            lines, ok, _ = ops3_renders(_configs(a.configs_dir), _configs(a.add_dir), _configs(a.del_dir), info["vlan"],
                                        _configs(a.pre_dir) if a.pre_dir else None)
            print("\n".join(lines))
            return 0 if ok else 1
        if a.design is None:
            raise ValueError("--design is required")
        P, T = design_knobs(json.loads(a.design.read_text()))
        check_knobs(P, T, lab)
        W = lab["max_workers"]
        if a.row == "preproof":
            return preproof(a.container, a.out, P, T, lab, render=a.render)
        topo = json.loads(a.topology.read_text())
        roles = ceos_roles(topo)
        configs = {n: c for n, c in _configs(a.configs_dir).items() if n in roles}
        t = SessionCli(lab["container_prefix"].format(lab_name=topo["lab_name"]), list(roles), timeout=lab["push_cli_timeout_s"])
        fab = Fabric(t, configs, topo, lab)
        intended, removed, perr = platform_filter(t, _intended(topo, configs), P, W)
        fl = filter_summary(removed, perr)
        print(f"SUMMARY: {fl}")
        if perr:
            raise ValueError(f"platform probe errors (not removed): {dict(list(perr.items())[:3])}")
        if a.row == "ops1":
            lines, ok, rec = ops1(t, intended, plan_waves(topo, lab), P, T, fab.verify, fab.all_up, W, lab["seed_description"])
        elif a.row == "ops2":       # target: the last leaf (name order) whose fabric sessions are all Established now
            node, skipped = established_pick(sorted((n for n, r in roles.items() if r == lab["rollback_role"]), reverse=True), fab)
            print(f"SUMMARY: OPS-2 target {node}; skipped (a fabric session not Established before the row): {skipped}")
            bad = shut_ifaces(intended[node], uplinks(configs[node]))
            lines, ok, rec = ops2(t, node, bad, P, T, fab.verify, lambda n: fab.all_up([n]), lab)
        elif a.row == "ops4":
            node = sorted(n for n, r in roles.items() if r == lab["drift_role"])[0]
            lines, ok, rec = ops4(t, intended, sorted(roles), node, lab["drift_description"], P, T, fab.verify, W)
        else:
            from lab.fullab import failure_domain as F
            info = json.loads(a.info.read_text())
            add_r, del_r = _configs(a.add_dir), _configs(a.del_dir)
            rl, rok, changed = ops3_renders(configs, add_r, del_r, info["vlan"], _configs(a.pre_dir) if a.pre_dir else None)
            print("\n".join(rl))
            if not rok:
                print("RESULT OPS-3: FAIL")
                return 1
            flab = F.load_lab()
            hosts = ops3_hosts(topo, {**configs, **add_r}, info["vlan"], flab)
            add_new, rem_add, perr_add = platform_filter(t, {n: _intended(topo, {**configs, **add_r})[n] for n in changed}, P, W)
            if perr_add:
                raise ValueError(f"platform probe errors on the add configs (not removed): {dict(list(perr_add.items())[:3])}")
            add_int = {**intended, **add_new}
            print(f"SUMMARY: OPS-3 add configs: {filter_summary(rem_add, {})}")
            dk = F.Docker(lab["container_prefix"].format(lab_name=topo["lab_name"]), a.out / "docker.jsonl")
            lines, ok, rec = ops3(t, dk, intended, add_int, changed, plan_waves(topo, lab, changed), hosts, P, T,
                                  fab.verify, fab.all_up, lab, flab, W)
            rec["info"] = info
        rec["platform_filter"] = {"note": PLATFORM_NOTE, "removed": removed}
        if a.row == "ops2":
            rec["skipped_targets"] = skipped
        _write(a.out, f"{a.row}.json", rec)
        print("\n".join(lines))
        return 0 if ok else 1
    except (ValueError, KeyError, OSError) as e:
        print(f"ERROR {type(e).__name__}: {e}"[:600], file=sys.stderr)
        print(f"RESULT {tag}: FAIL")
        return 2


ACCESS = re.compile(r"^(__VAULT_INCLUDE_[A-Z_]+__$|username |aaa |tacacs-server |radius-server |enable |interface Management|"
                    r"management api |ip route vrf MGMT |management ssh$)")   # as lib/day2_cfg_live.py


def probe_intended(render: str, run_text: str, keep_iface: str | None = None) -> str:
    """A rendered config for the one-cEOS probe: the render's access sections replaced by the probe's own, plus
    the probe's own block of keep_iface (its data port) when given."""
    body, skip = [], False
    for ln in render.splitlines():
        if ln and not ln[0].isspace():
            skip = bool(ACCESS.match(ln))
            if ln.strip() == "end":
                continue
        if not skip:
            body.append(ln)
    probe, keep = [], False
    for ln in run_text.splitlines():
        if ln and not ln[0].isspace():
            keep = bool(re.match(r"^(username |aaa |interface Management0|management api http-commands)", ln)) or \
                bool(keep_iface) and ln.strip() == f"interface {keep_iface}"
        if keep:
            probe.append(ln)
    return "\n".join(body + probe) + "\nend\n"


def render_push(t, node: str, render_text: str, prefix: str, timer: str) -> dict:
    """A full render (RCF code blocks included) through SessionCli: push, then repush (want no-change)."""
    from lab.day2.push import CODE_RE

    def alive(n) -> bool:
        return bool(t.run(n, ["show version"])[0].get("version"))
    text = probe_intended(render_text, running(t, node))
    r1 = push_config(t, node, text, session_name=prefix, commit_timer=timer, verify=alive, dry_run=False)
    r2 = push_config(t, node, text, session_name=prefix, commit_timer=timer, verify=alive, dry_run=False)
    return {"push": r1.status, "repush": r2.status, "message": (r1.message + " | " + r2.message)[:300],
            "repush_diff": r2.diff[:800], "code_blocks": sum(bool(CODE_RE.match(ln.strip())) for ln in text.splitlines())}


def preproof(container: str, out: Path, prefix: str, timer: str, lab: dict, t=None, sleep=time.sleep,
             now=time.monotonic, render: Path | None = None) -> int:
    """Single-cEOS check: the OPS-2 and OPS-4 flows through SessionCli. Intended = the render (RCF code block included)
    with the probe's access block and data port (push pushed or no-change, repush no-change); bad change = the data port
    (ops_lab.yml preproof.uplink) shut, verify = its line protocol up; drift = a description line on the first Loopback."""
    t = t or SessionCli("", [container], timeout=lab["push_cli_timeout_s"])
    up_if = lab["preproof"]["uplink"]

    def line_up(n) -> bool:
        doc = t.run(n, [f"show interfaces {up_if}"])[0]
        return ((doc.get("interfaces") or {}).get(up_if) or {}).get("lineProtocolStatus") == "up"

    def wait_up(n, timeout) -> tuple[bool, list[str]]:
        t0 = now()
        while True:
            if line_up(n):
                return True, []
            if now() - t0 >= timeout:
                return False, [f"{up_if} line protocol not up"]
            sleep(lab["verify_poll_s"])

    def verify(n) -> bool:
        sleep(lab["verify_settle_s"])
        return wait_up(n, lab["verify_timeout_s"])[0]

    if render is None:
        raise ValueError("preproof needs --render: the probe's own running config is not pushed (seen in the lab: "
                         "'% Invalid input at line 3' from docker exec Cli on a pushed running config)")
    # base = the render with the probe's access block and data port, as the lab rows push renders (lab_configs)
    base = probe_intended(render.read_text(), running(t, container), up_if)
    r0 = push_config(t, container, base, session_name=prefix, commit_timer=timer, verify=verify, dry_run=False)
    r1 = push_config(t, container, base, session_name=prefix, commit_timer=timer, verify=verify, dry_run=False)
    ok0 = r0.status in ("pushed", "no-change") and r1.status == "no-change" and line_up(container)
    print(f"SUMMARY: preproof base = render {render.name} + probe access + {up_if}: push {r0.status} {r0.message[:100]}; "
          f"repush {r1.status} {r1.message[:80]}; {up_if} up: {line_up(container)}")
    l2, ok2, rec2 = ops2(t, container, shut_ifaces(base, [up_if]), prefix, timer, verify,
                         lambda n: wait_up(n, lab["fabric_timeout_s"]), lab, sleep, now)
    l4, ok4, rec4 = ops4(t, {container: base}, [container], container, lab["drift_description"], prefix, timer, verify, 1)
    print("\n".join(l2 + l4))
    _write(out, "preproof.json", {"base_push": r0.status, "base_repush": r1.status, "base_message": r0.message[:300],
                                  "ops2": rec2, "ops4": rec4})
    ok = ok0 and ok2 and ok4
    print(f"RESULT preproof: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
