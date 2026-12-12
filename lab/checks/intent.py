"""Expected fabric state per device, read from the rendered config text (pure functions, no I/O).

The rendered config is Infrahub's intent for the device, so every expected value (peers, loopbacks, VNIs, ESIs,
tenant subnets) is parsed from it; nothing about the design is hardcoded here. Optional `extra` (Infrahub data
passed in by the caller) can add links the config does not name: {device: {"links": [interface, ...]}}.
"""
from __future__ import annotations

import ipaddress
import re

_IFACE_PREFIX = {"Et": "Ethernet", "Eth": "Ethernet", "Lo": "Loopback", "Po": "Port-Channel", "Vl": "Vlan",
                 "Vx": "Vxlan", "Ma": "Management"}


def norm_iface(name: str) -> str:
    """'Et49/1' / 'ethernet49/1' -> 'Ethernet49/1'; unknown names are returned unchanged."""
    m = re.match(r"^([A-Za-z-]+?)(\d.*)$", name.strip())
    if not m:
        return name.strip()
    head, tail = m.group(1), m.group(2)
    for short, full in _IFACE_PREFIX.items():
        if head.lower() in (short.lower(), full.lower()):
            return full + tail
    return name.strip()


def pod_of(device: str) -> str:
    """'DC1-POD01-L1' -> 'DC1-POD01'; 'DC1-SS1A' -> 'DC1-SS'; anything else -> its own name."""
    m = re.match(r"^(DC\d+-POD\d+)-", device) or re.match(r"^(DC\d+-(?:SS|BORDER))", device)
    return m.group(1) if m else device


def _blocks(text: str) -> list[tuple[str, list[str]]]:
    """Top-level config blocks: [(header line, indented body lines)]; '!' separators are ignored."""
    out: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        if not line.strip() or line.strip() == "!" or line.startswith("__"):
            continue
        if line[0] != " ":
            out.append((line.rstrip(), []))
        elif out:
            out[-1][1].append(line.strip())
    return out


