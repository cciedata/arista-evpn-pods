"""Filters of the drain role (ansible/drain.yml, reused by ansible/eos-upgrade.yml).

Drain lines: the structure of the lab FAIL-2 row lines (EOS 4.36.2F syntax: the BGP profile under `maintenance`,
attached to System's BGP group, then `maintenance` / `unit System` / `quiesce`); profile name and prepend count from
Infrahub (the lab LAB-DRAIN profile stays lab-only). State: `show maintenance | json` (see maintenance_state). Guard: never drain a switch whose pair partner is
not active, nor more unpaired switches (spines) of one role in one pod than the design allows; an unreadable state refuses.
Pure functions: tests import this file without ansible."""
from __future__ import annotations

import re

NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
# Ends every line list that stops a maintenance with quiesce / no quiesce under unit System: removes the empty stanza
# those lines leave in the running config (seen on cEOS 4.36.2F; state stays active)
UNIT_SYSTEM_REMOVE = ["maintenance", "   no unit System"]
BGP_GROUP = "AllBgpNeighborVrf-default"   # unit System's built-in BGP group (EOS, not a design value)


def drain_lines(action, asn, name, prepend) -> list[str]:
    """Config lines for `drain` or `undrain`. The structure is the lab FAIL-2 row's (EOS 4.36.2F parser-checked
    there): a route-map that prepends the switch's own ASN `prepend` times, a BGP maintenance profile
    under `maintenance` using it, attached to unit System's BGP group, then `maintenance` / `unit System` / `quiesce`.
    name (route-map and profile) = FabricDesign.drain_profile_name, prepend = drain_as_path_prepend_count,
    asn = the switch's BGP ASN; all from Infrahub."""
    if action not in ("drain", "undrain"):
        raise ValueError(f"action must be drain or undrain, not {action!r}")
    if not re.fullmatch(r"[1-9][0-9]{0,9}", str(asn or "")):
        raise ValueError(f"switch ASN missing or not a number: {asn!r}")
    if not name or not NAME.match(str(name)):
        raise ValueError(f"drain profile name missing or not a plain name: {name!r}")
    if not isinstance(prepend, int) or isinstance(prepend, bool) or prepend < 1:
        raise ValueError(f"AS-path prepend count missing or below 1: {prepend!r}")
    if action == "drain":
        return [f"route-map {name} permit 10", "   set as-path prepend " + " ".join([str(asn)] * prepend),
                "maintenance", f"   profile bgp {name}", f"      initiator route-map {name} inout",
                f"group bgp {BGP_GROUP}", f"   maintenance profile bgp {name}",
                "maintenance", "   unit System", "      quiesce"]
    return ["maintenance", "   unit System", "      no quiesce",
            f"group bgp {BGP_GROUP}", f"   no maintenance profile bgp {name}",
            "maintenance", f"   no profile bgp {name}", f"no route-map {name}", *UNIT_SYSTEM_REMOVE]


DISABLED = "Maintenance Mode is disabled."
CHANGING = ("maintenanceModeEnter", "maintenanceModeExit")


def maintenance_state(doc) -> str:
    """active | drained | changing | unknown from `show maintenance | json`, per the cEOS 4.36.2F captures
    (tests/fixtures/ceos-4.36.2F-maintenance-boot.txt):
      active   units empty and warnings has "Maintenance Mode is disabled." (no System row is printed), or
               units.System.state "active"
      drained  units.System.state "underMaintenance"
      changing units.System.state maintenanceModeEnter / maintenanceModeExit (transition events in the history)
      unknown  anything else (text reply, error, other units without System, a state not listed): the guard refuses."""
    if not isinstance(doc, dict) or not isinstance(doc.get("units"), dict):
        return "unknown"
    units = doc["units"]
    if not units:
        return "active" if DISABLED in (doc.get("warnings") or []) else "unknown"
    state = (units.get("System") or {}).get("state") if isinstance(units.get("System"), dict) else None
    if state == "underMaintenance":
        return "drained"
    if state in CHANGING:
        return "changing"
    if state == "active":
        return "active"
    return "unknown"



