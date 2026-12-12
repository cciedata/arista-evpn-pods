"""EOS JSON parsers and the compare step. Transport-agnostic: `transport` is any object with
eos_json(node, cmd) -> parsed JSON (EapiTransport, or a fake in tests). Shapes not yet recorded
are marked ASSUMED next to their command; where EOS versions differ the parsers are tolerant, but a missing
or unreadable piece never counts as a pass.

Results: PASS, FAIL (device answered, state is wrong), ERROR (could not read or intent unusable), SKIP (not selected).
"""
from __future__ import annotations

import ipaddress
import re

from lab.checks.intent import norm_iface

RESULTS = ("PASS", "FAIL", "ERROR", "SKIP")

CMDS = {
    "bgp_ipv4": "show ip bgp summary vrf all",
    "bgp_ipv6": "show ipv6 bgp summary vrf all",  # same vrfs -> peers shape as the IPv4 reply ASSUMED until a lab recording confirms it
    "bgp_evpn": "show bgp evpn summary",
    "bfd": "show bfd peers",
    "vxlan_if": "show interfaces Vxlan1",
    "vtep": "show vxlan vtep",
    "flood": "show vxlan flood vtep",  # empty reply verified ({"floodMap": {}}); populated shape assumed
    "esi": "show bgp evpn instance",
    "evpn_t5": "show bgp evpn route-type ip-prefix ipv4 detail",  # shape verified live on cEOS 4.36.2F
    "routes": "show ip route vrf all",
}
NEEDS = {"bgp-underlay": "bgp_ipv4", "bgp-overlay": "bgp_evpn", "bfd": "bfd", "vxlan-if": "vxlan_if",
         "vtep": "flood", "vtep-l3": "evpn_t5", "esi": "esi", "vrf-route": "routes", "vrf-route-remote": "routes",
         "bgp-peer": "bgp_ipv4", "if-route": "routes"}


def need(c: dict) -> str | None:
    """The reply a check reads: NEEDS by type, except an IPv6 numbered session, read from the IPv6 summary."""
    if c["type"] == "bgp-peer" and ":" in c["peer"]:
        return "bgp_ipv6"
    return NEEDS.get(c["type"])
DF_DONE = "done"  # dFElectionState value of an elected ES; "pending" is verified, "done" is TO BE CONFIRMED on a live pair
BGP_ROUTE_TYPES = ("ebgp", "ibgp", "bgp")  # routeType of a route learned over BGP/EVPN (connected/static are not)


def _is_ip(s: str) -> bool:
    try:
        ipaddress.ip_address(s.split("%")[0])
        return True
    except ValueError:
        return False


def _is_v4(s: str) -> bool:
    try:
        ipaddress.IPv4Address(s)
        return True
    except ValueError:
        return False


class ShapeError(ValueError):
    """The reply does not have the shape this parser understands: the check is ERROR, never PASS or FAIL."""


def _vrfs(doc) -> dict:
    if not isinstance(doc, dict) or not isinstance(doc.get("vrfs"), dict):
        raise ShapeError("reply has no 'vrfs' mapping")
    return doc["vrfs"]


_IFACE_RE = re.compile(r"^(?:Et|Eth|Ethernet)\d+(?:/\d+)*$", re.I)


# ------------------------------------------------------------------------------------------------ parsers
def peer_iface(key: str, entry: dict | None) -> str | None:
    """THE one place that maps an unnumbered peer to its interface. Forms handled: key 'Ethernet49/1' / 'Et49/1';
    key 'fe80::1%Et49/1' (interface after '%'); an entry field 'interface' / 'ifName' / 'intf' / 'interfaceName'.
    Returns the normalised interface or None (an IP key without an interface is a numbered/overlay peer)."""
    if "%" in key:
        return norm_iface(key.split("%", 1)[1])
    if _IFACE_RE.match(key):
        return norm_iface(key)
    # BFD (verified cEOS 4.36.2F): ipv6Neighbors key is the bare link-local; the interface is the key of
    # peerStats ("Ethernet49/1"; "" for multihop) and the field l3intf.
    stats = (entry or {}).get("peerStats")
    if isinstance(stats, dict):
        for k, v in stats.items():
            for cand in (k, v.get("l3intf") if isinstance(v, dict) else None):
                if isinstance(cand, str) and _IFACE_RE.match(cand):
                    return norm_iface(cand)
    # BFD (verified live on cEOS 4.36.2F): ipv6Neighbors.<LL>.peers.<"Ethernet29/1">.types.<normal>.peerStats
    # .<remote LL>.l3intf: the interface is the key under 'peers' (and l3intf below it).
    nested = (entry or {}).get("peers")
    if isinstance(nested, dict):
        for k in nested:
            if isinstance(k, str) and _IFACE_RE.match(k):
                return norm_iface(k)
    for f in ("interface", "ifName", "intf", "interfaceName"):
        v = (entry or {}).get(f)
        if isinstance(v, str) and _IFACE_RE.match(re.sub(r"\(\d+\)$", "", v)):
            return norm_iface(re.sub(r"\(\d+\)$", "", v))
    return None