def parse_config(text: str) -> dict:
    """Facts from one rendered config. Keys: hostname, asn, router_id, loopbacks {name: ip}, routed_ifaces,
    underlay [(iface, remote_as)], overlay [(ip, remote_as)], bfd_underlay, bfd_overlay, vxlan_source,
    l2_vnis {vlan: vni}, vrf_vnis {vrf: vni}, svis [(vrf, network)], esis [identifier],
    bgp_peers [(vrf, ip, remote_as)] (numbered sessions that are not EVPN), overlay_remote {ip} (EVPN peers in the
    remote domain: `domain remote` under address-family evpn), bfd_peers {(vrf, ip)} (numbered peers with bfd),
    routed_ports [(vrf, network, iface)] (enabled routed Ethernet / Port-Channel with an IPv4 address)."""
    f = {"hostname": None, "asn": None, "router_id": None, "loopbacks": {}, "routed_ifaces": [], "underlay": [],
         "overlay": [], "bfd_underlay": False, "bfd_overlay": False, "vxlan_source": None, "l2_vnis": {},
         "vrf_vnis": {}, "svis": [], "esis": [], "esi_info": {}, "bgp_peers": [], "bfd_peers": set(), "routed_ports": [],
         "overlay_remote": set(), "svi_vlan": {}, "vlan_ports": {}, "vlan_lags": {}, "lag_members": {}, "vrf_rts": {}}
    for head, body in _blocks(text):
        words = head.split()
        if words[0] == "hostname":
            f["hostname"] = words[1]
        elif head.startswith("interface "):
            name = norm_iface(words[1])
            vrf, addr = None, None
            for b in body:
                if b.startswith("vrf "):
                    vrf = b.split()[1]
                m = re.match(r"^ip address (?:virtual )?(\d+\.\d+\.\d+\.\d+/\d+)$", b)
                if m:
                    addr = m.group(1)
                m = re.match(r"^identifier (\S+)$", b)
                if m and name.startswith("Port-Channel"):
                    esi = m.group(1).lower()
                    f["esis"].append(esi)
                    rt = next((b.split()[-1].lower() for b in body if b.startswith("route-target import ")), None)
                    f["esi_info"][esi] = {"intf": name, "rt": rt}
            if name.startswith("Loopback") and addr:
                f["loopbacks"][name] = addr.split("/")[0]
            if (name.startswith("Ethernet") and "no switchport" in body and "shutdown" not in body
                    and "ipv6 enable" in body):
                f["routed_ifaces"].append(name)
            if name.startswith("Vlan") and addr and vrf:
                f["svis"].append((vrf, str(ipaddress.ip_interface(addr).network)))
                f["svi_vlan"][(vrf, str(ipaddress.ip_interface(addr).network))] = int(name[4:])
            if name.startswith("Ethernet") and "shutdown" not in body:
                for b in body:
                    m = re.match(r"^channel-group (\d+) mode ", b)
                    if m:
                        f["lag_members"].setdefault(f"Port-Channel{m.group(1)}", []).append(name)
            if name.startswith("Port-Channel") and "shutdown" not in body and "no switchport" not in body:
                for v in _switchport_vlans(body):
                    f["vlan_lags"].setdefault(v, []).append(name)
            if (name.startswith("Ethernet") and "shutdown" not in body and "no switchport" not in body
                    and not any(b.startswith("channel-group ") for b in body)):
                for v in _switchport_vlans(body):
                    f["vlan_ports"].setdefault(v, []).append(name)
            if (name.startswith(("Ethernet", "Port-Channel")) and addr and "no switchport" in body
                    and "shutdown" not in body and not re.search(r"ip address virtual", " ".join(body))):
                f["routed_ports"].append((vrf or "default", str(ipaddress.ip_interface(addr).network), name))
            if name == "Vxlan1":
                for b in body:
                    m = re.match(r"^vxlan source-interface (\S+)$", b)
                    if m:
                        f["vxlan_source"] = norm_iface(m.group(1))
                    m = re.match(r"^vxlan vlan (\d+) vni (\d+)$", b)
                    if m:
                        f["l2_vnis"][int(m.group(1))] = int(m.group(2))
                    m = re.match(r"^vxlan vrf (\S+) vni (\d+)$", b)
                    if m:
                        f["vrf_vnis"][m.group(1)] = int(m.group(2))
        elif head.startswith("router bgp "):
            f["asn"] = int(words[2])
    _parse_bgp(text, f)
    return f


def _switchport_vlans(body: list[str]) -> set[int]:
    """VLANs a standalone switchport carries: `switchport access vlan N`, or with `switchport mode trunk` the
    `switchport trunk allowed vlan` list (ranges and commas). A trunk without an allowed list is not counted."""
    out: set[int] = set()
    for b in body:
        m = re.match(r"^switchport access vlan (\d+)$", b)
        if m and "switchport mode trunk" not in body:
            out.add(int(m.group(1)))
        m = re.match(r"^switchport trunk allowed vlan ([\d,-]+)$", b)
        if m and "switchport mode trunk" in body:
            for part in m.group(1).split(","):
                lo, _, hi = part.partition("-")
                out.update(range(int(lo), int(hi or lo) + 1))
    return out


_IP = r"(\d+\.\d+\.\d+\.\d+|[0-9A-Fa-f:]*:[0-9A-Fa-f:.]*)"


def _bgp_lines(text: str):
    """(vrf, address-family, line) for every line of the `router bgp` block. vrf is 'default' outside a `vrf X`
    section; address-family is the enclosing `address-family Y` (None outside one). Read from the indentation."""
    inside, vrf, af = False, "default", None
    for raw in text.splitlines():
        if not raw.strip() or raw.strip() == "!":
            continue
        ind = len(raw) - len(raw.lstrip(" "))
        line = raw.strip()
        if ind == 0:
            inside = line.startswith("router bgp ")
            vrf, af = "default", None
            continue
        if not inside:
            continue
        if ind == 3:
            vrf, af = "default", None
            if line.startswith("vrf "):
                vrf = line.split()[1]
                continue
            if line.startswith("address-family "):
                af = line.split()[1]
                continue
        elif ind == 6 and vrf != "default":
            af = None
            if line.startswith("address-family "):
                af = line.split()[1]
                continue
        yield vrf, af, line


