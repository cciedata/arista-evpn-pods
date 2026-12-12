"""Startup isolation of every BGP speaker (lab finding 1: a restarted pod spine or super-spine attracted traffic before
it could forward). Every `router bgp` of the eight role templates renders, right after the router-id, the EOS BGP
convergence lines: `bgp convergence time <s>` and `bgp convergence slow-peer time <s>` from FabricDesign
(bgp_convergence_time, bgp_convergence_slow_peer_time), then `update wait-for-convergence` (no advertisement and no
hardware programming until BGP has converged after a reload or BGP start) and `update wait-install` (a route is
advertised only once it is installed in hardware). Runs under pytest."""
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
TEMPLATES = sorted((ROOT / "templates").glob("*_config.j2"))
QUERIES = ["leaf_config", "pod_spine_config", "super_spine_config", "border_pod_config"]
ATTRS = ("bgp_convergence_time", "bgp_convergence_slow_peer_time")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def design(fx):
    return fx["data"]["FabricDesign"]["edges"][0]["node"]


def render(fx):
    return H.render(fx["transform"], fx["data"])


def renders(fx):
    try:
        render(fx)
        return True
    except Exception:  # noqa: BLE001 - the template stops the render with an undefined name / fail()
        return False


def bgp_head(text):
    """The first five lines of the `router bgp` block (router-id and the four isolation lines)."""
    lines = text.splitlines()
    i = next(k for k, ln in enumerate(lines) if ln.startswith("router bgp "))
    return lines[i + 1:i + 6]


def want(fx):
    d = design(fx)
    return [f"   bgp convergence time {d['bgp_convergence_time']['value']}",
            f"   bgp convergence slow-peer time {d['bgp_convergence_slow_peer_time']['value']}",
            "   update wait-for-convergence",
            "   update wait-install"]


# ---------------------------------------------------------------- design + query

def test_design_attributes_from_infrahub():
    schema = yaml.safe_load((ROOT / "schemas/design.yml").read_text())
    node = next(n for n in schema["nodes"] if n["name"] == "Design")
    rows = yaml.safe_load((ROOT / "objects/07-design.yml").read_text())["spec"]["data"]
    for name in ATTRS:
        a = next((x for x in node["attributes"] if x["name"] == name), None)
        assert a is not None, f"FabricDesign.{name} missing"
        assert a["kind"] == "Number" and a["optional"] is True and "default_value" not in a
        if (ROOT / "tests/fixtures/decision_ids.txt").read_text().strip():      # the public copy has no decision tags
            assert re.search(r"\[(?:decision): [^\]]+\]", a["description"])
        values = [r[name] for r in rows if name in r]
        assert len(values) == 1 and isinstance(values[0], int) and values[0] > 0
        for q in QUERIES:
            assert re.search(rf"^\s+{name} \{{ value \}}$", (ROOT / f"queries/{q}.gql").read_text(), re.M), (q, name)


# ---------------------------------------------------------------- render

def test_every_template_has_one_router_bgp():
    assert len(TEMPLATES) == 8
    assert [len(re.findall(r"^router bgp ", p.read_text(), re.M)) for p in TEMPLATES] == [1] * 8


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem.removeprefix("config_"))
def test_router_bgp_starts_isolated(path):
    fx = load(path)
    text = render(fx)
    assert (ROOT / f"tests/expected-configs/{path.stem.removeprefix('config_')}.cfg").read_text() == text
    if not re.search(r"^router bgp ", text, re.M):      # L2-only DMZ: no routing protocol
        assert fx["transform"] == "dmz_config" and "update wait-" not in text and "bgp convergence" not in text
        return
    head = bgp_head(text)
    assert head[0].startswith("   router-id ")
    assert head[1:] == want(fx)
    assert len(re.findall(r"^   update wait-for-convergence$", text, re.M)) == 1
    assert len(re.findall(r"^   update wait-install$", text, re.M)) == 1


@pytest.mark.parametrize("name", ["DC1-POD01-S1", "DC1-SS1A", "DC1-POD01-L1", "DC1-BORDER-DCI1"])
def test_timers_follow_the_design_values(name):
    fx = load(ROOT / f"tests/fixtures/config_{name}.json")
    design(fx)["bgp_convergence_time"]["value"] = 1234
    design(fx)["bgp_convergence_slow_peer_time"]["value"] = 567
    head = bgp_head(render(fx))
    assert head[1:3] == ["   bgp convergence time 1234", "   bgp convergence slow-peer time 567"]


@pytest.mark.parametrize("attr", ATTRS)
@pytest.mark.parametrize("bad", [None, "", 0, -5, "x"])
@pytest.mark.parametrize("name", ["DC1-POD01-S1", "DC1-SS1A", "DC1-POD01-L1", "DC1-BORDER-EDGE1"])
def test_template_refuses_bad_timer(name, bad, attr):
    fx = load(ROOT / f"tests/fixtures/config_{name}.json")
    design(fx)[attr]["value"] = bad
    assert not renders(fx)


@pytest.mark.parametrize("attr", ATTRS)
def test_template_refuses_missing_timer(attr):
    fx = load(ROOT / "tests/fixtures/config_DC1-POD01-S1.json")
    del design(fx)[attr]
    assert not renders(fx)


def test_negative_control_unisolated_render_fails_the_check():
    """The head check fails on a render without the isolation lines (the 1989cb9 shape)."""
    fx = load(ROOT / "tests/fixtures/config_DC1-POD01-S1.json")
    text = render(fx)
    stripped = re.sub(r"^   (bgp convergence .*|update wait-.*)\n", "", text, flags=re.M)
    assert bgp_head(stripped)[1:] != want(fx)
    swapped = copy.deepcopy(fx)
    design(swapped)["bgp_convergence_time"]["value"] = 1
    assert bgp_head(text)[1:] != want(swapped)
