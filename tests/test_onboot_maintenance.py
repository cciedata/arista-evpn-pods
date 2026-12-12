"""On-boot maintenance of every BGP switch (lab failure tests: with startup isolation alone a restarted
pod spine still lost 7.2-7.3 s and a restarted super-spine 135.8 s, because the slow-peer timer ended the BGP
convergence wait long before every session was Established; the drain profile of the spine failure test gave 0 ms).

Every `router bgp` render also carries, right after the router bgp block, EOS maintenance mode on-boot (Arista EOS
manual, Maintenance Mode: https://www.arista.com/en/um-eos/eos-maintenance-mode):
  route-map <P> permit 1 / set as-path prepend <own ASN> x drain_as_path_prepend_count     (the lab drain shape)
  maintenance
     profile bgp <P> / initiator route-map <P> inout      (BGP profile defined under `maintenance`, never under a unit)
     profile unit <P> / on-boot duration <onboot_maintenance_duration_s>
     profile bgp <P> default                              (unit System's built-in BGP group has no explicit profile)
     profile unit <P> default                             (applies to the built-in unit System; no unit configured)
P = onboot_maintenance_profile_name, duration; all from FabricDesign. After a
reload unit System is Under Maintenance (on-boot) for the duration and leaves it by itself; the startup-isolation
lines stay. The L2-only DMZ (no router bgp) renders none of it. Runs under pytest."""
import copy
import json
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import render_harness as H  # noqa: E402

FIXTURES = sorted((ROOT / "tests/fixtures").glob("config_*.json"))
QUERIES = ["leaf_config", "pod_spine_config", "super_spine_config", "border_pod_config"]
ATTRS = {"onboot_maintenance_profile_name": "Text", "onboot_maintenance_duration_s": "Number"}
DESCRIPTION = {"onboot_maintenance_profile_name": "name of the on-boot unit profile, BGP profile and route-map "
                                                  "(default profiles, drain prepend)",
               "onboot_maintenance_duration_s": "seconds unit System stays in maintenance after a boot "
                                                "(EOS on-boot duration)"}
# A decision tag, when present (the private copy), is one well-formed tag at the end. Built from parts so this file
# itself holds no tag.
DECISION_ID = r"D-[0-9]{3}"
TAG = re.compile(r"\s*\[" + r"decision: " + DECISION_ID + r"(, " + DECISION_ID + r")*\]")
READ = ("drain_profile_name", "drain_as_path_prepend_count", *ATTRS)


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def design(fx):
    return fx["data"]["FabricDesign"]["edges"][0]["node"]


def asn(fx):
    return fx["data"]["DcimDevice"]["edges"][0]["node"]["asn"]["node"]["asn"]["value"]


def render(fx):
    return H.render(fx["transform"], fx["data"])


def renders(fx):
    try:
        render(fx)
        return True
    except Exception:  # noqa: BLE001 - the template stops the render with an undefined name / fail()
        return False


def want(fx):
    d = design(fx)
    p, n = d["onboot_maintenance_profile_name"]["value"], d["drain_as_path_prepend_count"]["value"]
    return [f"route-map {p} permit 1",
            "   set as-path prepend " + " ".join([str(asn(fx))] * n),
            "!",
            "maintenance",
            f"   profile bgp {p}",
            f"      initiator route-map {p} inout",
            "   !",
            f"   profile unit {p}",
            f"      on-boot duration {d['onboot_maintenance_duration_s']['value']}",
            "   !",
            f"   profile bgp {p} default",
            f"   profile unit {p} default",
            "!"]


def onboot_block(text):
    """The lines from the on-boot route-map to the `!` that closes `maintenance` ([] when absent)."""
    lines = text.splitlines()
    p = re.compile(r"^route-map \S+ permit 1$")
    starts = [k for k, ln in enumerate(lines) if ln == "maintenance"]
    if len(starts) != 1 or starts[0] < 3 or not p.match(lines[starts[0] - 3]):
        return []
    i = starts[0] - 3
    end = next(k for k in range(starts[0] + 1, len(lines)) if lines[k] == "!")
    return lines[i:end + 1]


# ---------------------------------------------------------------- design + query

def test_design_attributes_from_infrahub():
    schema = yaml.safe_load((ROOT / "schemas/design.yml").read_text())
    node = next(n for n in schema["nodes"] if n["name"] == "Design")
    rows = yaml.safe_load((ROOT / "objects/07-design.yml").read_text())["spec"]["data"]
    for name, kind in ATTRS.items():
        a = next((x for x in node["attributes"] if x["name"] == name), None)
        assert a is not None, f"FabricDesign.{name} missing"
        assert a["kind"] == kind and a["optional"] is True and "default_value" not in a
        desc = a["description"]
        text, _, tag = desc.partition(" [")
        assert text == DESCRIPTION[name], desc
        assert tag == "" or TAG.fullmatch(" [" + tag), desc
        assert len([r[name] for r in rows if name in r]) == 1
    row = next(r for r in rows if "onboot_maintenance_duration_s" in r)
    assert isinstance(row["onboot_maintenance_duration_s"], int)
    assert row["onboot_maintenance_duration_s"] >= row["bgp_convergence_time"]
    assert row["drain_profile_name"] not in row["onboot_maintenance_profile_name"]
    assert row["onboot_maintenance_profile_name"] not in row["drain_profile_name"]
    for q in QUERIES:
        gql = (ROOT / f"queries/{q}.gql").read_text()
        for name in READ:
            assert re.search(rf"^\s+{name} \{{ value \}}$", gql, re.M), (q, name)