def _parse_bgp(text: str, f: dict) -> None:
    """Sessions from `router bgp`: underlay (`neighbor interface`), EVPN overlay (default-VRF numbered peers activated,
    by address or by peer group, under `address-family evpn`), every other numbered peer of any VRF -> bgp_peers."""
    group, asn, order, bfd, evpn, remote = {}, {}, [], set(), set(), set()
    for vrf, af, line in _bgp_lines(text):
        m = re.match(r"^router-id (\S+)$", line)
        if m and vrf == "default" and af is None and f["router_id"] is None:
            f["router_id"] = m.group(1)
        m = re.match(r"^neighbor (\S+) bfd$", line)
        if m and af is None:
            bfd.add((vrf, m.group(1)))
        m = re.match(r"^neighbor interface (\S+) peer-group (\S+) remote-as (\d+)$", line)
        if m and vrf == "default":
            f["underlay"].append((norm_iface(m.group(1)), int(m.group(3))))
            group[("default", norm_iface(m.group(1)))] = m.group(2)
        m = re.match(rf"^neighbor {_IP} remote-as (\d+)$", line)
        if m and af is None and _addr(m.group(1)):
            if (vrf, m.group(1)) not in asn:
                order.append((vrf, m.group(1)))
            asn[(vrf, m.group(1))] = int(m.group(2))
        m = re.match(rf"^neighbor {_IP} peer[- ]group (\S+)$", line)
        if m and af is None and _addr(m.group(1)):
            group[(vrf, m.group(1))] = m.group(2)
        m = re.match(r"^neighbor (\S+) activate$", line)
        if m and af == "evpn" and vrf == "default":
            evpn.add(m.group(1))
        m = re.match(r"^route-target import evpn (\S+)$", line)
        if m and vrf != "default" and af is None:
            f["vrf_rts"].setdefault(vrf, m.group(1))
        m = re.match(r"^neighbor (\S+) domain remote$", line)
        if m and af == "evpn" and vrf == "default":
            remote.add(m.group(1))
    if_groups = {g for (v, k), g in group.items() if v == "default" and not _addr(k)}
    f["bfd_underlay"] = any(("default", g) in bfd for g in if_groups)
    for vrf, ip in order:
        g = group.get((vrf, ip))
        if vrf == "default" and (ip in evpn or g in evpn):
            f["overlay"].append((ip, asn[(vrf, ip)]))
            if ip in remote or g in remote:
                f["overlay_remote"].add(ip)
        else:
            f["bgp_peers"].append((vrf, ip, asn[(vrf, ip)]))
        if (vrf, ip) in bfd or (vrf, g) in bfd:
            f["bfd_peers"].add((vrf, ip))
    f["bfd_overlay"] = any(("default", ip) in f["bfd_peers"] for ip, _ in f["overlay"])


def _addr(s: str) -> bool:
    try:
        ipaddress.ip_address(s)
        return True
    except ValueError:
        return False


def build_intent(configs: dict[str, str], extra: dict | None = None) -> dict:
    """{device: facts + 'name' + 'problems'} for every config. 'problems' lists intent inconsistencies (a routed,
    enabled fabric interface with no `neighbor interface` line; a link named by `extra` that has none)."""
    out = {}
    for dev, text in sorted(configs.items()):
        f = parse_config(text)
        f["name"] = dev
        f["problems"] = []
        named = {i for i, _ in f["underlay"]}
        wanted = set(f["routed_ifaces"]) | {norm_iface(i) for i in ((extra or {}).get(dev) or {}).get("links", [])}
        if extra is not None and f["routed_ifaces"] and not ((extra.get(dev) or {}).get("links")):
            f["problems"].append("config has routed fabric interfaces but Infrahub returned no cabled links for the device")
        for i in sorted(wanted - named):
            f["problems"].append(f"cabled fabric link {i} has no 'neighbor interface' line")
        if f["hostname"] and f["hostname"] != dev:
            f["problems"].append(f"hostname {f['hostname']} differs from file name {dev}")
        out[dev] = f
    return out


