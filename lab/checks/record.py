"""Single-box recording of the post-check eAPI replies of one device.

One cEOS is booted on the device's rendered config; every enabled routed port with an address is wired to its own
docker bridge (link up, connected subnet present); no BGP neighbour exists. The replies of every command in
eos_checks.CMDS are written as <out>/<key>.json (the fixture shape of tests/fixtures/checks/real/<device>/).

  python3 -m lab.checks.record list  --configs-dir tests/expected-configs --lab lab/checks/border_record_lab.yml
  python3 -m lab.checks.record plan  --config tests/expected-configs/DC1-BORDER-BL1.cfg --lab LAB --out DIR
  python3 -m lab.checks.record ready  --container C --lab LAB
  python3 -m lab.checks.record record --configs-dir DIR --device NAME --lab LAB --out DIR [--transport docker|eapi --container C]

plan writes: startup-config (the rendered config; the AAA include marker replaced by the lab user from EOS_USERNAME /
EOS_PASSWORD_HASH, Management1 readdressed to the lab management address), EosIntfMapping.json and wires.json (ethN ->
interface, VRF, subnet, docker network name and lab subnet).
Access path: by default `docker exec <container> Cli -p 15 -c "<cmd> | json"` (lab/eos_transport.py DockerExecTransport),
independent of the rendered management VRF / eAPI binding (eAPI on the lab address never answered).
`--transport eapi` keeps the eAPI path (credentials EOS_USERNAME / EOS_PASSWORD).
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import sys
import time
from pathlib import Path

from lab.checks.eos_checks import CMDS, check_device, need
from lab.checks.intent import build_intent, expected_checks, norm_iface, on_single_box, parse_config

MARKER = "__VAULT_INCLUDE_AAA_SECRETS__"
MGMT = "Management1"
PROTECTED_KEYS = ("cli_up_timeout_s", "cli_try_timeout_s", "ceos_image", "container", "network_prefix", "mgmt_subnet", "mgmt_ip", "wire_pool", "wire_prefix_len",
                  "eapi_up_timeout_s", "bgp_ready_timeout_s", "settle_timeout_s", "poll_s", "device_match")


def load_lab(path: Path) -> dict:
    import yaml
    lab = (yaml.safe_load(Path(path).read_text()) or {}).get("lab")
    missing = [k for k in PROTECTED_KEYS if not isinstance(lab, dict) or k not in lab]
    if missing:
        raise ValueError(f"{path}: lab is missing {', '.join(missing)}")
    if ipaddress.ip_address(lab["mgmt_ip"]) not in ipaddress.ip_network(lab["mgmt_subnet"]):
        raise ValueError(f"{path}: mgmt_ip {lab['mgmt_ip']} is outside mgmt_subnet {lab['mgmt_subnet']}")
    return lab


def devices(configs_dir: Path, lab: dict) -> list[str]:
    """Baselines to record: names containing device_match, render variants excluded (one config per device)."""
    from scripts.build_config_fixtures import VARIANT_SUFFIXES
    out = sorted(f.stem for f in Path(configs_dir).glob("*.cfg")
                 if lab["device_match"] in f.stem and not f.stem.endswith(VARIANT_SUFFIXES))
    if not out:
        raise ValueError(f"no *{lab['device_match']}*.cfg in {configs_dir}")
    return out


def startup_config(text: str, lab: dict, user: str, sha512: str) -> str:
    """The rendered config with the lab user in place of the AAA include marker and Management1 readdressed."""
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user) or not re.fullmatch(r"\$6\$[A-Za-z0-9./]{1,16}\$[A-Za-z0-9./]{86}", sha512):
        raise ValueError("EOS_USERNAME / EOS_PASSWORD_HASH are not a valid user name / sha512 crypt hash")
    if text.count(MARKER) != 1:
        raise ValueError(f"expected exactly one {MARKER} line, found {text.count(MARKER)}")
    out = text.replace(MARKER, f"username {user} privilege 15 role network-admin secret sha512 {sha512}")
    plen = ipaddress.ip_network(lab["mgmt_subnet"]).prefixlen
    blk = re.search(rf"(?ms)^interface {MGMT}\n(.*?)(?=^\S)", out)
    if not blk or not re.search(r"(?m)^   ip address \S+$", blk.group(1)):
        raise ValueError(f"no 'interface {MGMT}' with an ip address in the config")
    body = re.sub(r"(?m)^   ip address \S+$", f"   ip address {lab['mgmt_ip']}/{plen}", blk.group(1), count=1)
    return out[:blk.start(1)] + body + out[blk.end(1):]


def wires(text: str, lab: dict) -> list[dict]:
    """One docker bridge per enabled routed port with an address (the if-route checks), in config order."""
    ports = parse_config(text)["routed_ports"]
    pool = list(ipaddress.ip_network(lab["wire_pool"]).subnets(new_prefix=int(lab["wire_prefix_len"])))
    if len(ports) > len(pool) or len(ports) > 99:
        raise ValueError(f"{len(ports)} routed ports, wire_pool has {len(pool)} subnets")
    return [{"eth": f"eth{i + 1}", "iface": iface, "vrf": vrf, "subnet": net, "address": _address(text, iface),
             "network": f"{lab['network_prefix']}-{i + 1:02d}", "lab_subnet": str(pool[i])}
            for i, (vrf, net, iface) in enumerate(ports)]


def _address(text: str, iface: str) -> str:
    """The rendered `ip address A/L` of one interface block."""
    m = re.search(rf"(?ms)^interface {re.escape(iface)}\n(.*?)(?=^\S)", text + "\n!")
    a = re.search(r"(?m)^   ip address (\d+\.\d+\.\d+\.\d+/\d+)$", m.group(1)) if m else None
    if not a:
        raise ValueError(f"{iface}: no ip address in the rendered config")
    return a.group(1)


# ------------------------------------------------------------------------------------------------ port gate
PORT_CMDS = ("show interfaces status", "show ip interface brief", "show vrf")
# cEOS 4.36.2F accepts no `vrf` keyword on `show ip interface brief` ("% Invalid input" for `vrf all`,
# `vrf TRANSIT`, `vrf MGMT`); the plain command lists the interfaces of every VRF; membership is read from `show vrf`.


def _members(entry) -> set[str] | None:
    """Interface names of one `show vrf` VRF entry (field 'interfaces': list of names or mapping keyed by name, ASSUMED;
    absent = none); None when unreadable."""
    x = entry.get("interfaces", []) if isinstance(entry, dict) else None   # absent = no member (a planned port then fails)
    if isinstance(x, dict):
        x = list(x)
    if not isinstance(x, list) or not all(isinstance(i, str) for i in x):
        return None
    return {norm_iface(i) for i in x}


def port_problems(ws: list[dict], status: dict, brief: dict, vrfs: dict) -> list[str]:
    """Why a planned EOS port is not link-up in its VRF with its rendered address (empty = all fine). The docker bridge
    behind a port does not matter on a single box (no port has a peer; the connected subnet comes from the EOS config).
    Membership: a port of VRF X is listed under X in `show vrf`; a default-VRF port is listed under no other VRF.
    Shapes ASSUMED (interfaceStatuses.<if>.linkStatus; interfaces.<if>.{lineProtocolStatus,
    interfaceAddress.ipAddr.{address, maskLen}}; vrfs.<vrf>.interfaces); anything unreadable is a problem, never a pass."""
    sts = status.get("interfaceStatuses") if isinstance(status, dict) else None
    ifs = brief.get("interfaces") if isinstance(brief, dict) else None
    vs = vrfs.get("vrfs") if isinstance(vrfs, dict) else None
    if not isinstance(sts, dict):
        return ["unreadable show interfaces status: no interfaceStatuses mapping"]
    if not isinstance(ifs, dict):
        return ["unreadable show ip interface brief: no interfaces mapping"]
    if not isinstance(vs, dict):
        return ["unreadable show vrf: no vrfs mapping"]
    mem = {}
    for v in sorted({w["vrf"] for w in ws} - {"default"}) + sorted(set(vs) - {"default"}):
        if v not in vs:
            return [f"show vrf: VRF {v} of a planned port is not listed"]
        m = _members(vs[v])
        if m is None:
            return [f"unreadable show vrf: VRF {v} interfaces"]
        mem[v] = m
    out = []
    for w in ws:
        i, s, b = w["iface"], sts.get(w["iface"]), ifs.get(w["iface"])
        if not isinstance(s, dict) or not isinstance(b, dict):
            out.append(f"{i}: not in show interfaces status / show ip interface brief")
            continue
        if s.get("linkStatus") != "connected":
            out.append(f"{i}: linkStatus {s.get('linkStatus')}")
        if b.get("lineProtocolStatus") != "up":
            out.append(f"{i}: line protocol {b.get('lineProtocolStatus')}")
        ip = ((b.get("interfaceAddress") or {}).get("ipAddr") or {}) if isinstance(b.get("interfaceAddress"), dict) else {}
        got = f"{ip.get('address')}/{ip.get('maskLen')}"
        if got != w["address"]:
            out.append(f"{i}: address {got}, rendered {w['address']}")
        inside = sorted(v for v, m in mem.items() if i in m)
        if inside != ([] if w["vrf"] == "default" else [w["vrf"]]):
            out.append(f"{i}: show vrf lists it under {inside or ['default']}, rendered VRF {w['vrf']}")
    return out


def wait_ports(transport, node: str, ws: list[dict], lab: dict, sleep=time.sleep, clock=time.monotonic) -> dict:
    """Poll the two port commands until no problem or settle_timeout_s. {'ok', 'problems', 'tries', 'seconds'}."""
    if not ws:   # nothing wired (e.g. an L2-only DMZ): nothing to gate, no command run (the vrf-all brief command errored there)
        return {"ok": True, "problems": [], "tries": 0, "seconds": 0.0, "note": "no planned port"}
    t0, n = clock(), 0
    while True:
        n += 1
        try:
            probs = port_problems(ws, *(transport.eos_json(node, c) for c in PORT_CMDS))
        except Exception as e:  # noqa: BLE001 - a failing command is a problem, retried until the timeout
            probs = [f"{type(e).__name__}: {e}"[:300]]
        if not probs or clock() - t0 >= float(lab["settle_timeout_s"]):
            return {"ok": not probs, "problems": probs, "tries": n, "seconds": round(clock() - t0, 1)}
        sleep(float(lab["poll_s"]))


def intf_mapping(ws: list[dict]) -> dict:
    """cEOS EosIntfMapping.json: eth0 -> Management1, ethN -> the wired port (same layout as lab/clab_topology.py)."""
    return {"ManagementIntf": {"eth0": MGMT}, "EthernetIntf": {w["eth"]: w["iface"] for w in ws}}


def plan(config: Path, lab: dict, out: Path) -> dict:
    text = Path(config).read_text()
    out.mkdir(parents=True, exist_ok=True)
    ws = wires(text, lab)
    (out / "startup-config").write_text(startup_config(text, lab, os.environ["EOS_USERNAME"], os.environ["EOS_PASSWORD_HASH"]))
    (out / "EosIntfMapping.json").write_text(json.dumps(intf_mapping(ws), indent=2) + "\n")
    (out / "wires.json").write_text(json.dumps(ws, indent=2) + "\n")
    return {"device": Path(config).stem, "wires": ws}


# ------------------------------------------------------------------------------------------------ access path
class CliError(RuntimeError):
    """A command run through docker exec Cli failed (rc, EOS error text or non-JSON output)."""


class DockerCli:
    """eos_json(node, cmd) through `docker exec <container> Cli -p 15 -c "<cmd> | json"` (DockerExecTransport.exec), for
    one container. Unlike DockerExecTransport.eos_json (None on any failure) a failure raises CliError with the EOS text,
    so 'BGP inactive' is retried and every other error is listed; `| json` prints the same CLI model eAPI returns
    (shape equality ASSUMED until a lab recording confirms it)."""

    def __init__(self, container: str, timeout: float, docker=None):
        if docker is None:
            from lab.eos_transport import DockerExecTransport
            docker = DockerExecTransport("", timeout=int(timeout))
        self.container, self.timeout, self.docker = container, int(timeout), docker

    def eos_json(self, node, cmd):
        rc, out, err = self.docker.exec(self.container, ["Cli", "-p", "15", "-c", f"{cmd} | json"], timeout=self.timeout)
        text = (out + " " + err).strip()
        if rc != 0:
            raise CliError(f"rc {rc}: {text[:300]}")
        try:
            doc = json.loads(out)
        except ValueError:
            raise CliError(f"not JSON: {text[:300]}") from None
        if isinstance(doc, dict) and doc.get("errors") and len(doc) == 1:
            raise CliError("; ".join(map(str, doc["errors"]))[:300])
        return doc


def wait_cli(cli, lab: dict, sleep=time.sleep, clock=time.monotonic) -> dict:
    """Ready = `show version | json` answers with a version (each try bounded by cli_try_timeout_s through the
    transport; overall cli_up_timeout_s). {'ready': bool, 'seconds', 'tries', 'last_error', 'version'}."""
    t0, n, last = clock(), 0, None
    while True:
        n += 1
        try:
            doc = cli.eos_json("node", "show version")
            if isinstance(doc, dict) and doc.get("version"):
                return {"ready": True, "seconds": round(clock() - t0, 1), "tries": n, "last_error": last,
                        "version": doc["version"]}
            last = "no version in reply"
        except Exception as e:  # noqa: BLE001 - not ready yet; the last error is reported
            last = f"{type(e).__name__}: {e}"[:300]
        if clock() - t0 >= float(lab["cli_up_timeout_s"]):
            return {"ready": False, "seconds": round(clock() - t0, 1), "tries": n, "last_error": last, "version": None}
        sleep(float(lab["poll_s"]))


# ------------------------------------------------------------------------------------------------ record
def _is_bgp_inactive(e: Exception) -> bool:
    return "BGP inactive" in str(e) or getattr(e, "code", None) == 1000


def _is_timeout(e: Exception) -> bool:
    """A per-call timeout: docker exec rc 124 (DockerCli) or the eAPI transport's TransportTimeout."""
    return (isinstance(e, CliError) and str(e).startswith("rc 124")) or type(e).__name__ == "TransportTimeout"


