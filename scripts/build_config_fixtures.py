#!/usr/bin/env python3
"""Build query-shaped config fixtures (tests/fixtures/config_<device>.json) from the generator plans and objects/.

Each fixture is what queries/<role>_config.gql would return for one device after the generator runs of its DC
(border pod first, then every server/lab pod): the device, its interfaces with the cable peer,
FabricDesign and, for a leaf, the pod segments. The field set is checked against the query's selection set, so the
fixture cannot drift from the query.

Usage: build_config_fixtures.py [--check]    (--check: compare with the files on disk, write nothing)
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from generators import pod_plan as P  # noqa: E402
from scripts.build_pod_fixture import build as pod_query  # noqa: E402
from scripts.build_pod_fixture import load_objects  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"
TRANSFORM = {"leaf": "leaf_config", "pod_spine": "pod_spine_config", "super_spine": "super_spine_config",
             "border_leaf": "border_leaf_config", "service_leaf": "service_leaf_config", "dci": "dci_config",
             "edge": "edge_config", "dmz": "dmz_config"}
BORDER_ROLES = ("border_leaf", "service_leaf", "dci", "edge", "dmz")
QUERY = {**TRANSFORM, **{r: "border_pod_config" for r in BORDER_ROLES}}      # one query
TARGETS = {"pods": ["DC1-POD01"], "super_spines_of": "DC1"}     # the devices with checked-in baselines
# border pod: switch 1 of each role in both DCs
BORDER_TARGETS = [f"{dc}-BORDER-{s}1" for dc in ("DC1", "DC2") for s in ("BL", "SL", "DCI", "EDGE", "DMZ")]
# TEST DATA ONLY: one leaf variant with two TACACS+ servers (RFC 5737 documentation addresses), since FabricDesign
# has none yet; it proves the host, group and source-interface lines.
TACACS_VARIANT = ("DC1-POD01-L1", "DC1-POD01-L1-TACACS2", ["192.0.2.10", "192.0.2.11"])
# TEST DATA ONLY: one pod spine variant with two stretched segments (the first and last VLAN of the stretch range,
# L2 VNI on the stretch scheme) in place of the lab set's own, spanning this pod and the next; input of the cEOS
# replay of the stretched clause. Like *-TACACS2 it is a second render
# of one device, not another device.
STRETCHED_VARIANT = ("DC1-POD01-S1", "DC1-POD01-S1-STRETCHED", "TEST-STRETCH-")
STRETCHED_PODS = {"DC1-POD02"}      # TEST DATA ONLY: the other pod the planted segments span
VARIANT_SUFFIXES = ("-TACACS2", "-STRETCHED")      # render variants: skipped wherever real devices are iterated


# ---------------------------------------------------------------- GraphQL selection set (enough for our queries)
def selection(gql: str) -> dict:
    """{field or alias: (subselection | None, in_fragment)} of the query's root selection set."""
    body = re.sub(r"#[^\n]*", "", gql)
    body = re.sub(r"\([^()]*\)", "", body)            # arguments and variable definitions
    tokens = re.findall(r"\.\.\.\s*on\s+\w+|\w+\s*:\s*\w+|\w+|[{}]", body)
    pos = tokens.index("{") + 1

    def block(i: int, frag: bool) -> tuple[dict, int]:
        out: dict = {}
        while tokens[i] != "}":
            tok = tokens[i]
            if tok.startswith("..."):
                sub, i = block(i + 2, True)
                for k, v in sub.items():
                    out.setdefault(k, v)
                continue
            key = tok.split(":")[0].strip()
            if i + 1 < len(tokens) and tokens[i + 1] == "{":
                sub, i = block(i + 2, False)
                out[key] = (sub, frag)
            else:
                out[key] = (None, frag)
                i += 1
        return out, i + 1

    sel, _ = block(pos, False)
    return sel


def shape_errors(obj, sel: dict, path: str = "") -> list[str]:
    """Fixture keys must be selected; non-fragment fields must be present."""
    errs = []
    if isinstance(obj, list):
        for k, item in enumerate(obj):
            errs += shape_errors(item, sel, f"{path}[{k}]")
        return errs
    if not isinstance(obj, dict):
        return [f"{path}: object expected"]
    for key, val in obj.items():
        if key not in sel:
            errs.append(f"{path}.{key}: not in the query")
        elif sel[key][0] is not None and val is not None:
            errs += shape_errors(val, sel[key][0], f"{path}.{key}")
    errs += [f"{path}.{k}: missing" for k, (_s, frag) in sel.items() if not frag and k not in obj]
    return errs