def bgp_peers(doc: dict | None, vrf: str = "default") -> dict:
    """{'ips': {ip: state}, 'ifaces': {Ethernet49/1: [state, ...]}} from `show ip bgp summary vrf all` /
    `show bgp evpn summary` (vrfs -> <vrf> -> peers -> <key> -> peerState). Interface attribution: peer_iface().
    Several sessions on one interface are all kept."""
    out = {"ips": {}, "ifaces": {}}
    peers = (_vrfs(doc).get(vrf) or {}).get("peers", {})
    if not isinstance(peers, dict):
        raise ShapeError("peers is not a mapping")
    for key, p in peers.items():
        if not isinstance(p, dict):
            raise ShapeError(f"peer {key} is not a mapping")
        state = p.get("peerState") or p.get("state")
        iface = peer_iface(key, p)
        if iface:
            out["ifaces"].setdefault(iface, []).append(state)
        elif _is_ip(key) and "%" not in key:
            out["ips"][_norm_ip(key)] = state
    return out


def _norm_ip(s: str) -> str:
    return str(ipaddress.ip_address(s))


def _statuses(x) -> list[str]:
    out, stack = [], [x]
    while stack:
        y = stack.pop(0)
        if isinstance(y, dict):
            out += [y[k] for k in ("status", "state", "sessionState") if isinstance(y.get(k), str)]
            stack.extend(v for v in y.values() if isinstance(v, (dict, list)))
        elif isinstance(y, list):
            stack.extend(y)
    return out


def _all_up(sts: list[str]) -> str | None:
    """'up' only when there is at least one state and every state is up; else the first state that is not up."""
    bad = [s for s in sts if s.lower() != "up"]
    return bad[0] if bad else ("up" if sts else None)


def bfd_peers(doc: dict | None, vrf: str = "default") -> dict:
    """{'ips': {ip: state}, 'ifaces': {iface: state}} from `show bfd peers`: under the VRF, any mapping keyed by IP
    addresses (v4 or v6, any table name) is a peer table. A peer (or interface) is 'up' only when EVERY status found
    for it is up; one down entry is never hidden by an up one. Interface attribution: peer_iface()."""
    sts_ip, sts_if = {}, {}
    stack = [_vrfs(doc).get(vrf) or {}]
    while stack:
        y = stack.pop()
        if not isinstance(y, dict):
            raise ShapeError("BFD peer table is not a mapping")
        for k, v in y.items():
            if isinstance(v, dict) and _is_ip(k):
                sts = _statuses(v) or ["(no state)"]
                iface = peer_iface(k, v)
                if iface:
                    sts_if.setdefault(iface, []).extend(sts)
                if _is_v4(k):
                    sts_ip.setdefault(k, []).extend(sts)
            elif isinstance(v, dict):
                stack.append(v)
    return {"ips": {k: _all_up(v) for k, v in sts_ip.items()}, "ifaces": {k: _all_up(v) for k, v in sts_if.items()}}


def vxlan_up(doc: dict | None) -> bool | None:
    if not isinstance(doc, dict) or not isinstance(doc.get("interfaces"), dict):
        raise ShapeError("reply has no 'interfaces' mapping")
    i = doc["interfaces"].get("Vxlan1")
    return None if not i else i.get("lineProtocolStatus") == "up"