def wait_bgp(transport, node: str, lab: dict, sleep=time.sleep, clock=time.monotonic) -> dict:
    """Poll `show ip bgp summary vrf all` until it answers. Right after boot the BGP agent says 'BGP inactive'
    or the call times out (docker exec rc 124 on BL1/DCI1 in the lab): both are 'not ready yet', retried until
    bgp_ready_timeout_s; any other error raises. {'ready', 'seconds', 'inactive_replies', 'timeouts', 'last_error'}."""
    t0, n, to, last = clock(), 0, 0, None
    while True:
        try:
            transport.eos_json(node, CMDS["bgp_ipv4"])
            return {"ready": True, "seconds": round(clock() - t0, 1), "inactive_replies": n, "timeouts": to, "last_error": last}
        except Exception as e:  # noqa: BLE001 - only 'BGP inactive' and per-call timeouts are retried
            if _is_timeout(e):
                to += 1
            elif _is_bgp_inactive(e):
                n += 1
            else:
                raise
            last = f"{type(e).__name__}: {e}"[:300]
        if clock() - t0 >= float(lab["bgp_ready_timeout_s"]):
            return {"ready": False, "seconds": round(clock() - t0, 1), "inactive_replies": n, "timeouts": to, "last_error": last}
        sleep(float(lab["poll_s"]))