# ---------------------------------------------------------------- render

@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem.removeprefix("config_"))
def test_every_bgp_switch_boots_into_maintenance(path):
    fx = load(path)
    text = render(fx)
    assert (ROOT / f"tests/expected-configs/{path.stem.removeprefix('config_')}.cfg").read_text() == text
    if not re.search(r"^router bgp ", text, re.M):      # L2-only DMZ: no routing protocol
        assert fx["transform"] == "dmz_config" and "maintenance" not in text and "on-boot" not in text
        return
    assert onboot_block(text) == want(fx)
    lines = text.splitlines()
    i = lines.index(want(fx)[0])
    assert lines[i - 1] == "!" and any(ln.startswith("router bgp ") for ln in lines[:i])   # right after router bgp
    assert lines[i + len(want(fx))].startswith("management api ")
    # startup isolation stays
    assert len(re.findall(r"^   update wait-for-convergence$", text, re.M)) == 1
    assert len(re.findall(r"^   update wait-install$", text, re.M)) == 1
    # no unit is configured: on-boot applies to unit System through the default unit profile; no quiesce
    assert not re.search(r"^   unit |quiesce", text, re.M)
    assert design(fx)["drain_profile_name"]["value"] not in text


@pytest.mark.parametrize("name", ["DC1-POD01-S1", "DC1-SS1A", "DC1-POD01-L1", "DC1-BORDER-DCI1"])
def test_values_follow_the_design(name):
    fx = load(ROOT / f"tests/fixtures/config_{name}.json")
    design(fx)["onboot_maintenance_profile_name"]["value"] = "OTHER-BOOT"
    design(fx)["onboot_maintenance_duration_s"]["value"] = 4321
    design(fx)["drain_as_path_prepend_count"]["value"] = 3
    block = onboot_block(render(fx))
    assert block == want(fx)
    assert block[1] == "   set as-path prepend " + " ".join([str(asn(fx))] * 3)
    assert "      on-boot duration 4321" in block and "   profile unit OTHER-BOOT default" in block


@pytest.mark.parametrize("attr,bad", [
    ("onboot_maintenance_duration_s", None), ("onboot_maintenance_duration_s", 0),
    ("onboot_maintenance_duration_s", -5), ("onboot_maintenance_duration_s", "x"),
    ("onboot_maintenance_duration_s", 299),           # shorter than bgp convergence time (300)
    ("onboot_maintenance_profile_name", None), ("onboot_maintenance_profile_name", ""),
    ("onboot_maintenance_profile_name", "TWO WORDS"), ("onboot_maintenance_profile_name", "FABRIC-DRAIN"),
    ("onboot_maintenance_profile_name", "FABRIC-DRAIN-BOOT"),   # holds the drain name: undrain's leftover check
    ("drain_profile_name", None), ("drain_as_path_prepend_count", None), ("drain_as_path_prepend_count", 0)])
@pytest.mark.parametrize("name", ["DC1-POD01-S1", "DC1-SS1A", "DC1-POD01-L1", "DC1-BORDER-EDGE1"])
def test_template_refuses_bad_value(name, attr, bad):
    fx = load(ROOT / f"tests/fixtures/config_{name}.json")
    assert design(fx)["bgp_convergence_time"]["value"] == 300
    design(fx)[attr]["value"] = bad
    assert not renders(fx)


@pytest.mark.parametrize("attr", READ)
def test_template_refuses_missing_value(attr):
    fx = load(ROOT / "tests/fixtures/config_DC1-POD01-S1.json")
    del design(fx)[attr]
    assert not renders(fx)


def test_negative_control_render_without_onboot_fails_the_check():
    """The block check fails on a render without on-boot maintenance (the 8f14b84 shape) and on a wrong value."""
    fx = load(ROOT / "tests/fixtures/config_DC1-POD01-S1.json")
    text = render(fx)
    block = onboot_block(text)
    stripped = text.replace("\n".join(block) + "\n", "")
    assert onboot_block(stripped) != want(fx)
    other = copy.deepcopy(fx)
    design(other)["onboot_maintenance_duration_s"]["value"] = 1
    assert block != want(other)
    under_unit = text.replace("   profile bgp ", "   unit System\n      profile bgp ", 1)     # lab lesson shape
    assert onboot_block(under_unit) != want(fx)