def vtep_ips(doc: dict | None) -> set[str]:
    """VTEP addresses of `show vxlan vtep`: the keys of 'vteps' (and entries of interfaces.Vxlan1.vteps). Nothing else
    in the reply is read (a source address or a peer elsewhere in the document is not a learned VTEP)."""
    if not isinstance(doc, dict) or not isinstance(doc.get("vteps"), dict):
        raise ShapeError("reply has no 'vteps' mapping")
    out = {k for k in doc["vteps"] if _is_v4(k)}
    lst = ((doc.get("interfaces") or {}).get("Vxlan1") or {}).get("vteps") or []
    if not isinstance(lst, list):
        raise ShapeError("interfaces.Vxlan1.vteps is not a list")
    for v in lst:
        ip = v if isinstance(v, str) else (v.get("vtepAddr") or v.get("ip") if isinstance(v, dict) else None)
        if not (isinstance(ip, str) and _is_v4(ip)):
            raise ShapeError(f"unknown vtep entry {v!r}")
        out.add(ip)
    return out


FLOOD_LIST_KEYS = ("ip4List", "ipv4List", "vteps", "vtepList")  # ASSUMED names of the address list in a populated flood entry


def _ip_list(x, where: str) -> set[str]:
    """Addresses of a list of strings or {'ip': str} items; anything else is a ShapeError (never scanned for IPs)."""
    if x is None or x == "":
        return set()
    if isinstance(x, str):
        if _is_v4(x):
            return {x}
        raise ShapeError(f"{where}: {x!r} is not an IPv4 address")
    if isinstance(x, list):
        return set().union(*[_ip_list(i, where) for i in x]) if x else set()
    if isinstance(x, dict) and isinstance(x.get("ip"), str):
        return _ip_list(x["ip"], where)
    raise ShapeError(f"{where}: unknown element {x!r}")


def flood_vteps(doc: dict | None) -> dict:
    """{vlan (str): set(vtep ip)} from `show vxlan flood vtep`. Verified empty reply: {"floodMap": {}}. A populated
    entry must be a list of addresses or a mapping with one of FLOOD_LIST_KEYS (ASSUMED); anything else is a ShapeError."""
    if not isinstance(doc, dict):
        raise ShapeError("flood reply is not a mapping")
    top = doc.get("floodMap", doc.get("vlans"))
    if not isinstance(top, dict):
        raise ShapeError("flood reply has no 'floodMap' mapping")
    out = {}
    for v, e in top.items():
        if isinstance(e, dict):
            key = next((k for k in FLOOD_LIST_KEYS if k in e), None)
            if key is None:
                raise ShapeError(f"flood entry for VLAN {v} has none of {FLOOD_LIST_KEYS}")
            e = e[key]
        out[str(v)] = _ip_list(e, f"flood VLAN {v}")
    return out


def esi_entries(doc) -> dict:
    """{ESI (lower case): entry} from `show bgp evpn instance` (bgpEvpnInstances -> "VLAN n" -> ethernetSegments ->
    "<ESI>" -> {intf, redundancyMode, state, importRT, importRTs, dFElectionState, dFPeer, nonDFPeers, ...}).
    An ES is listed under every VLAN it carries; the first listing wins (all copies carry the same ES state)."""
    if not isinstance(doc, dict) or not isinstance(doc.get("bgpEvpnInstances"), dict):
        raise ShapeError("reply has no 'bgpEvpnInstances' mapping")
    out = {}
    for name, inst in doc["bgpEvpnInstances"].items():
        segs = (inst or {}).get("ethernetSegments") if isinstance(inst, dict) else None
        if segs is None:
            continue
        if not isinstance(segs, dict):
            raise ShapeError(f"{name}: ethernetSegments is not a mapping")
        for esi, e in segs.items():
            if not isinstance(e, dict):
                raise ShapeError(f"{name}: ES {esi} is not a mapping")
            out.setdefault(esi.lower(), e)
    return out


def esi_members(e: dict) -> set[str]:
    """Addresses of the other ES members: dFPeer, nonDFPeers, forwardingPeers (only these fields are read;
    elements are IPv4 strings or {'ip': str}, ASSUMED; anything else is a ShapeError)."""
    return _ip_list([e.get("dFPeer"), e.get("nonDFPeers"), e.get("forwardingPeers")], "ES peers")