def design_fields(gql: str) -> list[str]:
    return list(selection(gql)["FabricDesign"][0]["edges"][0]["node"][0])


# ---------------------------------------------------------------- plans of the DCs, in run order
def dc_plans(sites: list[str]) -> list[P.Plan]:
    objs = load_objects(ROOT / "objects")
    index = {s["name"]: s["dc_index"] for s in objs["LocationSite"]}
    pods = [p for p in objs["FabricPod"] if p["site"] in sites]
    # DC by dc_index (the DCI owner runs last), border pod first in each
    pods.sort(key=lambda p: (index[p["site"]], p["pod_index"] != 0, p["pod_index"]))
    return [P.build(P.parse(pod_query(p["name"]), p["name"])) for p in pods]


def v(x):
    return {"value": x}


def addresses(intf: P.Interface | None) -> dict:
    """Every address of the interface, IPv4 then IPv6 (Layer3 ip_addresses holds both)."""
    if intf is None:
        return {"edges": []}
    return {"edges": [{"node": {"address": v(a)}} for a in (intf.address, getattr(intf, "address_v6", None)) if a]}


class Dc:
    def __init__(self, sites: list[str]):
        self.objs = load_objects(ROOT / "objects")
        self.plans = dc_plans(sites)
        self.devices: dict[str, P.Device] = {}
        self.intfs: dict[tuple[str, str], P.Interface] = {}
        self.links: dict[tuple[str, str], P.Link] = {}
        self.segments: dict[str, list[P.Segment]] = {}
        self.stretched: list[P.StretchedSegment] = []      # from the border run of each DC
        for plan in self.plans:
            for dv in plan.devices:
                self.devices[dv.name] = dv
            for i in plan.interfaces:
                key = (i.device, i.name)
                if key in self.intfs and self.intfs[key] != i:
                    raise SystemExit(f"two writers for {key}")       # one writer per node
                self.intfs[key] = i
            for ln in plan.links:
                self.links[(ln.a_device, ln.a_interface)] = ln
                self.links[(ln.b_device, ln.b_interface)] = ln
            self.segments[plan.pod] = plan.segments
            self.stretched += plan.stretched
        self.pairs = {pr.name: pr for plan in self.plans for pr in plan.pairs}
        self.attachments = [a for plan in self.plans for a in plan.attachments]
        self.l2vlans = [x for plan in self.plans for x in plan.l2vlans]
        site_index = {s["name"]: s["dc_index"] for s in self.objs["LocationSite"]}
        self.dc_index = {p["name"]: site_index[p["site"]] for p in self.objs["FabricPod"]}
        self.pod_index = {p["name"]: p["pod_index"] for p in self.objs["FabricPod"]}
        self.l3_vni = {x["name"]: x["l3_vni"] for x in self.objs["FabricVRF"]}
        self.design = self.objs["FabricDesign"][0]

    def lo0(self, device: str) -> dict:
        lo = self.intfs.get((device, P.LOOPBACK0))
        return {"edges": [] if lo is None else [{"node": {"ip_addresses": addresses(lo)}}]}

    def endpoint(self, device: str, port: str, border: bool = False, role: bool = False) -> dict:
        dv = self.devices[device]
        dev = {"name": v(device), "asn": {"node": {"asn": v(dv.asn)}}, "loopback0": self.lo0(device)}
        out = {"name": v(port), "device": {"node": dev}}
        if role:                # spines: EVPN peers by cable peer role
            dev["role"] = v(dv.role)
        if border:              # numbered external links: the peer's address and role
            dev["role"] = v(dv.role)
            lo1 = self.intfs.get((device, P.LOOPBACK1))      # DCI circuit filters
            dev["vtep"] = {"edges": [] if lo1 is None else [{"node": {"ip_addresses": addresses(lo1)}}]}
            out["ip_addresses"] = addresses(self.intfs.get((device, port)))
        return out

    def interface(self, i: P.Interface, leaf: bool = False, border: bool = False, role: bool = False) -> dict:
        node = {"__typename": "InterfaceVirtual" if i.virtual else "InterfacePhysical", "name": v(i.name),
                "description": v(i.description), "status": v(i.status), "role": v(i.role),
                "ip_addresses": addresses(i)}
        if not i.virtual and (leaf or border):
            node["storm_control_multicast_pps"] = v(None)          # no per-port override in the plan
        if not i.virtual:
            ln = self.links.get((i.device, i.name))
            node["connector"] = {"node": None if ln is None else {"connected_endpoints": {"edges": [
                {"node": self.endpoint(ln.a_device, ln.a_interface, border, role)},
                {"node": self.endpoint(ln.b_device, ln.b_interface, border, role)}]}}}
        return node

    def alias(self, device: str, name: str) -> dict:
        i = self.intfs.get((device, name))
        return {"edges": [] if i is None else [{"node": {"name": v(i.name), "ip_addresses": addresses(i)}}]}

    def reply(self, device: str, gql: str) -> dict:
        dv = self.devices[device]
        border = dv.role in BORDER_ROLES
        node = {"name": v(dv.name), "role": v(dv.role), "asn": {"node": {"asn": v(dv.asn)}},
                "site": {"node": {"dc_index": v(self.dc_index[dv.pod])}},
                "loopback0": self.alias(device, P.LOOPBACK0),
                "interfaces": {"edges": [{"node": self.interface(i, dv.role == "leaf", border,
                                                                 dv.role in (P.ROLE_POD_SPINE, P.ROLE_SUPER_SPINE))}
                                         for (d, _n), i in self.intfs.items() if d == device]}}
        if border:
            site = next(s for s in self.objs["LocationSite"] if s["dc_index"] == self.dc_index[dv.pod])
            node["site"]["node"]["internet_aggregates"] = v(site.get("internet_aggregates"))   #
            node["site"]["node"]["allow_documentation_aggregates"] = v(site.get("allow_documentation_aggregates"))
            node["vtep"] = self.alias(device, P.LOOPBACK1)
            node["pod"] = {"node": {"pod_index": v(self.pod_index[dv.pod])}}
        if dv.role == "leaf":
            node["vtep"] = self.alias(device, P.LOOPBACK1)
            node["pod"] = {"node": {"pod_index": v(self.pod_index[dv.pod]), "segments": {"edges": [
                {"node": {"name": v(s.name), "vlan_id": v(s.vlan_id), "l2_vni": v(s.l2_vni),
                          "vrf": {"node": {"name": v(s.vrf), "l3_vni": v(self.l3_vni[s.vrf])}},
                          "prefix": {"node": {"prefix": v(s.prefix)}}}} for s in self.segments[dv.pod]]},
                "stretched_segments": {"edges": [
                    {"node": {"name": v(s.name), "vlan_id": v(s.vlan_id), "l2_vni": v(s.l2_vni), "stretched": v(True),
                              "site": {"node": {"dc_index": v(self.dc_index[dv.pod])}},
                              "vrf": {"node": {"name": v(s.vrf), "l3_vni": v(self.l3_vni[s.vrf])}},
                              "prefix": {"node": {"prefix": v(s.prefix)}}}}
                    for s in self.stretched if dv.pod in s.pods]}}}
        design = {f: v(self.design.get(f)) for f in design_fields(gql)}
        out = {"DcimDevice": {"edges": [{"node": node}]}, "FabricDesign": {"edges": [{"node": design}]}}
        if dv.role == P.ROLE_POD_SPINE:
            # FabricSegment(stretched: true): every stretched segment the border runs wrote
            node["pod"] = {"node": {"name": v(dv.pod)}}
            out["FabricSegment"] = {"edges": [{"node": self.stretched_segment(s)} for s in self.stretched]}
        if dv.role == P.ROLE_SUPER_SPINE:       # border-pod boundary of the super-spines
            out["FabricSegment"] = {"edges": [{"node": {k: x for k, x in self.stretched_segment(s).items()
                                                        if k != "stretched_pods"}} for s in self.stretched]}
        if border:
            out["FabricVRF"] = {"edges": [{"node": {"name": v(x["name"]), "l3_vni": v(x["l3_vni"])}}
                                          for x in self.objs["FabricVRF"]]}
            out["FabricAttachment"] = {"edges": [{"node": self.attachment(a)} for a in self.attachments]}
            out["FabricL2Vlan"] = {"edges": [{"node": self.l2vlan(x)} for x in self.l2vlans]}
            # stretched segments of both DCs: the DCI refuses their RTs
            out["FabricSegment"] = {"edges": [{"node": {k: x for k, x in self.stretched_segment(s).items()
                                                        if k != "stretched_pods"}} for s in self.stretched]}
        return out

    def stretched_segment(self, s: P.StretchedSegment) -> dict:
        return {"name": v(s.name), "vlan_id": v(s.vlan_id), "l2_vni": v(s.l2_vni), "stretched": v(True),
                "site": {"node": {"dc_index": v(self.dc_index[s.pods[0]])}},
                "stretched_pods": {"edges": [{"node": {"name": v(p)}} for p in s.pods]}}

    def l2vlan(self, x: P.L2Vlan) -> dict:
        """An L2-only DMZ VLAN."""
        return {"name": v(x.name), "vlan_id": v(x.vlan_id),
                "switch_pair": {"node": {"name": v(x.pair), "members": {"edges": [
                    {"node": {"name": v(m)}} for m in self.pairs[x.pair].members]}}},
                "gateway_devices": {"edges": [{"node": {"name": v(d)}} for d in x.gateway_devices]}}

    def attachment(self, a: P.Attachment) -> dict:
        return {"name": v(a.name), "vlan_id": v(a.vlan_id),
                "switch_pair": {"node": {"name": v(a.pair), "members": {"edges": [
                    {"node": {"name": v(m)}} for m in self.pairs[a.pair].members]}}},
                "vrf": {"node": {"name": v(a.vrf)}}, "prefix": {"node": {"prefix": v(a.prefix)}},
                "peer_address": {"node": {"address": v(a.peer_address)}},
                "peer_asn": {"node": {"asn": v(a.peer_asn)}},
                "prefix_v6": {"node": {"prefix": v(a.prefix_v6)}} if a.prefix_v6 else {"node": None},
                "peer_address_v6": {"node": {"address": v(a.peer_address_v6)}} if a.peer_address_v6 else {"node": None},
                "peer_devices": {"edges": [{"node": {"name": v(d)}} for d in a.peer_devices]}}