def onboot_info(doc) -> dict:
    """On-boot maintenance of unit System from `show maintenance units System | json`, per the cEOS
    4.36.2F replies in tests/fixtures/ceos-4.36.2F-maintenance-onboot.txt and the operator drain capture:
      onboot   maintenanceUnits.System.onBootMaintenance true (with a numeric onBootExitTime, epoch s)
      off      onBootMaintenance false (an operator drain is underMaintenance with false), or no unit and the
               "Maintenance Mode is disabled." warning (maintenance not configured)
      unknown  anything else (text, error, missing or non-boolean flag, on-boot without a numeric exit time)
    {state, unit_state, exit_time, exit_utc, profile}."""
    out = {"state": "unknown", "unit_state": None, "exit_time": None, "exit_utc": None, "profile": None}
    if not isinstance(doc, dict) or not isinstance(doc.get("maintenanceUnits"), dict):
        return out
    units = doc["maintenanceUnits"]
    if not units:
        if DISABLED in (doc.get("warnings") or []):
            out.update(state="off", unit_state="active")
        return out
    s = units.get("System")
    if not isinstance(s, dict) or not isinstance(s.get("state"), str):
        return out
    flag = s.get("onBootMaintenance")
    if not isinstance(flag, bool):
        return out
    out.update(unit_state=s["state"], profile=s.get("unitProfile"))
    if not flag:
        out["state"] = "off"
        return out
    t = s.get("onBootExitTime")
    if isinstance(t, bool) or not isinstance(t, (int, float)):
        return {**out, "unit_state": None, "profile": None}
    import datetime as _dt
    out.update(state="onboot", exit_time=float(t),
               exit_utc=_dt.datetime.fromtimestamp(t, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    return out


def onboot_end_lines(action="end") -> list[str]:
    """End an active on-boot maintenance: `quiesce` then `no quiesce` under unit System (cEOS 4.36.2F,
    seen in the lab: `no quiesce` alone leaves it on-boot; the pair ends it, state active, onBootMaintenance false). Pushed
    in plain configure mode: in one configure session the two lines cancel out to no change."""
    if action != "end":
        raise ValueError(f"action must be end, not {action!r}")
    return ["maintenance", "   unit System", "      quiesce", "      no quiesce", *UNIT_SYSTEM_REMOVE]


def unit_system_left(running) -> list[str]:
    """The `unit System` stanza lines under `maintenance` in a running config ([] = none). cEOS 4.36.2F
    (seen on 68 of 72 switches after a lab bring-up): quiesce + no quiesce leaves an empty `   unit System` there, which the
    render never has (running != render: drift)."""
    out, inside = [], False
    for ln in str(running or "").splitlines():
        if ln and not ln.startswith(" "):
            inside = ln.rstrip() == "maintenance"
        elif inside and ln.rstrip() == "   unit System":
            out.append(ln.rstrip())
    return out

IFACE = {"et": "Ethernet", "eth": "Ethernet", "ethernet": "Ethernet", "po": "Port-Channel",
         "port-channel": "Port-Channel"}
LEARNED = ("ebgp", "ibgp", "bgp")  # routeType of a route learned over BGP (lab/checks/eos_checks.py BGP_ROUTE_TYPES)


def _iface(name) -> str:
    """'Et49/1' / 'ethernet49/1' -> 'Ethernet49/1' (same rule as lab/checks/intent.py norm_iface)."""
    m = re.match(r"^([A-Za-z-]+?)(\d.*)$", str(name or "").strip())
    if not m:
        return str(name or "").strip()
    return IFACE.get(m.group(1).lower(), m.group(1)) + m.group(2)


def traffic_left(doc, avoid, own) -> list[str]:
    """Traffic has left the drained switch, as seen by ONE neighbour (the lab FAIL-2 rule, drain_state of the
    failover row: the neighbour routes around the victim): in the neighbour's `show ip route` (vrfs.default.routes)
    no BGP-learned transit route (every prefix except those the drained switch originates, `own`: its
    loopbacks incl. the VTEP, routed links and SVIs, from Infrahub) has a via over an interface in `avoid`
    (the neighbour's links to the drained switch, from Infrahub cabling). [] = left. Unreadable reply, no learned
    route at all, or no link known refuses."""
    if not avoid:
        return ["no link to the drained switch is known on this neighbour"]
    routes = ((doc or {}).get("vrfs") or {}).get("default", {}).get("routes") if isinstance(doc, dict) else None
    if not isinstance(routes, dict):
        return ["route reply has no vrfs.default.routes mapping"]
    avoid_n, own_s = {_iface(i) for i in avoid}, set(own or [])
    learned = {p: r for p, r in routes.items() if str((r or {}).get("routeType", "")).lower() in LEARNED}
    if not learned:
        return ["no BGP-learned route in the reply"]
    return [f"{p} via {sorted(v)}" for p, r in sorted(learned.items()) if p not in own_s
            for v in [{_iface(x.get("interface")) for x in (r.get("vias") or [])}] if v & avoid_n][:20]


def peer_health(docs) -> list[str]:
    """A guard peer is healthy when every session in its BGP summaries (IPv4, IPv6, EVPN; all VRFs) is Established.
    [] = healthy; an unreadable or missing reply is a problem."""
    if not docs:
        return ["no BGP summary read"]
    bad = []
    for i, doc in enumerate(docs):
        if not isinstance(doc, dict) or not isinstance(doc.get("vrfs"), dict):
            bad.append(f"summary {i}: unreadable")
            continue
        for vrf, v in doc["vrfs"].items():
            for ip, pr in ((v or {}).get("peers") or {}).items():
                st = pr.get("peerState") or pr.get("state")
                if st != "Established":
                    bad.append(f"{vrf}/{ip} {st}")
    return bad


def guard_peers(host, hosts: dict) -> list[str]:
    """Hosts whose state limits draining `host`: its pair partner(s), or (unpaired: spines) the switches of the same
    pod and role. Pod = Infrahub pod name; for switches outside a pod (super-spines) the inventory gives the site."""
    me = hosts[host]
    if me.get("pair"):
        return sorted(h for h, v in hosts.items() if h != host and v.get("pair") == me["pair"])
    return sorted(h for h, v in hosts.items()
                  if h != host and not v.get("pair") and v.get("pod") == me["pod"] and v.get("role") == me["role"])


def drain_guard(host, hosts: dict, states: dict, max_spines, health=None) -> list[str]:
    """Why `host` must not be drained now; [] = allowed. states: {peer: maintenance_state}; health: {peer:
    peer_health problems}. Every peer that stays in service (partner, or the other spines of the pod and role) must
    be active AND healthy; a peer whose health was not read refuses."""
    me = hosts.get(host) or {}
    if not me.get("pod") or not me.get("role"):
        return [f"{host}: no pod or role in the inventory"]
    bad = []
    peers = guard_peers(host, hosts)
    if me.get("pair"):
        if not peers:
            return [f"{host}: pair {me['pair']} has no partner in the inventory"]
        bad += [f"{host}: pair partner {p} is {states.get(p, 'unknown')}, not active" for p in peers
                if states.get(p, "unknown") != "active"]
    else:
        if not isinstance(max_spines, int) or isinstance(max_spines, bool) or max_spines < 1:
            return [f"{host}: allowed drained spine count missing or below 1: {max_spines!r}"]
        unknown = [p for p in peers if states.get(p, "unknown") == "unknown"]
        if unknown:
            bad.append(f"{host}: maintenance state unreadable on {unknown}")
        busy = [p for p in peers if states.get(p) in ("drained", "changing")]
        if len(busy) + 1 > max_spines:
            bad.append(f"{host}: {len(busy)} {me['role']} of pod {me['pod']} already in maintenance {busy}; "
                       f"allowed {max_spines}")
    health = health or {}
    for p in peers:
        if states.get(p) == "active":
            if p not in health:
                bad.append(f"{host}: health of {p} not read")
            elif health[p]:
                bad.append(f"{host}: {p} is not healthy: {health[p][:3]}")
    return bad


class FilterModule:
    def filters(self):
        return {"eos_drain_lines": lambda a, asn, name, n: drain_lines(a, asn, name, int(n)), "eos_maintenance_state": maintenance_state,
                "eos_drain_guard": lambda d: drain_guard(**d),
                "eos_traffic_left": traffic_left, "eos_onboot_info": onboot_info, "eos_onboot_end_lines": onboot_end_lines, "eos_unit_system_left": unit_system_left, "eos_peer_health": peer_health, "eos_guard_peers": guard_peers}