def single_box_prefixes(checks: list[dict]) -> set[tuple[str, str]]:
    return {(c["vrf"], c["prefix"]) for c in checks if c["type"] in ("vrf-route", "if-route")}


def wait_routes(transport, node: str, checks: list[dict], lab: dict, sleep=time.sleep, clock=time.monotonic) -> dict:
    """Poll `show ip route vrf all` until every single-box prefix is present (or settle_timeout_s); never fails."""
    want, t0, have = single_box_prefixes(checks), clock(), set()
    while want:
        try:
            doc = transport.eos_json(node, CMDS["routes"])
            have = {(v, p) for v, x in (doc.get("vrfs") or {}).items() for p in ((x or {}).get("routes") or {})}
        except Exception:  # noqa: BLE001 - the recording step reports the command error
            have = set()
        if want <= have or clock() - t0 >= float(lab["settle_timeout_s"]):
            break
        sleep(float(lab["poll_s"]))
    return {"wanted": len(want), "present": len(want & have), "seconds": round(clock() - t0, 1)}


def record(transport, node: str, out: Path) -> dict:
    """Every command of CMDS, one call each; reply -> <out>/<key>.json; a failing command is listed, never written."""
    out.mkdir(parents=True, exist_ok=True)
    errors = {}
    for key, cmd in CMDS.items():
        try:
            doc = transport.eos_json(node, cmd)
            if not isinstance(doc, (dict, list)):
                raise ValueError("reply is not JSON")
            (out / f"{key}.json").write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n")
        except Exception as e:  # noqa: BLE001 - recorded as an error, the verdict fails on it
            errors[key] = f"{cmd}: {type(e).__name__}: {e}"[:300]
    return errors


