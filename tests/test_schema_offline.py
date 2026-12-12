"""Offline checks of the schema and object files (no Infrahub needed).

Rules:
  1. every schema and object file parses as YAML;
  2. FabricDesign: every value field is optional, has no default_value and ends with a decision tag whose ids are
     in tests/fixtures/decision_ids.txt (skipped where that list is empty: the public copy has no decision tags);
  3. every attribute or relationship an object file sets exists in the schema for that kind, and dropdown values
     are valid choices;
  4. object values match the design anchors that can be checked mechanically (blocks, ASN range, pod type counts,
     VRF names, the 43-VLAN segment set, sites, halls, lab pods, EOS release);
  5. the derived numbering schemes (L2 VNI, stretch range, ASN, super-spine ports) stay inside their spaces.
Each rule is shown failing once on a broken in-memory copy (negative controls at the end).
"""

import copy
import ipaddress
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
IDS_FILE = ROOT / "tests" / "fixtures" / "decision_ids.txt"
TAG = re.compile(r"\[(?:decision):\s*([^\]]+)\]\s*$")   # (?:) keeps the export strip rule off this line
# Attributes and relationships that Infrahub's built-in generics give a node.
BUILTIN = {
    "BuiltinIPPrefix": {"prefix", "member_type", "is_pool", "ip_namespace"},
    "BuiltinIPAddress": {"address", "ip_namespace"},
    "CoreArtifactTarget": {"artifacts"},
}
DESIGN_SKIP = {"name"}
SERVER_PODS_PER_SUPER_SPINE = 14  # design anchor: the fixed super-spine holds 14 server pods with the border pod
PAIR_ROLES = {"leaf": "leaf_pair_count", "border_leaf": "border_pair_count", "service_leaf": "service_pair_count",
              "dci": "dci_pair_count", "edge": "edge_pair_count", "dmz": "dmz_pair_count"}


# ---------------------------------------------------------------- loading
def config():
    return yaml.safe_load((ROOT / ".infrahub.yml").read_text())


def files(entries, suffix=".yml"):
    out = []
    for entry in entries:
        path = ROOT / entry
        out += sorted(path.rglob(f"*{suffix}")) if path.is_dir() else [path]
    return out


def schema_files():
    return files(config()["schemas"])


def object_files():
    return files(config()["objects"])


def load_schemas():
    return [yaml.safe_load(p.read_text()) for p in schema_files()]


def load_objects():
    """[(kind, row)] for every row of every object file."""
    rows = []
    for p in object_files():
        for d in yaml.safe_load_all(p.read_text()):
            if d:
                rows += [(d["spec"]["kind"], r) for r in d["spec"]["data"]]
    return rows


def decision_ids():
    """Ids from the fixture; each line is one decision tag, so the public scrub leaves the file empty."""
    return {i.strip() for line in IDS_FILE.read_text().splitlines() for m in TAG.findall(line) for i in m.split(",")}


def index(schemas):
    """kind -> {"fields": {name: definition}, "inherit": [...], "hierarchical": bool} with extensions applied."""
    idx = {}
    for s in schemas:
        for group in ("generics", "nodes"):
            for n in s.get(group) or []:
                kind = n["namespace"] + n["name"]
                fields = {a["name"]: a for a in n.get("attributes") or []}
                fields.update({r["name"]: r for r in n.get("relationships") or []})
                idx[kind] = {"fields": fields, "inherit": n.get("inherit_from") or [],
                             "hierarchical": bool(n.get("hierarchical")), "parent": n.get("parent")}
    # Core kinds an object file may create (not in the repo schemas): generator target groups.
    idx["CoreStandardGroup"] = {"fields": {"name": {}, "label": {}, "description": {}}, "inherit": [],
                                "hierarchical": False}
    for s in schemas:
        for ext in (s.get("extensions") or {}).get("nodes") or []:
            fields = idx.setdefault(ext["kind"], {"fields": {}, "inherit": [], "hierarchical": False})["fields"]
            fields.update({a["name"]: a for a in ext.get("attributes") or []})
            fields.update({r["name"]: r for r in ext.get("relationships") or []})
    return idx


def all_fields(idx, kind):
    node = idx[kind]
    fields = dict(node["fields"])
    hierarchical = node["hierarchical"] or node.get("parent") is not None
    for g in node["inherit"]:
        if g in BUILTIN:
            fields.update({f: {} for f in BUILTIN[g]})
        elif g in idx:
            fields.update(all_fields(idx, g))
            hierarchical = hierarchical or idx[g]["hierarchical"]
    if hierarchical:
        fields.update({"parent": {}, "children": {}})
    # every schema node can join groups (CoreNode.member_of_groups); a group cannot: the live object load refused
    # member_of_groups on CoreStandardGroup ("not a valid attribute or relationship")
    if not kind.startswith("Core"):
        fields.setdefault("member_of_groups", {"peer": "CoreStandardGroup", "cardinality": "many"})
    return fields


