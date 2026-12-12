"""DCI EVPN route scale: the DCI EVPN gateway limit (FabricDesign.evpn_gateway_max_routes) must hold every EVPN route
the other DC's DCI sends at full build-out (lab finding: 12000 is crossed at the 9th server pod per DC).

Model (all inputs read from objects/ + objects-scale/ and the checked-in border renders, nothing typed here):
the gateway RCF passes type-5 only, so the remote DCI sends one type-5 per prefix originated in the remote DC:
  leaves:  every leaf of every pod, one /24 per pod segment (FabricSegmentTemplate rows), leaf_pair_count * 2 leaves;
  border:  the VRF-connected prefixes of each border and service leaf (render: interfaces with `vrf X` + address),
           times the pair, plus the TRANSIT default the border leaves learn from the edges, one per address family.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
BASELINES = ROOT / "tests" / "expected-configs"


def objects(*dirs: str) -> dict[str, list[dict]]:
    """objects/ then the scale overlay; a later row with the same name updates the earlier one (infrahubctl load)."""
    by: dict[str, list[dict]] = {}
    for d in dirs:
        for f in sorted((ROOT / d).glob("*.yml")):
            for doc in yaml.safe_load_all(f.read_text(encoding="utf-8")):
                if doc and doc.get("kind") == "Object":
                    rows = by.setdefault(doc["spec"]["kind"], [])
                    for row in doc["spec"]["data"]:
                        old = next((r for r in rows if r.get("name") == row.get("name")), None)
                        rows.append(dict(row)) if old is None else old.update(row)
    return by


def vrf_prefixes(cfg: str, mgmt_vrf: str) -> int:
    """Addresses (v4 and v6) on interfaces in a non-management VRF: what `redistribute connected` in the VRF sends."""
    n, vrf = 0, None
    for ln in cfg.splitlines():
        if ln.startswith("interface "):
            vrf = None
        elif re.match(r"^   vrf \S+$", ln):
            vrf = ln.split()[1]
        elif re.match(r"^   ip(v6)? address \S+", ln) and vrf and vrf != mgmt_vrf:
            n += 1
    return n


def transit_families(cfg: str, edge_vrf: str) -> int:
    """Address families with edge peers in the edge-link VRF of a border leaf: one default route each from the edges."""
    bgp = cfg[cfg.index("\nrouter bgp "):] if "\nrouter bgp " in cfg else ""
    m = re.search(rf"^   vrf {re.escape(edge_vrf)}\n(.*?)(?=^   vrf |^!)", bgp, re.M | re.S)
    return len(re.findall(r"^      address-family ipv[46]$", m.group(1), re.M)) if m else 0


def model(by: dict, site: str, server_pods: int | None = None) -> int:
    """Type-5 routes the DCI of `site` sends to the other DC; server_pods caps the server pods (build-out step)."""
    design = by["FabricDesign"][0]
    types = {t["name"]: t for t in by["FabricPodType"]}
    segments = len(by["FabricSegmentTemplate"])
    pods = sorted((p for p in by["FabricPod"] if p["site"] == site), key=lambda p: p["pod_index"])
    total, servers = 0, 0
    for p in pods:
        t = types[p["pod_type"]]
        if t["pod_class"] == "server":
            servers += 1
            if server_pods is not None and servers > server_pods:
                continue
        total += t.get("leaf_pair_count", 0) * 2 * segments
    border = next(t for t in types.values() if t["pod_class"] == "border")
    bl = (BASELINES / f"{site}-BORDER-BL1.cfg").read_text(encoding="utf-8")
    sl = (BASELINES / f"{site}-BORDER-SL1.cfg").read_text(encoding="utf-8")
    mgmt = design["mgmt_vrf"]
    total += border["border_pair_count"] * 2 * (vrf_prefixes(bl, mgmt) + transit_families(bl, design["edge_link_vrf"]))
    total += border["service_pair_count"] * 2 * vrf_prefixes(sl, mgmt)
    return total


FULL = objects("objects", "objects-scale")
LIMIT = FULL["FabricDesign"][0]["evpn_gateway_max_routes"]
HEADROOM = FULL["FabricDesign"][0]["evpn_gateway_max_routes_headroom_percent"]


def required(count: int, headroom_percent: int) -> int:
    """Lowest allowed limit: count x headroom, rounded up to the next 1000."""
    return -(-count * headroom_percent // 100_000) * 1000
SITES = [s["name"] for s in FULL["LocationSite"]]


def test_full_build_out_fits_the_dci_evpn_limit():
    counts = {s: model(FULL, s) for s in SITES}
    assert len(counts) == 2 and all(counts.values())
    need = required(max(counts.values()), HEADROOM)
    assert HEADROOM > 100, f"headroom {HEADROOM}% leaves no room above the modelled count"
    assert LIMIT >= need, f"DCI EVPN limit {LIMIT} below {need} = ceil-to-1000({counts} x {HEADROOM}%)"


def test_model_matches_the_lab_finding():
    # the lead's model of the finding: 16,888 at full build-out, 12000 crossed at the 9th server pod per DC
    assert {model(FULL, s) for s in SITES} == {16888}
    assert model(FULL, "DC2", server_pods=8) <= 12000 < model(FULL, "DC2", server_pods=9)


def test_model_negative_controls():
    # the old limit fails the rule; one segment more raises every leaf's count; a lab-only fabric is far smaller
    assert not max(model(FULL, s) for s in SITES) <= 12000
    assert required(16888, 150) == 26000 and required(16888, 100) == 17000 and required(1000, 100) == 1000
    assert 16888 < required(16888, 150)              # the bare count no longer passes (review finding)
    more = objects("objects", "objects-scale")
    more["FabricSegmentTemplate"].append({"name": "X"})
    assert model(more, "DC1") - model(FULL, "DC1") == sum(
        t.get("leaf_pair_count", 0) * 2 for p in FULL["FabricPod"] if p["site"] == "DC1"
        for t in FULL["FabricPodType"] if t["name"] == p["pod_type"])
    assert model(objects("objects"), "DC1") < model(FULL, "DC1")
    assert vrf_prefixes("interface Vlan1\n   vrf MGMT\n   ip address 10.0.0.1/24\n", "MGMT") == 0
    assert transit_families("\nrouter bgp 1\n   vrf T\n      neighbor x remote-as 2\n!\n", "T") == 0
    assert transit_families("\nrouter bgp 1\n   vrf T\n      address-family ipv4\n      address-family ipv6\n!\n", "T") == 2
    assert vrf_prefixes("interface E1\n   vrf T\n   ip address 10.0.0.1/31\n   ipv6 address 2001:db8::1/127\n", "M") == 2