class DirTransport:
    """eos_json from a recorded folder (the commands of CMDS only)."""

    def __init__(self, path: Path):
        self.path, self.by_cmd = Path(path), {v: k for k, v in CMDS.items()}

    def eos_json(self, node, cmd):
        f = self.path / f"{self.by_cmd[cmd]}.json"
        if not f.is_file():
            raise RuntimeError(f"not recorded: {cmd}")
        return json.loads(f.read_text())


def verdict(intent: dict, node: str, rec_dir: Path) -> dict:
    """Single-box split on a recording (on_single_box per check): single-box checks must
    PASS, lab-only checks must FAIL, nothing ERROR except an ES
    whose other member has no config. ok=False otherwise. Same rule as test_border_single_box_recording."""
    mine = [c for c in expected_checks(intent) if c["node"] == node]
    incomplete = {c["id"] for c in mine if c["type"] == "esi" and not c["members"]}
    res = check_device(DirTransport(rec_dir), node, mine, intent[node])
    single = {c["id"] for c in mine if on_single_box(c)}
    bad = [r for r in res if r["id"] not in incomplete and (
        r["result"] == "ERROR" or (r["id"] in single and r["result"] != "PASS")
        or (r["id"] not in single and r["result"] != "FAIL"))]
    return {"checks": len(res), "single_box_pass": sum(1 for r in res if r["id"] in single and r["result"] == "PASS"),
            "single_box_total": len(single),
            "lab_fail": sum(1 for r in res if r["id"] not in single and r["id"] not in incomplete and r["result"] == "FAIL"),
            "lab_total": len(res) - len(single) - len(incomplete),
            "incomplete_es": len(incomplete), "bad": bad[:10], "bad_count": len(bad),
            "needed": sorted({need(c) for c in mine if need(c)}), "ok": not bad}