# ---------------------------------------------------------------- rules (each returns a list of errors)
def rule_yaml_parses(texts):
    errors = []
    for name, text in texts.items():
        try:
            list(yaml.safe_load_all(text))
        except yaml.YAMLError as exc:
            errors.append(f"{name}: {exc.__class__.__name__}")
    return errors


def design_node(schemas):
    for s in schemas:
        for n in s.get("nodes") or []:
            if n["namespace"] + n["name"] == "FabricDesign":
                return n
    return None


def rule_design_fields(node, ids):
    errors = []
    if node is None:
        return ["FabricDesign missing"]
    for f in (node.get("attributes") or []) + (node.get("relationships") or []):
        if f["name"] in DESIGN_SKIP:
            continue
        if f.get("optional") is not True:
            errors.append(f"{f['name']}: not optional")
        if "default_value" in f:
            errors.append(f"{f['name']}: has default_value")
        m = TAG.search(f.get("description") or "")
        if not m:
            errors.append(f"{f['name']}: no decision tag")
            continue
        for i in (x.strip() for x in m.group(1).split(",")):
            if i not in ids:
                errors.append(f"{f['name']}: unknown decision {i}")
    return errors


def rule_object_fields(idx, rows):
    errors = []
    for kind, row in rows:
        if kind not in idx:
            errors.append(f"{kind}: kind not in schema")
            continue
        fields = all_fields(idx, kind)
        for key, value in row.items():
            if key not in fields:
                errors.append(f"{kind} {row.get('name', row)}: {key} not in schema")
                continue
            choices = fields[key].get("choices")
            if choices and value not in {c["name"] for c in choices}:
                errors.append(f"{kind} {row.get('name')}: {key}={value} not a choice")
    return errors


def rule_references(idx, rows):
    """Every relationship peer is a schema kind; every name an object file points at exists in the object files."""
    errors = []
    known = set(idx) | set(BUILTIN) | {"BuiltinTag"}
    for kind, node in idx.items():
        for f in node["fields"].values():
            if "peer" in f and f["peer"] not in known:
                errors.append(f"{kind}.{f['name']}: peer {f['peer']} not in schema")
    names = {}
    for kind, row in rows:
        key = ["default", row["prefix"]] if "prefix" in row else row.get("name")
        for k in [kind] + idx.get(kind, {}).get("inherit", []):
            names.setdefault(k, []).append(key)
    for kind, row in rows:
        fields = all_fields(idx, kind) if kind in idx else {}
        for key, value in row.items():
            peer = fields.get(key, {}).get("peer") or ("LocationGeneric" if key == "parent" else None)
            if not peer:
                continue
            many = fields.get(key, {}).get("cardinality") == "many"
            for v in value if many else [value]:
                if v not in names.get(peer, []):
                    errors.append(f"{kind} {row.get('name')}: {key} -> {v!r} not found as {peer}")
    return errors


def rule_pod_unique(schemas, rows):
    """FabricPod is unique per (site, pod_index) in the schema, and no two pod objects share that pair."""
    errors = []
    node = next((n for s in schemas for n in s.get("nodes") or [] if n["namespace"] + n["name"] == "FabricPod"), {})
    if ["site", "pod_index__value"] not in (node.get("uniqueness_constraints") or []):
        errors.append("FabricPod lacks the [site, pod_index__value] uniqueness constraint")
    seen = set()
    for p in by_kind(rows, "FabricPod"):
        key = (p.get("site"), p.get("pod_index"))
        if key in seen:
            errors.append(f"two pods with pod_index {key[1]} in {key[0]}")
        seen.add(key)
    return errors


def rule_placement(rows):
    """Every switch has a home: rack counts, pair role order and model heights are Infrahub values."""
    errors = []
    d = (by_kind(rows, "FabricDesign") or [{}])[0]
    for t in by_kind(rows, "FabricPodType"):
        order = t.get("pair_role_order") or []
        counted = {r for r, f in PAIR_ROLES.items() if t.get(f)}
        if sorted(order) != sorted(counted) or len(set(order)) != len(order):
            errors.append(f"pod type {t['name']}: pair_role_order {order} != roles with pairs {sorted(counted)}")
        pairs = sum(t.get(f) or 0 for f in PAIR_ROLES.values())
        racks = (t.get("server_rack_count") or 0) + (t.get("network_rack_count") or 0)
        if t.get("network_rack_count") is None or t.get("server_rack_count") is None:
            errors.append(f"pod type {t['name']}: rack counts missing")
        elif t.get("pod_class") == "border" and t["network_rack_count"] * d.get("leaf_pairs_per_rack", 0) < pairs:
            errors.append(f"pod type {t['name']}: {pairs} pairs do not fit {racks} racks")
        elif t.get("pod_class") != "border" and t["server_rack_count"] * d.get("leaf_pairs_per_rack", 0) < pairs:
            errors.append(f"pod type {t['name']}: {pairs} leaf pairs do not fit {racks} racks")
    boxes = (d.get("super_spine_planes") or 0) * (d.get("super_spine_boxes_per_plane") or 0)
    if not d.get("super_spine_rack_count") or boxes % d["super_spine_rack_count"]:
        errors.append("super_spine_rack_count missing or does not split the super-spines evenly")
    for m in by_kind(rows, "DcimDeviceType"):
        if not m.get("height") or "height_verified" not in m:
            errors.append(f"{m['name']}: height or height_verified not set")
    return errors


