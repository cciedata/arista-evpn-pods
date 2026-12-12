"""Query replies (queries/diagrams_*.gql) -> plain fabric model. Pure: no I/O, no SDK.

Every name, role, rack, hall and pod comes from the reply; nothing about the design is assumed here. A cable's A end
is the end its name puts first (the generator names a cable "<device A> <port A> <-> <device B> <port B>", A = the
lower tier); when the name does not match its ends, the ends are taken in sorted order so the output stays stable.
"""
from __future__ import annotations

from dataclasses import dataclass, field

CABLE_NAME_SEP = " <-> "      # generators/pod_plan.py cable_name()


class ModelError(ValueError):
    pass


@dataclass(frozen=True)
class Device:
    name: str
    role: str | None
    pod: str | None
    hall: str | None
    site: str | None
    rack: str | None
    rack_role: str | None


@dataclass(frozen=True)
class End:
    device: str
    interface: str
    role: str | None


@dataclass(frozen=True)
class Cable:
    id: str
    name: str
    description: str | None
    pod: str | None
    a: End
    b: End


@dataclass(frozen=True)
class Pod:
    name: str
    index: int | None
    site: str | None
    hall: str | None
    pod_type: str | None
    pod_class: str | None


@dataclass
class Fabric:
    devices: dict[str, Device] = field(default_factory=dict)
    cables: list[Cable] = field(default_factory=list)
    pods: dict[str, Pod] = field(default_factory=dict)

    def pod_cables(self, pod: str) -> list[Cable]:
        return [c for c in self.cables if c.pod == pod]

    def pod_devices(self, pod: str) -> list[Device]:
        return [d for d in self.devices.values() if d.pod == pod]

    def halls(self) -> list[str]:
        return sorted({p.hall for p in self.pods.values() if p.hall})


def _val(node: dict, attr: str):
    return ((node or {}).get(attr) or {}).get("value")


def _peer(node: dict, rel: str) -> dict | None:
    return ((node or {}).get(rel) or {}).get("node")


def _peer_name(node: dict, rel: str) -> str | None:
    return _val(_peer(node, rel), "name")


def _nodes(edges, what: str) -> list[dict]:
    if not isinstance(edges, list):
        raise ModelError(f"{what}: reply has no edges list")
    return [(e or {}).get("node") or {} for e in edges]


def parse_devices(edges) -> dict[str, Device]:
    out: dict[str, Device] = {}
    for n in _nodes(edges, "DcimDevice"):
        name = _val(n, "name")
        if not name:
            raise ModelError("device without a name in the reply")
        if name in out:
            raise ModelError(f"device name {name!r} appears twice")
        loc = _peer(n, "location")
        out[name] = Device(name=name, role=_val(n, "role"), pod=_peer_name(n, "pod"), hall=_peer_name(n, "hall"),
                           site=_peer_name(n, "site"), rack=_val(loc, "name"), rack_role=_val(loc, "rack_role"))
    return out


def _end(n: dict, cable: str) -> End:
    dev, intf = _peer_name(n, "device"), _val(n, "name")
    if not dev or not intf:      # an empty node: the end is not an InterfacePhysical (fragment did not match)
        raise ModelError(f"cable {cable!r}: end without device or interface name ({n.get('__typename')})")
    return End(dev, intf, _val(n, "role"))


def parse_cables(edges, devices: dict[str, Device] | None = None) -> list[Cable]:
    out, seen = [], set()
    for n in _nodes(edges, "DcimCable"):
        name = _val(n, "name") or ""
        cid = n.get("id")
        if not cid:
            raise ModelError(f"cable {name!r} without an id")
        if cid in seen:
            raise ModelError(f"cable id {cid} appears twice")
        seen.add(cid)
        ends = [_end(x, name) for x in _nodes(((n.get("connected_endpoints") or {}).get("edges")), f"cable {name!r}")]
        if len(ends) != 2:
            raise ModelError(f"cable {name!r}: {len(ends)} ends (want 2)")
        left = name.split(CABLE_NAME_SEP)[0]
        a, b = sorted(ends, key=lambda e: (f"{e.device} {e.interface}" != left, e.device, e.interface))
        if devices is not None:
            missing = [e.device for e in (a, b) if e.device not in devices]
            if missing:
                raise ModelError(f"cable {name!r}: device {missing[0]!r} not in the device list")
        out.append(Cable(id=cid, name=name, description=_val(n, "description"), pod=_peer_name(n, "pod"), a=a, b=b))
    out.sort(key=lambda c: (c.pod or "", c.a.device, c.a.interface, c.b.device, c.b.interface, c.id))
    return out


def parse_pods(edges) -> dict[str, Pod]:
    out: dict[str, Pod] = {}
    for n in _nodes(edges, "FabricPod"):
        name = _val(n, "name")
        if not name or name in out:
            raise ModelError(f"pod name {name!r} missing or twice in the reply")
        pt = _peer(n, "pod_type")
        out[name] = Pod(name=name, index=_val(n, "pod_index"), site=_peer_name(n, "site"), hall=_peer_name(n, "hall"),
                        pod_type=_val(pt, "name"), pod_class=_val(pt, "pod_class"))
    return out


def parse(devices_edges, cables_edges, pods_edges) -> Fabric:
    devices = parse_devices(devices_edges)
    return Fabric(devices=devices, cables=parse_cables(cables_edges, devices), pods=parse_pods(pods_edges))
