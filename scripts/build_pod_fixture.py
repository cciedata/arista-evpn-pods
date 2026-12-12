#!/usr/bin/env python3
"""Build a pod_site query-shaped result from objects/*.yml, for offline plan runs and tests.

Usage: build_pod_fixture.py <pod name> [--objects objects] [--overlay objects-scale] [--out file]
An overlay directory is applied on top of the objects as the object load would: a row with the same kind and name
replaces the fields it sets, a new row is added.
Only the fields queries/pod_site.gql asks for are emitted; references are resolved by name as Infrahub would.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _fields(gql: str, fragment_or_root: str) -> list[str]:
    """Attribute names inside one top-level block of the query (one level deep: `name { value }`)."""
    m = re.search(rf"{fragment_or_root}[^{{]*{{(.*?)\n  }}", gql, re.S)
    return re.findall(r"^\s*(\w+) \{ value \}", m.group(1), re.M) if m else []


def load_objects(objects_dir: Path, overlay_dir: Path | None = None) -> dict[str, list[dict]]:
    by_kind: dict[str, list[dict]] = {}
    for directory in [objects_dir] + ([overlay_dir] if overlay_dir else []):
        for f in sorted(Path(directory).glob("*.yml")):
            for doc in yaml.safe_load_all(f.read_text(encoding="utf-8")):
                if doc and doc.get("kind") == "Object":
                    rows = by_kind.setdefault(doc["spec"]["kind"], [])
                    for row in doc["spec"]["data"]:
                        old = next((r for r in rows if "name" in row and r.get("name") == row["name"]), None)
                        if old is None:
                            rows.append(dict(row))
                        else:
                            old.update(row)
    return by_kind


def fid(kind: str, name: str) -> str:
    """Stand-in node id for offline runs (Infrahub ids are UUIDs)."""
    return f"{kind}:{name}"


def wrap(obj: dict, attrs: list[str]) -> dict:
    return {a: {"value": obj.get(a)} for a in attrs}


def build(pod_name: str, objects_dir: Path = ROOT / "objects", overlay_dir: Path | None = None,
          loaded: dict | None = None) -> dict:
    o = loaded if loaded is not None else load_objects(objects_dir, overlay_dir)
    by_name = {k: {x.get("name"): x for x in v} for k, v in o.items()}
    model_attrs = ["name", "height", "management_interface", "front_panel_port_count", "port_groups"]

    def model(name):
        if not name:
            return {"node": None}
        return {"node": {"id": fid("DcimDeviceType", name), **wrap(by_name["DcimDeviceType"][name], model_attrs)}}

    pod = by_name["FabricPod"][pod_name]
    site = by_name["LocationSite"][pod["site"]]
    hall = by_name["LocationHall"][pod["hall"]]
    ptype = by_name["FabricPodType"][pod["pod_type"]]
    gql = (ROOT / "queries/pod_site.gql").read_text(encoding="utf-8")
    pt_block = gql.split("\n        pod_type {")[1].split("pod_spine_model")[0]
    pt_attrs = re.findall(r"^ {12}(\w+) \{ value \}", pt_block, re.M)
    pt_node = wrap(ptype, pt_attrs)
    for rel in ("pod_spine_model", "leaf_model", "border_model"):
        pt_node[rel] = model(ptype.get(rel))
    design = by_name["FabricDesign"]["global"]
    d_attrs = re.findall(r"^ {8}(\w+) \{ value \}", gql.split("FabricDesign {")[1].split("super_spine_model")[0], re.M)
    d_node = wrap(design, d_attrs)
    d_node["super_spine_model"] = model(design["super_spine_model"])
    platform = design["platform"]
    d_node["platform"] = {"node": {"id": fid("DcimPlatform", platform)}}
    vrfs = by_name["FabricVRF"]

    def template(t):
        vrf = {"id": fid("FabricVRF", t["vrf"]), **wrap(vrfs[t["vrf"]], ["name"])}
        return {"node": {"id": fid("FabricSegmentTemplate", t["name"]),
                         **wrap(t, ["name", "vlan_id", "subnet_index"]), "vrf": {"node": vrf}}}

    templates = [template(t) for t in o.get("FabricSegmentTemplate", [])]
    site_pods = [{"node": {**wrap(p, ["name", "pod_index"]), "pod_type": {"node": wrap(
        by_name["FabricPodType"][p["pod_type"]], ["uplink_pattern", "links_per_super_spine"])}}}
        for p in o["FabricPod"] if p["site"] == pod["site"]]
    return {
        "FabricPod": {"edges": [{"node": {
            "id": fid("FabricPod", pod_name), **wrap(pod, ["name", "pod_index"]),
            "site": {"node": {"id": fid("LocationSite", site["name"]),
                              **wrap(site, ["name", "dc_index", "internet_aggregates"]),
                              "fabric_block": {"node": {
                                  "id": fid("IpamPrefix", site["fabric_block"][-1]),
                                  "prefix": {"value": site["fabric_block"][-1]},
                                  "ip_namespace": {"node": {"id": fid("IpamNamespace", site["fabric_block"][0])}}}},
                              "oob_block": {"node": {"id": fid("IpamPrefix", site["oob_block"][-1]),
                                                     "prefix": {"value": site["oob_block"][-1]}}},
                              "pods": {"edges": site_pods}}},
            "hall": {"node": {"id": fid("LocationHall", hall["name"]), **wrap(hall, ["name"])}},
            "pod_type": {"node": pt_node}}}]},
        "FabricDesign": {"edges": [{"node": d_node}]},
        "FabricSegmentTemplate": {"edges": templates},
        "FabricVRF": {"edges": [{"node": {"id": fid("FabricVRF", v["name"]),
                                          **wrap(v, ["name", "attachment_index", "vrf_role"])}}
                                for v in o.get("FabricVRF", [])]},
        "FabricStretchApproval": {"edges": [{"node": {
            "id": fid("FabricStretchApproval", a["name"]), **wrap(a, ["name", "vlan_id", "subnet_index"]),
            "vrf": {"node": {"id": fid("FabricVRF", a["vrf"]), **wrap(vrfs[a["vrf"]], ["name"])}},
            "site": {"node": wrap(by_name["LocationSite"][a["site"]], ["name"])},
            "pods": {"edges": [{"node": {
                "id": fid("FabricPod", p), **wrap(by_name["FabricPod"][p], ["name"]),
                "site": {"node": wrap(by_name["LocationSite"][by_name["FabricPod"][p]["site"]], ["name"])},
                "pod_type": {"node": wrap(by_name["FabricPodType"][by_name["FabricPod"][p]["pod_type"]],
                                          ["pod_class"])}}} for p in a["pods"]]}}}
            for a in o.get("FabricStretchApproval", [])]},
        "LocationSite": {"edges": [{"node": {**wrap(s, ["name", "dc_index"]), "pods": {"edges": [
            {"node": {**wrap(p, ["name"]), "pod_type": {"node": {**wrap(
                by_name["FabricPodType"][p["pod_type"]], ["pod_class", "dci_pair_count"]),
                "border_model": model(by_name["FabricPodType"][p["pod_type"]].get("border_model"))}}}}
            for p in o["FabricPod"] if p["site"] == s["name"]]}}} for s in o["LocationSite"]]},
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("pod")
    ap.add_argument("--objects", default=str(ROOT / "objects"))
    ap.add_argument("--overlay")
    ap.add_argument("--out")
    a = ap.parse_args()
    text = json.dumps(build(a.pod, Path(a.objects), Path(a.overlay) if a.overlay else None), indent=1,
                      sort_keys=True) + "\n"
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
    else:
        print(text, end="")


if __name__ == "__main__":
    main()