def by_kind(rows, kind):
    return [r for k, r in rows if k == kind]


def rule_design_anchors(rows):
    errors = []

    def expect(what, got, want):
        if got != want:
            errors.append(f"{what}: {got!r} != {want!r}")

    design = (by_kind(rows, "FabricDesign") or [{}])[0]
    sites = {s["name"]: s for s in by_kind(rows, "LocationSite")}
    expect("sites", sorted(sites), ["DC1", "DC2"])
    expect("design dc_count", design.get("dc_count"), 2)
    # DC fabric and OOB blocks
    expect("DC1 fabric block", sites.get("DC1", {}).get("fabric_block"), ["default", "10.64.0.0/11"])
    expect("DC2 fabric block", sites.get("DC2", {}).get("fabric_block"), ["default", "10.96.0.0/11"])
    expect("DC1 OOB block", sites.get("DC1", {}).get("oob_block"), ["default", "10.200.0.0/16"])
    expect("DC2 OOB block", sites.get("DC2", {}).get("oob_block"), ["default", "10.201.0.0/16"])
    prefixes = {p["prefix"] for p in by_kind(rows, "IpamPrefix")}
    for s in sites.values():
        for rel in ("fabric_block", "oob_block"):
            if s.get(rel) and s[rel][1] not in prefixes:
                errors.append(f"{s['name']} {rel} {s[rel][1]} has no IpamPrefix object")
    expect("dc block length", design.get("dc_block_prefix_length"), 11)
    expect("pod block length", design.get("pod_block_prefix_length"), 18)
    expect("oob block length", design.get("oob_block_prefix_length"), 16)
    # ASN range
    expect("asn_range_first", design.get("asn_range_first"), 4200000000)
    expect("asn_range_last", design.get("asn_range_last"), 4294967294)
    # pod counts, halls, super-spines
    expect("server pods per DC", design.get("server_pods_per_dc"), 13)
    expect("halls per DC", design.get("halls_per_dc"), 4)
    halls = by_kind(rows, "LocationHall")
    for dc in sites:
        expect(f"{dc} server halls", sorted(h["hall_index"] for h in halls if h["parent"] == dc and h["hall_index"]),
               [1, 2, 3, 4])
    expect("super-spines per DC", design.get("super_spine_planes", 0) * design.get("super_spine_boxes_per_plane", 0),
           8)
    types = {t["name"]: t for t in by_kind(rows, "FabricPodType")}
    for name in ("server", "lab"):
        expect(f"{name} pod spine links per super-spine", types.get(name, {}).get("links_per_super_spine"), 4)
    expect("leaf uplinks", len(design.get("leaf_uplink_ports") or []) * design.get("leaf_uplinks_per_pod_spine", 0),
           4)
    expect("pod spine downlinks", len(design.get("pod_spine_downlink_ports") or []), 32)
    expect("pod spine uplinks", len(design.get("pod_spine_uplink_ports") or []), 8)
    expect("servers per rack", design.get("servers_per_rack"), 32)
    types = {t["name"]: t for t in by_kind(rows, "FabricPodType")}
    server, lab, border = types.get("server", {}), types.get("lab", {}), types.get("border", {})
    expect("server pod spines", server.get("pod_spine_count"), 4)
    expect("server pod switches", server.get("pod_spine_count", 0) + 2 * server.get("leaf_pair_count", 0), 36)
    expect("lab pod spines", lab.get("pod_spine_count"), 4)
    expect("lab pod leaf pairs", lab.get("leaf_pair_count"), 4)
    attached = 2 * sum(border.get(f"{r}_pair_count", 0) for r in ("border", "service", "dci"))
    expect("border pod switches to super-spines", attached, 6)
    expect("border pod attached roles", sorted(border.get("super_spine_attached_roles") or []),
           ["border_leaf", "dci", "service_leaf"])
    expect("border uplinks reach every super-spine", len(design.get("border_uplink_ports") or []), 8)
    expect("border ports per super-spine",
           len(design.get("super_spine_border_ports") or []) // max(border.get("links_per_super_spine") or 1, 1),
           attached)
    # models and EOS release
    expect("leaf model", server.get("leaf_model"), "DCS-7050SX3-48YC8")
    expect("pod spine model", server.get("pod_spine_model"), "DCS-7050CX4M-48D8")
    expect("super-spine model", design.get("super_spine_model"), "DCS-7060DX5-64S")
    expect("border model", border.get("border_model"), "DCS-7280CR3A-24D12")
    expect("EOS release", [p.get("os_version") for p in by_kind(rows, "DcimPlatform")], ["4.36.2F"])
    # tenancy
    expect("VRFs", sorted(v["name"] for v in by_kind(rows, "FabricVRF")),
           sorted(["PROD", "DEV", "CITRIX", "REPLICATION", "TRANSIT"]))
    segs = by_kind(rows, "FabricSegmentTemplate")
    expect("segments per pod", len(segs), 43)
    expect("unique VLAN ids", len({s["vlan_id"] for s in segs}), len(segs))
    expect("segment prefix length", design.get("segment_prefix_length"), 24)
    # internet edge, firewalls, DCI
    expect("edge pairs per DC", border.get("edge_pair_count"), 1)
    expect("ISP routers per edge", design.get("isp_routers_per_edge"), 2)
    expect("firewall clusters attach to", design.get("firewall_attach_role"), "service_leaf")
    port_speed = {p: g["speed_gbps"] for m in by_kind(rows, "DcimDeviceType") if m["name"] == border.get("border_model")
                  for g in m.get("port_groups") or [] for p in g["interfaces"]}
    edge_switches = 2 * (border.get("edge_pair_count") or 0)
    isp_ports = (design.get("edge_isp_ports") or [])[:design.get("isp_links_per_edge_switch") or 0]
    expect("Gb/s per ISP router", edge_switches * sum(port_speed.get(p, 0) for p in isp_ports), 1600)
    expect("DCI Gb/s per DC", 2 * (border.get("dci_pair_count") or 0) * sum(
        port_speed.get(p, 0) for p in design.get("dci_circuit_ports") or []), 3200)
    expect("firewall ports are 100G", {port_speed.get(p) for p in design.get("firewall_switch_ports") or []}, {100})
    expect("DMZ ports are 100G", {port_speed.get(p) for p in design.get("dmz_switch_ports") or []}, {100})   #
    vrf_names = {v["name"] for v in by_kind(rows, "FabricVRF")}
    # one firewall cluster per VRF, 2 units, cluster index = the VRF's attachment_index
    att = {v["name"]: v.get("attachment_index") for v in by_kind(rows, "FabricVRF")}
    clusters = design.get("firewall_clusters") or []
    expect("firewall clusters, one per VRF", sorted(v for c in clusters for v in c.get("vrfs") or []), sorted(att))
    for c in clusters:
        vrfs = c.get("vrfs") or [""]
        if len(vrfs) != 1 or c.get("units") != 2 or c.get("index") != att.get(vrfs[0]):
            errors.append(f"firewall cluster {c.get('name')}: want 1 VRF, 2 units, index = its VRF attachment_index")
    # IPv6 up to the DMZ only, documentation /48 per DC
    expect("IPv6 VRFs", design.get("ipv6_vrfs"), ["TRANSIT"])
    for dc, want in (("DC1", "2001:db8:1::/48"), ("DC2", "2001:db8:2::/48")):
        expect(f"{dc} IPv6 aggregate", [a for a in sites.get(dc, {}).get("internet_aggregates") or [] if ":" in a],
               [want])
    # DMZ pair L2-only off a firewall cluster
    if design.get("dmz_firewall_vrf") not in att or not design.get("dmz_vlan_count"):
        errors.append("DMZ: dmz_firewall_vrf must name a VRF with a cluster, with DMZ VLANs")
    for c in design.get("firewall_clusters") or []:
        if not set(c.get("vrfs") or []) <= vrf_names:
            errors.append(f"firewall cluster {c.get('name')}: VRFs {c.get('vrfs')} not all FabricVRF objects")
    # lab pod set
    pods = by_kind(rows, "FabricPod")
    for dc, want in (("DC1", 2), ("DC2", 1)):
        expect(f"{dc} lab pods", sum(1 for p in pods if p["site"] == dc and p["pod_type"] == "lab"), want)
        expect(f"{dc} border pods", sum(1 for p in pods if p["site"] == dc and p["pod_type"] == "border"), 1)
    return errors