def targets(dc: Dc) -> list[str]:
    names = [d.name for d in dc.devices.values() if d.pod in TARGETS["pods"]]
    names += [d.name for d in dc.devices.values() if d.role == P.ROLE_SUPER_SPINE]
    return names


def build_all() -> dict[str, dict]:
    dc = Dc([TARGETS["super_spines_of"]])
    both = Dc(["DC1", "DC2"])       # border devices: a DC1 DCI circuit is written by the DC2 run
    out = {}
    for dcx, name in [(dc, n) for n in targets(dc)] + [(both, n) for n in BORDER_TARGETS]:
        role = dcx.devices[name].role
        transform = TRANSFORM[role]
        gql = (ROOT / "queries" / f"{QUERY[role]}.gql").read_text(encoding="utf-8")
        data = dcx.reply(name, gql)
        errs = shape_errors(data, selection(gql))
        if errs:
            raise SystemExit(f"{name}: fixture does not match {transform}.gql: {errs[:5]}")
        out[name] = {"transform": transform, "data": data}
    base, variant, servers = TACACS_VARIANT
    fx = json.loads(json.dumps(out[base]))
    fx["data"]["FabricDesign"]["edges"][0]["node"]["tacacs_servers"]["value"] = servers
    out[variant] = fx
    base, variant, prefix = STRETCHED_VARIANT
    fx = json.loads(json.dumps(out[base]))
    d = fx["data"]["FabricDesign"]["edges"][0]["node"]
    dc_index = fx["data"]["DcimDevice"]["edges"][0]["node"]["site"]["node"]["dc_index"]["value"]
    pod = fx["data"]["DcimDevice"]["edges"][0]["node"]["pod"]["node"]["name"]["value"]
    fx["data"]["FabricSegment"]["edges"] = []
    for vlan in (d["stretch_vlan_first"]["value"], d["stretch_vlan_last"]["value"]):
        vni = dc_index * d["l2_vni_dc_stride"]["value"] + d["stretch_vni_offset"]["value"] + vlan
        fx["data"]["FabricSegment"]["edges"].append({"node": {
            "name": v(f"{prefix}{vlan}"), "vlan_id": v(vlan), "l2_vni": v(vni), "stretched": v(True),
            "site": {"node": {"dc_index": v(dc_index)}},
            "stretched_pods": {"edges": [{"node": {"name": v(p)}} for p in sorted(STRETCHED_PODS | {pod})]}}})
    out[variant] = fx
    return out


def dump(fixture: dict) -> str:
    return json.dumps(fixture, indent=1, sort_keys=True) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    stale = []
    for name, fixture in build_all().items():
        path = FIXTURES / f"config_{name}.json"
        if args.check:
            if not path.exists() or path.read_text(encoding="utf-8") != dump(fixture):
                stale.append(path.name)
        else:
            path.write_text(dump(fixture), encoding="utf-8")
    if stale:
        print("stale:", " ".join(stale))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