def device_ok(meta: dict, v: dict) -> bool:
    """Recording verdict: no failing command that the device's checks read (a command they do not read may fail, e.g.
    show interfaces Vxlan1 on an edge without VXLAN; kept in meta), the split verdict ok, BGP not stuck inactive, and the
    port gate ok (every planned port link-up with its rendered address)."""
    return (not (set(meta["errors"]) & set(v["needed"])) and v["ok"] and meta["bgp"].get("ready") is not False
            and (meta.get("ports") or {}).get("ok") is True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("list")
    p.add_argument("--configs-dir", required=True)
    p.add_argument("--lab", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--config", required=True)
    p.add_argument("--lab", required=True)
    p.add_argument("--out", required=True)
    p = sub.add_parser("ready")
    p.add_argument("--container", required=True)
    p.add_argument("--lab", required=True)
    p = sub.add_parser("record")
    p.add_argument("--transport", choices=["docker", "eapi"], default="docker")
    p.add_argument("--container")
    p.add_argument("--wires", required=True, help="wires.json from plan (the planned EOS ports)")
    p.add_argument("--docker-map", help="docker-side ethN <-> network/MAC lines, kept in meta as information only")
    p.add_argument("--configs-dir", required=True)
    p.add_argument("--device", required=True)
    p.add_argument("--lab", required=True)
    p.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    lab = load_lab(Path(a.lab))
    if a.cmd == "list":
        print(" ".join(devices(Path(a.configs_dir), lab)))
        return 0
    if a.cmd == "ready":
        r = wait_cli(DockerCli(a.container, lab["cli_try_timeout_s"]), lab)
        print(f"SUMMARY: docker exec Cli ready={r['ready']} after {r['seconds']}s, {r['tries']} tries, version {r['version']}"
              + (f", last error: {r['last_error']}" if r["last_error"] else ""))
        return 0 if r["ready"] else 1
    if a.cmd == "plan":
        r = plan(Path(a.config), lab, Path(a.out))
        print(f"SUMMARY: {r['device']} wired ports: " + (", ".join(f"{w['eth']}={w['iface']} ({w['vrf']} {w['subnet']})"
                                                             for w in r["wires"]) or "none"))
        return 0
    from lab.eos_transport import EapiTransport
    from scripts.build_config_fixtures import VARIANT_SUFFIXES
    intent = build_intent({f.stem: f.read_text() for f in sorted(Path(a.configs_dir).glob("*.cfg"))
                           if not f.stem.endswith(VARIANT_SUFFIXES)})
    if a.device not in intent:
        print(f"ERROR no rendered config for {a.device}", file=sys.stderr)
        return 2
    if a.transport == "docker":
        if not a.container:
            print("ERROR --transport docker needs --container", file=sys.stderr)
            return 2
        t = DockerCli(a.container, lab["cli_try_timeout_s"])
    else:
        t = EapiTransport({a.device: lab["mgmt_ip"]}, os.environ["EOS_USERNAME"], os.environ["EOS_PASSWORD"], verify_tls=False,
                          timeout=float(lab["cli_try_timeout_s"]))
    out = Path(a.out)
    mine = [c for c in expected_checks(intent) if c["node"] == a.device]
    meta = {"device": a.device, "transport": a.transport, "time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        meta["version"] = t.eos_json(a.device, "show version").get("version")
    except Exception as e:  # noqa: BLE001
        meta["version"] = f"unreadable: {type(e).__name__}"
    meta["bgp"] = wait_bgp(t, a.device, lab) if intent[a.device]["asn"] else {"ready": None, "note": "no router bgp"}
    ws = json.loads(Path(a.wires).read_text())
    meta["ports"] = wait_ports(t, a.device, ws, lab)
    meta["docker_map_info"] = Path(a.docker_map).read_text().splitlines() if a.docker_map and Path(a.docker_map).is_file() else None
    meta["routes"] = wait_routes(t, a.device, mine, lab)
    meta["errors"] = record(t, a.device, out / a.device)
    v = verdict(intent, a.device, out / a.device)
    meta["verdict"] = v
    (out / f"{a.device}.meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    print(f"SUMMARY: {a.device} via {a.transport}; EOS {meta['version']}; bgp ready {meta['bgp']}; single-box routes "
          f"{meta['routes'].get('present')}/{meta['routes'].get('wanted')} after {meta['routes'].get('seconds')}s")
    print(f"SUMMARY: {a.device} port gate ok={meta['ports']['ok']} ({len(ws)} planned ports, {meta['ports']['tries']} tries)"
          + (f": {'; '.join(meta['ports']['problems'])}"[:300] if meta["ports"]["problems"] else ""))
    print(f"SUMMARY: {a.device} recorded {len(CMDS) - len(meta['errors'])}/{len(CMDS)} commands (needed by its checks: "
          f"{', '.join(v['needed']) or 'none'})" + (f"; errors: {meta['errors']}" if meta["errors"] else ""))
    print(f"SUMMARY: {a.device} checks {v['checks']}: single-box PASS {v['single_box_pass']}/{v['single_box_total']}, "
          f"lab-only FAIL {v['lab_fail']}/{v['lab_total']}, ES without member config {v['incomplete_es']}, off-split {v['bad_count']}")
    for r in v["bad"]:
        print(f"SUMMARY: {a.device} off-split {r['result']} {r['check']} -> {r['seen']}"[:300])
    ok = device_ok(meta, v)
    print(f"RESULT: {'PASS' if ok else 'FAIL'} {a.device}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