def rule_schemes(rows):
    errors = []
    d = (by_kind(rows, "FabricDesign") or [{}])[0]
    segs = by_kind(rows, "FabricSegmentTemplate")
    dcs = [s["dc_index"] for s in by_kind(rows, "LocationSite")]
    vlans = [s["vlan_id"] for s in segs]
    models = {m["name"]: m for m in by_kind(rows, "DcimDeviceType")}
    types = {m["name"]: m for m in by_kind(rows, "FabricPodType")}
    try:
        top = max(dcs) * d["l2_vni_dc_stride"] + d["stretch_vni_offset"] + d["stretch_vlan_last"]
        if top >= 2**24:
            errors.append(f"L2 VNI {top} outside 24 bits")
        if max(vlans) >= d["l2_vni_pod_stride"] or d["stretch_vlan_last"] >= d["l2_vni_pod_stride"]:
            errors.append("VLAN ID reaches the next pod's VNI block")
        if (d["l2_vni_pod_index_max"] + 1) * d["l2_vni_pod_stride"] > d["stretch_vni_offset"]:
            errors.append("pod VNIs reach the stretch VNI range")
        if d["l2_vni_dc_stride"] < d["stretch_vni_offset"] + d["l2_vni_pod_stride"]:
            errors.append("stretch VNIs reach the next DC")
        if any(d["stretch_vlan_first"] <= v <= d["stretch_vlan_last"] for v in vlans):
            errors.append("a pod VLAN is inside the stretch range")
        l3 = [v["l3_vni"] for v in by_kind(rows, "FabricVRF")]
        if max(l3) >= min(dcs) * d["l2_vni_dc_stride"]:
            errors.append("L3 VNIs overlap L2 VNIs")
        asn_top = d["asn_range_first"] + max(dcs) * d["asn_dc_stride"] + d["l2_vni_pod_index_max"] * d[
            "asn_pod_stride"] + d["asn_pod_stride"] - 1
        if asn_top > d["asn_range_last"]:
            errors.append(f"ASN {asn_top} past the range")
        ss_ports = models[d["super_spine_model"]]["front_panel_port_count"]
        pods_max = (ss_ports - len(d["super_spine_border_ports"])) // types["server"]["links_per_super_spine"]
        if pods_max < SERVER_PODS_PER_SUPER_SPINE:
            errors.append(f"super-spines hold {pods_max} server pods, need {SERVER_PODS_PER_SUPER_SPINE}")
        if pods_max < d["server_pods_per_dc"]:
            errors.append("super-spines cannot hold the baseline pods")
        idx = sorted(s["subnet_index"] for s in segs) + [d["loopback0_subnet_index"], d["vtep_subnet_index"]]
        per_pod = 2 ** (d["segment_prefix_length"] - d["pod_block_prefix_length"])
        if len(set(idx)) != len(idx) or max(idx) >= per_pod:
            errors.append("pod /18 subnet indexes clash or exceed the block")
        central = [d["loopback0_subnet_index"], d["vtep_subnet_index"], d["firewall_attachment_subnet_index"],
                   d["external_link_subnet_index"], d["dci_link_subnet_index"]]
        if len(set(central)) != len(central) or max(central) >= per_pod:
            errors.append("central /18 subnet indexes clash or exceed the block")
        # attachment VLAN and /29 from each VRF's attachment_index
        att_index = [v.get("attachment_index") for v in by_kind(rows, "FabricVRF")]
        if None in att_index or len(set(att_index)) != len(att_index):
            errors.append(f"FabricVRF attachment_index missing or repeated: {att_index}")
        att_vlans = [d["firewall_attachment_vlan_base"] + i for i in att_index if i is not None]
        att_vlans += [d["dmz_vlan_base"] + k for k in range(d["dmz_vlan_count"])]       #
        if len(set(att_vlans)) != len(att_vlans):
            errors.append("DMZ VLANs overlap firewall attachment VLANs")
        dmz24 = list(range(d["dmz_subnet_index_first"], d["dmz_subnet_index_first"] + d["dmz_vlan_count"]))
        if not dmz24:
            errors.append("dmz_vlan_count below 1: the DMZ pair needs a VLAN")
        elif set(dmz24) & {d["loopback0_subnet_index"], d["vtep_subnet_index"], d["firewall_attachment_subnet_index"],
                         d["external_link_subnet_index"], d["dci_link_subnet_index"]} or max(dmz24) >= per_pod:
            errors.append("DMZ /24 indexes clash with the central /24s or leave the /18")
        if max(att_vlans) > d["vlan_id_max"] or d["vlan_id_max"] > 4094 or any(
                d["stretch_vlan_first"] <= v <= d["stretch_vlan_last"] or v in vlans for v in att_vlans):
            errors.append("firewall attachment VLANs leave 1-4094 or hit the stretch range or a pod VLAN")
        size = 2 ** (32 - d["segment_prefix_length"])
        if (max(att_index) + 1) * 2 ** (32 - d["firewall_attachment_prefix_length"]) > size:
            errors.append("firewall attachment subnets do not fit their /24")
        # IPv6 /64 plan inside each DC /48
        v6_att = [d["v6_attachment_subnet_index_first"] + v["attachment_index"] for v in by_kind(rows, "FabricVRF")
                  if v["name"] in d["ipv6_vrfs"]]
        v6_dmz = [d["v6_dmz_subnet_index_first"] + k for k in range(d["dmz_vlan_count"])]
        v6_all = [d["v6_link_subnet_index"], d["v6_isp_link_subnet_index"], *v6_att, *v6_dmz]
        for s in by_kind(rows, "LocationSite"):
            for a in (ipaddress.ip_network(x) for x in s.get("internet_aggregates") or []):
                if a.version == 6 and (len(set(v6_all)) != len(v6_all)
                                       or max(v6_all) >= 2 ** (d["v6_subnet_prefix_length"] - a.prefixlen)):
                    errors.append(f"{s['name']}: IPv6 /64 indexes clash or leave {a}")
        if d["p2p_link_v6_prefix_length"] != 127:
            errors.append("IPv6 point-to-point links are /127 (RFC 6164)")
        per_dc = 2 ** (d["pod_block_prefix_length"] - d["dc_block_prefix_length"])
        if not d["l2_vni_pod_index_max"] < d["stretch_block_index"] < per_dc or d["central_block_index"] != 0:
            errors.append("DC block layout clashes")
        for s in by_kind(rows, "IpamPrefix"):
            ipaddress.ip_network(s["prefix"])
    except (KeyError, TypeError, ValueError) as exc:
        errors.append(f"scheme value missing or bad: {exc!r}")
    return errors