# Which checks a single cEOS booted on its rendered config (no BGP neighbour present) can prove.
# SINGLE_BOX_TYPES: state derived from the box's own config and the ports the recorder wires (record.wires(): routed
# ports only): Vxlan1 up, connected routed-port subnets. LAB_ONLY_TYPES: everything that needs a live peer (BGP/BFD
# sessions, EVPN-learned VTEPs, ES DF/peers, routes over BGP) and the connected SVI routes (vrf-route): an SVI is up only
# with a live member port in its VLAN, and the recorder wires no switchport (on the border recording the SL1 SVI VLANs ride LACP
# port-channels, their 5 connected routes absent on one box). In lab a vrf-route check is present when a member port of
# its VLAN (vlan_ports, lag_ports) has a lab link (border_checks.peer_present).
SINGLE_BOX_TYPES = frozenset({"vxlan-if", "if-route"})
LAB_ONLY_TYPES = frozenset({"bgp-underlay", "bgp-overlay", "bgp-peer", "bfd", "vtep", "vtep-l3", "esi", "vrf-route-remote",
                           "vrf-route"})


def on_single_box(c: dict) -> bool:
    """True when a single-box recording can prove check c (expected PASS); False = lab-only."""
    return c["type"] in SINGLE_BOX_TYPES


def _vtep_of(g):
    return g["loopbacks"].get(g["vxlan_source"] or "")


def _originates(g: dict, vrf: str) -> bool:
    """The device announces type-5 routes in the VRF (connected SVI / routed port, or DCI re-origination)."""
    return (any(v == vrf for v, _ in g["svis"]) or any(v == vrf for v, _, _ in g["routed_ports"])
            or bool(g["overlay_remote"]))


def _chk(dev, typ, key, desc, **kw):
    return {"id": f"{dev}:{typ}:{key}", "node": dev, "type": typ, "desc": desc, **kw}


def evpn_domains(intent: dict) -> dict:
    """{device: domain id}. Devices are in one EVPN domain when they are joined by overlay sessions that are not
    `domain remote` (a peer address joins every device that peers with it, so a peer missing from the intent still
    joins its clients). A DCI gateway re-originates routes between domains, so a VTEP is only learned inside its own
    domain and from a direct remote-domain peer."""
    parent: dict = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for dev, f in intent.items():
        find(("dev", dev))
        for ip in f["loopbacks"].values():
            parent[find(("ip", ip))] = find(("dev", dev))
    for dev, f in intent.items():
        for ip, _ in f["overlay"]:
            if ip not in f["overlay_remote"]:
                parent[find(("ip", ip))] = find(("dev", dev))
    return {dev: find(("dev", dev)) for dev in intent}


def _vtep_peers(intent: dict, dom: dict, dev: str) -> set:
    """Devices whose VTEP `dev` learns: its own domain, plus a direct remote-domain overlay peer (either direction)."""
    f = intent[dev]
    mine = set(f["loopbacks"].values())
    out = {o for o in intent if o != dev and dom[o] == dom[dev]}
    for o, g in intent.items():
        if o != dev and (set(g["loopbacks"].values()) & f["overlay_remote"] or mine & g["overlay_remote"]):
            out.add(o)
    return out