def esi_problems(e: dict | None, intf: str, rt: str | None, members: list[str]) -> list[str]:
    """Why an ES entry does not match the config; empty list = fine."""
    if e is None:
        return ["ethernet-segment not present"]
    bad = []
    if norm_iface(e.get("intf") or "") != norm_iface(intf):
        bad.append(f"intf {e.get('intf')} != {intf}")
    if e.get("redundancyMode") != "allActive":
        bad.append(f"redundancyMode {e.get('redundancyMode')}")
    rts = {str(x).lower() for x in [e.get("importRT"), *(e.get("importRTs") or [])] if x}
    if rt and rt.lower() not in rts:
        bad.append(f"importRT {sorted(rts)} != {rt}")
    if e.get("state") != "up":
        bad.append(f"state {e.get('state')}")
    if e.get("dFElectionState") != DF_DONE:
        bad.append(f"DF election {e.get('dFElectionState')}")
    missing = sorted(set(members) - esi_members(e))
    if missing:
        bad.append(f"ES members not seen: {', '.join(missing)}")
    return bad


def t5_nexthops(doc: dict | None) -> dict:
    """{route target (lower case, 'AS:N' form): set(next hop)} of every received EVPN type-5 path (best or not) of
    `show bgp evpn route-type ip-prefix ipv4 detail` (evpnRoutes -> <key> -> evpnRoutePaths -> nextHop,
    routeDetail.extCommunities 'Route-Target-AS:50022:50022'). Locally originated paths (empty nextHop) are left out.
    `show vxlan vtep` is not a source: on cEOS 4.36.2F it lists only VTEPs with an L2 tunnel."""
    if not isinstance(doc, dict) or not isinstance(doc.get("evpnRoutes"), dict):
        raise ShapeError("reply has no 'evpnRoutes' mapping")
    out: dict = {}
    for k, r in doc["evpnRoutes"].items():
        paths = (r or {}).get("evpnRoutePaths") if isinstance(r, dict) else None
        if not isinstance(paths, list):
            raise ShapeError(f"route {k}: evpnRoutePaths is not a list")
        for p in paths:
            nh = p.get("nextHop") if isinstance(p, dict) else None
            if not nh:
                continue
            if not _is_v4(nh):
                raise ShapeError(f"route {k}: next hop {nh!r} is not an IPv4 address")
            for c in ((p.get("routeDetail") or {}).get("extCommunities") or []):
                m = re.match(r"^Route-Target-AS:(\S+)$", str(c))
                if m:
                    out.setdefault(m.group(1).lower(), set()).add(nh)
    return out


def routes(doc: dict | None) -> dict:
    """{vrf: {prefix: routeType}} from `show ip route vrf all` (vrfs -> <vrf> -> routes -> <prefix> -> routeType)."""
    out = {}
    for vrf, v in _vrfs(doc).items():
        r = (v or {}).get("routes") if isinstance(v, dict) else None
        if not isinstance(r, dict) or any(not isinstance(x, dict) for x in r.values()):
            raise ShapeError(f"VRF {vrf}: routes is not a mapping of mappings")
        out[vrf] = {p: x.get("routeType") for p, x in r.items()}
    return out


# ------------------------------------------------------------------------------------------------ compare
def _res(c, result, seen):
    return {"id": c["id"], "node": c["node"], "type": c["type"], "check": c["desc"], "result": result, "seen": seen}