# ---------------------------------------------------------------- tests on the real repo
@pytest.fixture(scope="module")
def schemas():
    return load_schemas()


@pytest.fixture(scope="module")
def rows():
    return load_objects()


def test_yaml_parses():
    texts = {str(p): p.read_text() for p in schema_files() + object_files()}
    assert len(texts) >= 10
    assert rule_yaml_parses(texts) == []


def test_design_fields(schemas):
    ids = decision_ids()
    if not ids:
        pytest.skip("no decision id list (public copy)")
    assert rule_design_fields(design_node(schemas), ids) == []


def test_object_fields(schemas, rows):
    assert rule_object_fields(index(schemas), rows) == []


def test_references(schemas, rows):
    assert rule_references(index(schemas), rows) == []


def test_design_anchors(rows):
    assert rule_design_anchors(rows) == []


def test_schemes(rows):
    assert rule_schemes(rows) == []


def test_pod_unique(schemas, rows):
    assert rule_pod_unique(schemas, rows) == []


def test_placement(rows):
    assert rule_placement(rows) == []


def test_one_design_object(rows):
    assert [r["name"] for r in by_kind(rows, "FabricDesign")] == ["global"]


# ---------------------------------------------------------------- negative controls
def test_negative_yaml():
    assert rule_yaml_parses({"bad.yml": "a: [1, 2\nb: c: d\n"})