def expected_checks(intent: dict) -> list[dict]:
    """Every check for every device: a pure function of the intent (all devices' facts, for the VTEP comparison)."""
    checks = []
    dom = evpn_domains(intent)
    for dev, f in intent.items():
        peers = _vtep_peers(intent, dom, dev)
        for iface, asn in f["underlay"]:
            checks.append(_chk(dev, "bgp-underlay", iface, f"underlay BGP {iface} (AS {asn}) Established",
                               iface=iface, remote_as=asn))
        for ip, asn in f["overlay"]:
            checks.append(_chk(dev, "bgp-overlay", ip, f"EVPN overlay {ip} (AS {asn}) Established", peer=ip,
                               remote_as=asn))
        for vrf, ip, asn in f["bgp_peers"]:
            key = ip if vrf == "default" else f"{vrf}:{ip}"
            checks.append(_chk(dev, "bgp-peer", key, f"BGP {ip} (AS {asn}) in VRF {vrf} Established", peer=ip, vrf=vrf,
                               remote_as=asn))
        for ip, _ in f["overlay"]:
            if ("default", ip) in f["bfd_peers"]:
                checks.append(_chk(dev, "bfd", ip, f"BFD multihop {ip} up", peer=ip, scope="overlay"))
        for vrf, ip, _ in f["bgp_peers"]:
            if (vrf, ip) in f["bfd_peers"] and ":" not in ip:
                key = ip if vrf == "default" else f"{vrf}:{ip}"
                checks.append(_chk(dev, "bfd", key, f"BFD {ip} in VRF {vrf} up", peer=ip, scope="overlay", vrf=vrf))
        if f["bfd_underlay"]:
            for iface, _ in f["underlay"]:
                checks.append(_chk(dev, "bfd", iface, f"BFD underlay {iface} up", scope="underlay", iface=iface))
        if f["vxlan_source"] or f["l2_vnis"] or f["vrf_vnis"]:
            checks.append(_chk(dev, "vxlan-if", "Vxlan1", "Vxlan1 line protocol up"))
            for vlan, vni in sorted(f["l2_vnis"].items()):
                rem = sorted(_vtep_of(g) for o, g in intent.items() if o in peers and vni in g["l2_vnis"].values() and _vtep_of(g))
                if rem:
                    checks.append(_chk(dev, "vtep", str(vni), f"VNI {vni} (VLAN {vlan}): {len(rem)} remote VTEPs in flood list",
                                       vlan=vlan, vni=vni, vteps=rem))
            for vrf, vni in sorted(f["vrf_vnis"].items()):
                # A remote VTEP is learned in a VRF only when it originates a type-5 route there: a connected subnet in
                # the VRF (SVI or routed port) or, on a DCI gateway (`domain remote`), the re-originated remote routes.
                # A device with the VNI but nothing to announce is never seen (seen in the lab on the BL tenant VRFs).
                rem = sorted(_vtep_of(g) for o, g in intent.items() if o in peers and g["vrf_vnis"].get(vrf) == vni
                             and _vtep_of(g) and _originates(g, vrf))
                if rem:
                    checks.append(_chk(dev, "vtep-l3", vrf, f"VRF {vrf} L3VNI {vni}: {len(rem)} remote VTEPs learned "
                                       f"(type-5 next hops, RT {f['vrf_rts'].get(vrf)})", vrf=vrf, vni=vni, vteps=rem,
                                       rt=f["vrf_rts"].get(vrf)))
        for esi in f["esis"]:
            info = f["esi_info"][esi]
            members = sorted(_vtep_of(g) for o, g in intent.items() if o != dev and dom[o] == dom[dev] and esi in g["esis"] and _vtep_of(g))
            checks.append(_chk(dev, "esi", esi, f"ethernet-segment {esi} on {info['intf']} allActive, up, DF elected, "
                                                f"{len(members)} other member(s) seen", esi=esi, intf=info["intf"], rt=info["rt"],
                               members=members, member_ports=sorted(f["lag_members"].get(info["intf"], []))))
        for vrf, net, iface in f["routed_ports"]:
            checks.append(_chk(dev, "if-route", f"{vrf}:{net}", f"VRF {vrf} has {net} connected on {iface}", vrf=vrf,
                               prefix=net, iface=iface))
        local = set(f["svis"])
        for vrf, net in sorted(local):
            vlan = f["svi_vlan"].get((vrf, net))
            checks.append(_chk(dev, "vrf-route", f"{vrf}:{net}", f"VRF {vrf} has {net}", vrf=vrf, prefix=net, vlan=vlan,
                               vlan_ports=sorted(f["vlan_ports"].get(vlan, [])),
                               lag_ports=sorted(m for pc in f["vlan_lags"].get(vlan, []) for m in f["lag_members"].get(pc, []))))
        vrfs = {v for v, _ in local} | set(f["vrf_vnis"])
        remote = {}
        for o, g in intent.items():
            if o != dev:
                for vrf, net in g["svis"]:
                    if vrf in vrfs and (vrf, net) not in local:
                        remote.setdefault((vrf, net), o)
        for (vrf, net), o in sorted(remote.items()):
            checks.append(_chk(dev, "vrf-route-remote", f"{vrf}:{net}", f"VRF {vrf} learned {net} over BGP (from {o})",
                               vrf=vrf, prefix=net, origin=o))
    return checks