def judge(c: dict, d: dict) -> dict:
    """One check against one device's parsed state d = {name: parsed doc}. Pure."""
    t = c["type"]
    if t == "bgp-underlay":
        sts = bgp_peers(d["bgp_ipv4"])["ifaces"].get(c["iface"]) or []
        bad = [x for x in sts if x != "Established"]
        return _res(c, "PASS" if sts and not bad else "FAIL", (bad[0] if bad else "Established") if sts else "no such session")
    if t == "bgp-overlay":
        st = bgp_peers(d["bgp_evpn"])["ips"].get(c["peer"])
        return _res(c, "PASS" if st == "Established" else "FAIL", st or "no such session")
    if t == "bgp-peer":
        st = bgp_peers(d[need(c)], c["vrf"])["ips"].get(_norm_ip(c["peer"]))
        return _res(c, "PASS" if st == "Established" else "FAIL", st or f"no such session in VRF {c['vrf']}")
    if t == "bfd":
        peers = bfd_peers(d["bfd"], c.get("vrf", "default"))
        st = peers["ips"].get(c["peer"]) if c["scope"] == "overlay" else peers["ifaces"].get(c["iface"])
        return _res(c, "PASS" if (st or "").lower() == "up" else "FAIL", st or "no such BFD session")
    if t == "vxlan-if":
        v = vxlan_up(d["vxlan_if"])
        return _res(c, "PASS" if v else ("ERROR" if v is None else "FAIL"), {True: "up", False: "down", None: "no Vxlan1"}[v])
    if t == "vtep":
        fl = flood_vteps(d["flood"])
        if str(c["vlan"]) not in fl:
            return _res(c, "FAIL", f"no flood list for VLAN {c['vlan']}")
        missing = sorted(set(c["vteps"]) - fl[str(c["vlan"])])
        return _res(c, "FAIL" if missing else "PASS", f"missing {', '.join(missing)}" if missing else "all learned")
    if t == "vtep-l3":
        if not c.get("rt"):
            return _res(c, "ERROR", f"intent incomplete: VRF {c['vrf']} has no route-target import evpn")
        missing = sorted(set(c["vteps"]) - t5_nexthops(d["evpn_t5"]).get(c["rt"].lower(), set()))
        return _res(c, "FAIL" if missing else "PASS", f"missing {', '.join(missing)}" if missing else "all learned")
    if t == "esi":
        if not c["rt"] or not c["members"]:
            return _res(c, "ERROR", "intent incomplete: " + ("no route-target import" if not c["rt"] else "no other ES member in the configs"))
        e = esi_entries(d["esi"]).get(c["esi"].lower())
        bad = esi_problems(e, c["intf"], c["rt"], c["members"])
        if bad:
            return _res(c, "FAIL", "; ".join(bad))
        return _res(c, "PASS", f"up, {e['dFElectionState']}, DF peer {(e.get('dFPeer') or {}).get('ip') or 'self'}")
    if t in ("vrf-route", "if-route"):
        rt = routes(d["routes"]).get(c["vrf"], {})
        if c["prefix"] not in rt:
            return _res(c, "FAIL", "absent")
        ok = str(rt[c["prefix"]]).lower() == "connected"
        return _res(c, "PASS" if ok else "FAIL", "connected" if ok else f"present but {rt[c['prefix']]}, not connected")
    if t == "vrf-route-remote":
        rt = routes(d["routes"]).get(c["vrf"], {})
        if c["prefix"] not in rt:
            return _res(c, "FAIL", "absent")
        ok = str(rt[c["prefix"]]).lower() in BGP_ROUTE_TYPES
        return _res(c, "PASS" if ok else "FAIL", f"learned ({rt[c['prefix']]})" if ok else f"present but {rt[c['prefix']]}, not learned over BGP")
    return _res(c, "ERROR", f"unknown check type {t}")


def check_device(transport, node: str, checks: list[dict], intent_dev: dict, selected: bool = True) -> list[dict]:
    """Read only the commands this device's checks need (each once), then judge every check. A command that fails
    makes the checks that need it ERROR with the reason; an unusable intent makes every check ERROR."""
    if not selected:
        return [_res(c, "SKIP", "device not in the selected targets") for c in checks]
    if intent_dev.get("problems"):
        why = "intent problem: " + "; ".join(intent_dev["problems"])
        return [_res(c, "ERROR", why) for c in checks]
    docs, errs = {}, {}
    for key in sorted({need(c) for c in checks if need(c)}):
        try:
            doc = transport.eos_json(node, CMDS[key])
            if not isinstance(doc, (dict, list)):
                raise ValueError("reply is not JSON")
            docs[key] = doc
        except Exception as e:  # noqa: BLE001 - any transport/parse failure is an ERROR row, never a crash
            errs[key] = f"{CMDS[key]}: {type(e).__name__}: {e}"[:200]
    out = []
    for c in checks:
        key = need(c)
        if key in errs:
            out.append(_res(c, "ERROR", errs[key]))
        else:
            try:
                out.append(judge(c, docs))
            except Exception as e:  # noqa: BLE001 - a malformed reply is an ERROR row for this check, never a crash
                out.append(_res(c, "ERROR", f"unreadable reply: {type(e).__name__}: {e}"[:200]))
    return out