def test_negative_design_fields(schemas):
    ids = decision_ids()
    if not ids:
        pytest.skip("no decision id list (public copy)")
    node = design_node(schemas)
    for mutate in (
        lambda a: a.update(optional=False),
        lambda a: a.update(default_value=1),
        lambda a: a.update(description="no tag here"),
        lambda a: a.update(description="bad id"),
    ):
        bad = copy.deepcopy(node)
        mutate(bad["attributes"][1])
        assert rule_design_fields(bad, ids), mutate


def test_negative_object_fields(schemas, rows):
    idx = index(schemas)
    bad = copy.deepcopy(rows)
    bad.append(("FabricPodType", {"name": "x", "spine_count": 4}))
    assert rule_object_fields(idx, bad)
    bad = copy.deepcopy(rows)
    bad.append(("FabricPodType", {"name": "x", "pod_class": "giant"}))
    assert rule_object_fields(idx, bad)
    assert rule_object_fields(idx, [("FabricNoSuchKind", {"name": "x"})])


def test_negative_references(schemas, rows):
    idx = index(schemas)
    bad = copy.deepcopy(rows)
    next(r for k, r in bad if k == "FabricPod")["hall"] = "DC1-H9"
    assert rule_references(idx, bad)
    bad_idx = copy.deepcopy(idx)
    bad_idx["FabricPod"]["fields"]["site"]["peer"] = "LocationCampus"
    assert rule_references(bad_idx, rows)


@pytest.mark.parametrize("kind,key,value", [
    ("LocationSite", "fabric_block", ["default", "10.24.0.0/11"]),
    ("FabricDesign", "asn_range_first", 64512),
    ("FabricDesign", "pod_block_prefix_length", 17),
    ("FabricPodType", "leaf_pair_count", 15),
    ("FabricVRF", "name", "PARTNER"),
    ("FabricDesign", "super_spine_planes", 3),
    ("DcimPlatform", "os_version", "4.34.1F"),
    ("FabricDesign", "isp_routers_per_edge", 3),
    ("FabricDesign", "firewall_attach_role", "border_leaf"),
    ("FabricDesign", "dci_circuit_ports", ["Ethernet33/1", "Ethernet34/1"]),
    ("FabricDesign", "isp_links_per_edge_switch", 1),
    ("FabricDesign", "firewall_clusters", [{"name": "FW1", "units": 2, "vrfs": ["PARTNER"]}]),
    ("FabricDesign", "firewall_clusters", [{"name": "FW1", "index": 0, "units": 2,
                                            "vrfs": ["PROD", "DEV", "CITRIX", "REPLICATION", "TRANSIT"]}]),
    ("FabricDesign", "dmz_firewall_vrf", "PARTNER"),
    ("FabricDesign", "ipv6_vrfs", ["TRANSIT", "PROD"]),
    ("LocationSite", "internet_aggregates", ["198.18.0.0/22", "2001:db8:2::/48"]),
    ("FabricDesign", "dmz_switch_ports", ["Ethernet25/1", "Ethernet26/1"]),
])
def test_negative_design_anchors(rows, kind, key, value):
    bad = copy.deepcopy(rows)
    next(r for k, r in bad if k == kind)[key] = value
    assert rule_design_anchors(bad)


