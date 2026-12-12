"""Offline tests of lab/fullab/ops_infrahub.py (OPS-3 Infrahub side): pool ranges from Infrahub values, affected transforms
from the repo's own queries, affected devices from the inventory groups."""
from pathlib import Path

import pytest
import yaml

from lab.fullab import ops_infrahub as I

ROOT = Path(__file__).resolve().parents[1]
DESIGN = next(r for d in yaml.safe_load_all((ROOT / "objects/07-design.yml").read_text())
              for r in (d or {}).get("spec", {}).get("data", []) if r.get("name") == "global")
TEMPLATES = [{"name": r["name"], "vlan_id": r["vlan_id"], "subnet_index": r["subnet_index"], "vrf": r["vrf"]}
             for d in yaml.safe_load_all((ROOT / "objects/06-segment-templates.yml").read_text())
             for r in (d or {}).get("spec", {}).get("data", [])]
IHY = yaml.safe_load((ROOT / ".infrahub.yml").read_text())


def test_pool_ranges_from_infrahub_values():
    r = I.pool_ranges(DESIGN, TEMPLATES)
    vmax = max(t["vlan_id"] for t in TEMPLATES)
    smax = max(t["subnet_index"] for t in TEMPLATES)
    assert r["vlan_id"][0] == vmax + 1 and r["vlan_id"][1] == DESIGN["stretch_vlan_first"] - 1
    assert r["subnet_index"][0] == smax + 1
    reserved = [v for k, v in DESIGN.items() if k.endswith(("_subnet_index", "_subnet_index_first")) and not k.startswith("v6_")]
    assert all(not (r["subnet_index"][0] <= v <= r["subnet_index"][1]) for v in reserved)
    assert r["subnet_index"][1] == min(v for v in reserved if v > smax) - 1


def test_pool_ranges_refuse_missing_design_value_and_full_range():
    with pytest.raises(ValueError, match="stretch_vlan_first"):
        I.pool_ranges({k: v for k, v in DESIGN.items() if k != "stretch_vlan_first"}, TEMPLATES)
    full = [*TEMPLATES, {"name": "x", "vlan_id": 1, "subnet_index": 47, "vrf": "PROD"}]
    with pytest.raises(ValueError, match="no free range"):
        I.pool_ranges(DESIGN, full)


def test_test_vrf_is_the_lowest_subnet_index_template():
    assert I.test_vrf(TEMPLATES) == min(TEMPLATES, key=lambda t: t["subnet_index"])["vrf"]


def test_affected_transforms_from_repo_queries():
    tr = I.affected_transforms(IHY, ROOT)
    assert "leaf_config" in tr
    assert "pod_spine_config" not in tr            # reads stretched segments only
    assert "super_spine_config" not in tr


def test_reads_pod_segments_rules():
    assert I._reads_pod_segments("pod { node { segments { edges { node { name { value } } } } } }")
    assert not I._reads_pod_segments("FabricSegment(stretched__value: true) { edges { node { id } } }")
    assert I._reads_pod_segments("FabricSegment { edges { node { id } } }")


def test_affected_devices_and_pods():
    inv = {"devices": [
        {"name": "P1-L1", "pod": "P1", "pod_class": "lab", "groups": ["leaf-config-targets"]},
        {"name": "P1-S1", "pod": "P1", "pod_class": "lab", "groups": ["pod-spine-config-targets"]},
        {"name": "B-BL1", "pod": "B", "pod_class": "border", "groups": ["border-leaf-config-targets"]},
        {"name": "SS1", "pod": None, "pod_class": None, "groups": ["super-spine-config-targets"]}]}
    pods = I.changed_pods(inv)
    assert pods == ["P1"]
    assert I.affected_devices(inv, IHY, I.affected_transforms(IHY, ROOT), pods) == {"P1-L1": "leaf_config"}