def test_negative_design_anchors_segment_count(rows):
    bad = [(k, r) for k, r in copy.deepcopy(rows) if not (k == "FabricSegmentTemplate" and r["vlan_id"] == 1598)]
    assert rule_design_anchors(bad)


@pytest.mark.parametrize("key,value", [
    ("l2_vni_dc_stride", 9000000),
    ("stretch_vlan_first", 1010),
    ("l2_vni_pod_index_max", 95),
    ("vtep_subnet_index", 0),
    ("dci_link_subnet_index", 62),
    ("firewall_attachment_vlan_base", 3100),
    ("firewall_attachment_vlan_base", 4093),
    ("dmz_vlan_base", 3802),
    ("dmz_subnet_index_first", 59),
    ("dmz_vlan_count", 0),
    ("v6_dmz_subnet_index_first", 0),
    ("p2p_link_v6_prefix_length", 64),
    ("v6_isp_link_subnet_index", 512),      # the ISP /64 on the first DMZ /64
    ("dmz_subnet_index_first", 52),      # 52..59: only the last DMZ /24 hits the DCI /24
    ("super_spine_border_ports", [f"Ethernet{i}/1" for i in range(51, 65)]),
])
def test_negative_schemes(rows, key, value):
    bad = copy.deepcopy(rows)
    next(r for k, r in bad if k == "FabricDesign")[key] = value
    assert rule_schemes(bad)


def test_negative_pod_unique(schemas, rows):
    bad = copy.deepcopy(rows)
    bad.append(("FabricPod", {"name": "DC1-POD99", "pod_index": 1, "site": "DC1", "hall": "DC1-H3", "pod_type": "lab"}))
    assert rule_pod_unique(schemas, bad)
    bad_schemas = copy.deepcopy(schemas)
    for s in bad_schemas:
        for n in s.get("nodes") or []:
            n.pop("uniqueness_constraints", None)
    assert rule_pod_unique(bad_schemas, rows)


@pytest.mark.parametrize("kind,mutate", [
    ("FabricPodType", lambda r: r.pop("network_rack_count")),
    ("FabricPodType", lambda r: r.update(pair_role_order=[])),
    ("FabricDesign", lambda r: r.pop("super_spine_rack_count")),
    ("DcimDeviceType", lambda r: r.pop("height")),
    ("DcimDeviceType", lambda r: r.pop("height_verified")),
])
def test_negative_placement(rows, kind, mutate):
    bad = copy.deepcopy(rows)
    mutate(next(r for k, r in bad if k == kind))
    assert rule_placement(bad)


def test_negative_border_rack_capacity(rows):
    bad = copy.deepcopy(rows)
    next(r for k, r in bad if k == "FabricPodType" and r["name"] == "border")["network_rack_count"] = 4
    assert rule_placement(bad)


# Infrahub refuses a schema description longer than 128 characters (server error seen on the load).
DESCRIPTION_MAX = 128


def _long_descriptions(docs):
    bad = []
    for path, doc in docs:
        for kind in ("nodes", "generics"):
            for node in doc.get(kind) or []:
                items = [node] + list(node.get("attributes") or []) + list(node.get("relationships") or [])
                bad += [f"{path}:{node['name']}.{i.get('name', '')}" for i in items
                        if len(str(i.get("description") or "")) > DESCRIPTION_MAX]
    return bad


def _schema_docs():
    import glob
    return [(p, yaml.safe_load(open(p))) for p in sorted(glob.glob(str(ROOT / "schemas" / "**" / "*.yml"), recursive=True))]


def test_schema_descriptions_fit_infrahub_limit():
    assert _long_descriptions(_schema_docs()) == []


def test_schema_description_limit_negative_control():
    docs = _schema_docs()
    path, doc = docs[0]
    node = (doc.get("nodes") or doc.get("generics"))[0]
    node["description"] = "x" * (DESCRIPTION_MAX + 1)
    assert _long_descriptions([(path, doc)]) != []


# Infrahub refuses a uniqueness constraint on a relationship that is not mandatory (server error on the load).
def _optional_constraint_rels(docs):
    bad = []
    for path, doc in docs:
        for node in doc.get("nodes") or []:
            rels = {r["name"]: r for r in node.get("relationships") or []}
            for constraint in node.get("uniqueness_constraints") or []:
                for part in constraint:
                    rel = rels.get(part.split("__")[0])
                    if rel is not None and rel.get("optional", True):
                        bad.append(f"{path}:{node['name']}.{rel['name']}")
    return bad


def test_constraint_relationships_are_mandatory():
    assert _optional_constraint_rels(_schema_docs()) == []


def test_constraint_relationship_negative_control():
    for path, doc in _schema_docs():
        for node in doc.get("nodes") or []:
            if node.get("uniqueness_constraints"):
                rels = {r["name"]: r for r in node.get("relationships") or []}
                for constraint in node["uniqueness_constraints"]:
                    for part in constraint:
                        if part.split("__")[0] in rels:
                            rels[part.split("__")[0]]["optional"] = True
                            assert _optional_constraint_rels([(path, doc)]) != []
                            return
    pytest.fail("no relationship-based uniqueness constraint found to mutate")


# The SDK sends JSON attribute values as GraphQL object literals, so every key inside them must be a valid
# GraphQL name (the object load failed on keys like "25g").
GRAPHQL_NAME = re.compile(r"^[_A-Za-z][_0-9A-Za-z]*$")


def _bad_json_keys(value, where=""):
    bad = []
    if isinstance(value, dict):
        for k, v in value.items():
            if not GRAPHQL_NAME.match(str(k)):
                bad.append(f"{where}.{k}")
            bad += _bad_json_keys(v, f"{where}.{k}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            bad += _bad_json_keys(v, f"{where}[{i}]")
    return bad


def _object_json_values():
    import glob
    out = []
    for path in sorted(glob.glob(str(ROOT / "objects" / "*.yml"))):
        for doc in yaml.safe_load_all(open(path)):
            for i, item in enumerate(((doc or {}).get("spec") or {}).get("data") or []):
                for key, val in item.items():
                    if isinstance(val, (dict, list)) and not (isinstance(val, list) and all(isinstance(x, str) for x in val)):
                        out.append((f"{Path(path).name}[{i}].{key}", val))
    return out


def test_object_json_keys_are_graphql_names():
    bad = [b for where, val in _object_json_values() for b in _bad_json_keys(val, where)]
    assert bad == []


def test_object_json_keys_negative_control():
    assert _bad_json_keys({"25g": ["Ethernet1"]}, "x") == ["x.25g"]
    assert _bad_json_keys([{"speed_gbps": 25, "interfaces": []}], "x") == []


# ------------------------------------------------------- generator-facing model: inventory hops, cables, groups
# One-hop device relationships the inventory groups by (pod.name, site.name, hall.name); site and hall are mandatory
# (every device sits in a rack of a hall of a DC), pod optional (OOB switches, firewalls, test hosts).
DEVICE_HOPS = {"pod": ("FabricPod", True), "site": ("LocationSite", False), "hall": ("LocationHall", False)}


def rule_generator_model(idx):
    errors = []
    dev = all_fields(idx, "DcimDevice")
    for name, (peer, optional) in DEVICE_HOPS.items():
        f = dev.get(name, {})
        if f.get("peer") != peer or f.get("cardinality") != "one" or bool(f.get("optional", True)) != optional:
            errors.append(f"DcimDevice.{name}: want one {peer}, optional {optional}")
    if "primary_address" not in dev:
        errors.append("DcimDevice.primary_address missing")
    cable = idx.get("DcimCable")
    if cable is None or "DcimConnector" not in cable["inherit"] or \
            "connected_endpoints" not in all_fields(idx, "DcimCable"):
        errors.append("DcimCable must inherit DcimConnector (connected_endpoints)")
    elif cable["fields"].get("name", {}).get("unique") is not True:
        errors.append("DcimCable.name must be unique (human-friendly id)")
    return errors


def test_generator_model(schemas):
    assert rule_generator_model(index(schemas)) == []


@pytest.mark.parametrize("mutate", ["drop_site", "hall_optional", "no_cable"])
def test_negative_generator_model(schemas, mutate):
    idx = copy.deepcopy(index(schemas))
    if mutate == "drop_site":
        idx["DcimDevice"]["fields"].pop("site")
    elif mutate == "hall_optional":
        idx["DcimDevice"]["fields"]["hall"]["optional"] = True
    else:
        idx.pop("DcimCable")
    assert rule_generator_model(idx)


def test_negative_group_membership(schemas, rows):
    bad = copy.deepcopy(rows)
    for kind, row in bad:
        if kind == "FabricPod":
            row["member_of_groups"] = ["no-such-group"]
            break
    assert any("no-such-group" in e for e in rule_references(index(schemas), bad))


def _group_rows_with_membership(rows):
    return [row["name"] for kind, row in rows if kind == "CoreStandardGroup" and "member_of_groups" in row]


def test_groups_do_not_join_groups(schemas, rows):
    assert _group_rows_with_membership(rows) == []
    assert not [e for e in rule_object_fields(index(schemas), rows) if e.startswith("CoreStandardGroup")]


def test_groups_do_not_join_groups_negative_control(schemas, rows):
    bad = copy.deepcopy(rows)
    for kind, row in bad:
        if kind == "CoreStandardGroup":
            row["member_of_groups"] = ["config-sync-targets"]
            break
    assert _group_rows_with_membership(bad)
    assert any("member_of_groups not in schema" in e for e in rule_object_fields(index(schemas), bad))
