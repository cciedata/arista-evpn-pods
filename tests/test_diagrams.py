"""Diagrams and cable schedules (diagrams/), offline.

Input: the query-shaped replies of queries/diagrams_*.gql built from the offline scale plan (objects + objects-scale,
every pod planned by generators/pod_plan.py as tests/test_scale.py does), i.e. the devices, racks, interfaces and
cables the generator writes to Infrahub. Checks: every cable of a pod is in its schedule once, every device of a pod
is a node, counts match the plan, the output is deterministic (and equal to the recorded files under
tests/fixtures/diagrams/), the full scale fits the time budget. Every check is first shown failing on a broken input.

Regenerate the recorded files after an intended change: python -m tests.test_diagrams
"""
from __future__ import annotations

import copy
import html
import random
import shutil
import sys
import time
from pathlib import Path

import pytest

from diagrams import build, fetch, model
from diagrams.__main__ import main as cli_main
from generators import pod_plan as P
from scripts import scale_plan
from scripts.build_pod_fixture import fid

ROOT = Path(__file__).resolve().parent.parent
GOLDEN = ROOT / "tests" / "fixtures" / "diagrams"
GOLDEN_POD = "DC1-POD01"          # the lab pod: small enough to read in review
GOLDEN_BORDER = "DC1-BORDER"
SCALE_BUDGET_S = 60               # parse + every pod/hall diagram + schedule + checks, full scale


def _v(x):
    return {"value": x}


def _rel(name):
    return {"node": None if name is None else {"__typename": "x", "name": _v(name)}}


def replies_from_plans(results) -> tuple[list, list, list]:
    """(DcimDevice edges, DcimCable edges, FabricPod edges) as queries/diagrams_*.gql return them."""
    racks = {r.name: r for _n, _d, plan, _s in results for r in plan.racks}
    roles = {(i.device, i.name): i.role for _n, _d, plan, _s in results for i in plan.interfaces}
    devices, cables, pods = [], [], []
    for name, data, plan, _s in results:
        pod = data["FabricPod"]["edges"][0]["node"]
        pt = pod["pod_type"]["node"]
        pods.append({"node": {"id": fid("FabricPod", name), "name": _v(name), "pod_index": pod["pod_index"],
                              "site": _rel(pod["site"]["node"]["name"]["value"]),
                              "hall": _rel(pod["hall"]["node"]["name"]["value"]),
                              "pod_type": {"node": {"__typename": "FabricPodType", "name": pt["name"],
                                                    "pod_class": pt["pod_class"]}}}})
        for dv in plan.devices:
            rack = racks[dv.rack]
            devices.append({"node": {"id": fid("DcimDevice", dv.name), "name": _v(dv.name), "role": _v(dv.role),
                                     "site": _rel(plan.site), "hall": _rel(rack.hall), "pod": _rel(dv.pod),
                                     "location": {"node": {"__typename": "LocationRack", "name": _v(rack.name),
                                                           "rack_role": _v(rack.rack_role)}}}})
        for lk in plan.links:
            ends = [{"node": {"__typename": "InterfacePhysical", "name": _v(i), "role": _v(roles[(d, i)]),
                              "device": _rel(d)}} for d, i in ((lk.b_device, lk.b_interface),
                                                               (lk.a_device, lk.a_interface))]  # B first on purpose
            cables.append({"node": {"id": fid("DcimCable", P.cable_name(lk)), "name": _v(P.cable_name(lk)),
                                    "description": _v(None), "pod": _rel(plan.pod),
                                    "connected_endpoints": {"edges": ends}}})
    return devices, cables, pods


@pytest.fixture(scope="module")
def results():
    return scale_plan.plan_all(ROOT / "objects", ROOT / "objects-scale")


@pytest.fixture(scope="module")
def replies(results):
    return replies_from_plans(results)


@pytest.fixture(scope="module")
def fabric(replies):
    return model.parse(*replies)


@pytest.fixture(scope="module")
def files(fabric):
    return build.build_all(fabric)


# ---------------------------------------------------------------- coverage and counts

def test_counts_match_the_plan(results, fabric, files):
    n_dev = sum(len(p.devices) for _n, _d, p, _s in results)
    n_cab = sum(len(p.links) for _n, _d, p, _s in results)
    assert (len(fabric.devices), len(fabric.cables), len(fabric.pods)) == (n_dev, n_cab, len(results))
    pods = sorted(fabric.pods)
    assert sorted(k[5:-4] for k in files if k.startswith("pods/")) == pods
    assert sorted(k[7:-4] for k in files if k.startswith("cables/")) == pods
    assert sorted(k[6:-4] for k in files if k.startswith("halls/")) == fabric.halls()
    rows = sum(files[f"cables/{p}.csv"].count("\n") - 1 for p in pods)
    assert rows == n_cab                       # every cable in exactly one pod schedule
    for name, _d, plan, _s in results:
        nodes, edges = build.dot_nodes_edges(files[f"pods/{name}.dot"])
        assert {dv.name for dv in plan.devices} <= set(nodes) and len(edges) == len(plan.links)


def test_schedule_check(fabric, files):
    pod = GOLDEN_POD
    good = files[f"cables/{pod}.csv"]
    lines = good.splitlines(keepends=True)
    assert build.check_schedule(fabric, pod, "".join(lines[:-1])), "negative: a dropped cable was not seen"
    assert build.check_schedule(fabric, pod, good + lines[1]), "negative: a cable listed twice was not seen"
    other = files[f"cables/{GOLDEN_BORDER}.csv"].splitlines(keepends=True)[1]
    assert build.check_schedule(fabric, pod, good + other), "negative: another pod's cable was not seen"
    swapped = lines[1].replace(fabric.pod_cables(pod)[0].a.interface, "Ethernet999", 1)
    assert build.check_schedule(fabric, pod, "".join([lines[0], swapped, *lines[2:]])), "negative: wrong end"
    for p in fabric.pods:
        assert build.check_schedule(fabric, p, files[f"cables/{p}.csv"]) == []


def test_pod_diagram_check(fabric, files):
    pod = GOLDEN_POD
    good = files[f"pods/{pod}.dot"]
    dev = sorted(d.name for d in fabric.pod_devices(pod))[0]
    node_line = next(x for x in good.splitlines() if x.startswith(f'    "{dev}" ['))
    edge_line = next(x for x in good.splitlines() if " -> " in x)
    assert build.check_pod_diagram(fabric, pod, good.replace(node_line + "\n", "")), "negative: missing node"
    twice = good.replace(node_line, node_line + "\n" + node_line)
    assert build.check_pod_diagram(fabric, pod, twice), "negative: a node twice was not seen"
    assert build.check_pod_diagram(fabric, pod, good.replace(edge_line + "\n", "")), "negative: missing edge"
    for p in fabric.pods:
        assert build.check_pod_diagram(fabric, p, files[f"pods/{p}.dot"]) == []


def test_hall_diagram_check(fabric, files):
    hall = fabric.pods[GOLDEN_POD].hall
    good = files[f"halls/{hall}.dot"]
    pod_line = next(x for x in good.splitlines() if x.startswith(f'    "{GOLDEN_POD}" ['))
    edge_line = next(x for x in good.splitlines() if " -> " in x)
    assert build.check_hall_diagram(fabric, hall, good.replace(pod_line + "\n", "")), "negative: missing pod"
    assert build.check_hall_diagram(fabric, hall, good.replace(edge_line + "\n", "")), "negative: missing uplink"
    for h in fabric.halls():
        assert build.check_hall_diagram(fabric, h, files[f"halls/{h}.dot"]) == []
    # every hall shows the super-spines its pods are cabled to, with interface-level detail in the pod diagram
    nodes, edges = build.dot_nodes_edges(good)
    assert edges and all(a in nodes and b in nodes for a, b in edges)


def test_build_all_refuses_broken_input(replies):
    devices, cables, pods = copy.deepcopy(replies)
    cables[0]["node"]["pod"] = {"node": None}                 # a cable no pod owns
    with pytest.raises(ValueError, match="no pod"):
        build.build_all(model.parse(devices, cables, pods))
    devices, cables, pods = copy.deepcopy(replies)
    devices.append(copy.deepcopy(devices[0]))
    with pytest.raises(model.ModelError, match="twice"):
        model.parse(devices, cables, pods)
    devices, cables, pods = copy.deepcopy(replies)
    cables[0]["node"]["connected_endpoints"]["edges"][0]["node"] = {"__typename": "InterfaceVirtual"}
    with pytest.raises(model.ModelError, match="end without"):
        model.parse(devices, cables, pods)
    devices, cables, pods = copy.deepcopy(replies)
    far = cables[0]["node"]["connected_endpoints"]["edges"][0]["node"]["device"]["node"]["name"]["value"]
    with pytest.raises(model.ModelError, match="not in the device list"):
        model.parse([d for d in devices if d["node"]["name"]["value"] != far], cables, pods)


def test_a_end_follows_the_cable_name(fabric):
    for c in fabric.cables:
        assert c.name == f"{c.a.device} {c.a.interface} <-> {c.b.device} {c.b.interface}"


# ---------------------------------------------------------------- determinism and recorded output

def _golden_files(files, fabric) -> dict[str, str]:
    hall = fabric.pods[GOLDEN_POD].hall
    keys = [f"pods/{GOLDEN_POD}.dot", f"cables/{GOLDEN_POD}.csv", f"halls/{hall}.dot", f"pods/{GOLDEN_BORDER}.dot",
            f"cables/{GOLDEN_BORDER}.csv", f"halls/{fabric.pods[GOLDEN_BORDER].hall}.dot"]
    return {k: files[k] for k in keys}


def test_deterministic(replies, files, fabric):
    shuffled = [copy.deepcopy(r) for r in replies]
    rnd = random.Random(7)
    for r in shuffled:
        rnd.shuffle(r)
    for e in shuffled[1]:
        e["node"]["connected_endpoints"]["edges"].reverse()
    again = build.build_all(model.parse(*shuffled))
    assert again == files
    changed = copy.deepcopy(replies)
    changed[1][0]["node"]["id"] = "other-id"                  # negative: a changed reply changes the output
    assert build.build_all(model.parse(*changed)) != files
    for rel, text in _golden_files(files, fabric).items():
        assert (GOLDEN / rel.replace("/", "__")).read_text(encoding="utf-8") == text, rel


# ---------------------------------------------------------------- scale

def test_full_scale_time(replies, capsys):
    start = time.perf_counter()
    fab = model.parse(*replies)
    out = build.build_all(fab)
    took = time.perf_counter() - start
    with capsys.disabled():
        print(f"\ndiagrams pure layer: {len(fab.devices)} devices, {len(fab.cables)} cables, {len(fab.pods)} pods, "
              f"{len(fab.halls())} halls -> {len(out)} files in {took:.2f} s (budget {SCALE_BUDGET_S} s)")
    assert took < SCALE_BUDGET_S


# ---------------------------------------------------------------- fetch paging and CLI (fake SDK client)

PAGE_SIZE = 37      # sentinel FabricDesign.generator_read_page_size of the fake client


class FakeClient:
    def __init__(self, replies, count_off=0, page_size=PAGE_SIZE, shuffle=None):
        self.data = dict(zip(("DcimDevice", "DcimCable", "FabricPod"), replies, strict=True))
        self.count_off, self.page_size, self.shuffle, self.limits = count_off, page_size, shuffle, set()

    def execute_graphql(self, query, variables, branch_name=None):
        if "FabricDesign(" in query:
            node = {} if self.page_size is None else {"generator_read_page_size": {"value": self.page_size}}
            return {"FabricDesign": {"edges": [{"node": node}] if variables.get("design") == "qdesign" else []}}
        kind = next(k for k in self.data if f"{k}(" in query)
        rows = self.data[kind]
        self.limits.add(variables["limit"])
        if kind == self.shuffle and variables["offset"] > 0:   # unordered paging: a later page repeats row 0, skips one
            rows = list(rows)
            rows[variables["offset"]] = rows[0]
        page = rows[variables["offset"]:variables["offset"] + variables["limit"]]
        return {kind: {"count": len(self.data[kind]) + self.count_off, "edges": page}}


def test_fetch_paging(replies):
    with pytest.raises(fetch.FetchError, match="count"):
        fetch.fetch_all(FakeClient(replies, count_off=1), None, "qdesign")      # negative: a short read is refused
    c = FakeClient(replies)
    got = fetch.fetch_all(c, None, "qdesign")
    assert [len(x) for x in got] == [len(x) for x in replies]
    assert c.limits == {PAGE_SIZE}                                              # page size from FabricDesign


def test_fetch_refuses_a_repeated_row_with_the_count_still_equal(replies):
    with pytest.raises(fetch.FetchError, match="repeated"):
        fetch.fetch_all(FakeClient(replies, shuffle="DcimDevice"), None, "qdesign")


def test_fetch_page_size_must_come_from_the_design(replies):
    for bad in (None, 0, True, "10"):
        with pytest.raises(fetch.FetchError, match="generator_read_page_size"):
            fetch.fetch_all(FakeClient(replies, page_size=bad), None, "qdesign")
    with pytest.raises(fetch.FetchError, match="exactly 1 FabricDesign"):
        fetch.fetch_all(FakeClient(replies), None, "no-such-design")


def test_cli(replies, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fetch, "sdk_client", lambda: FakeClient(replies))
    assert cli_main(["--design", "qdesign", "--out", str(tmp_path / "x"), "--pod", "NO-SUCH-POD", "--no-svg",
                     "--view", "physical"]) == 1   # negative
    assert cli_main(["--design", "qdesign", "--out", str(tmp_path / "all"), "--no-svg", "--view", "physical"]) == 0
    assert len(list((tmp_path / "all" / "physical" / "cables").glob("*.csv"))) == len({e["node"]["name"]["value"]
                                                                          for e in replies[2]})
    if shutil.which("dot") is None:
        pytest.skip("Graphviz dot not installed: SVG render not checked")
    assert cli_main(["--design", "qdesign", "--out", str(tmp_path / "one"), "--pod", GOLDEN_POD,
                     "--view", "physical"]) == 0
    svg = html.unescape((tmp_path / "one" / "physical" / "pods" / f"{GOLDEN_POD}.svg").read_text(encoding="utf-8"))
    names = {e["node"]["name"]["value"] for e in replies[0] if e["node"]["pod"]["node"]["name"]["value"] == GOLDEN_POD}
    assert "<svg" in svg and names and all(f"<title>{n}</title>" in svg for n in names)
    svgs = sorted(p.name for p in (tmp_path / "one").rglob("*.svg"))
    assert svgs == sorted([f"{GOLDEN_POD}.svg", f"{hall_of(replies)}.svg"])
    assert "renderer: dot - graphviz version" in capsys.readouterr().out


def hall_of(replies) -> str:
    return next(e["node"]["hall"]["node"]["name"]["value"] for e in replies[2]
                if e["node"]["name"]["value"] == GOLDEN_POD)


def _regenerate() -> None:
    res = scale_plan.plan_all(ROOT / "objects", ROOT / "objects-scale")
    fab = model.parse(*replies_from_plans(res))
    GOLDEN.mkdir(parents=True, exist_ok=True)
    for rel, text in _golden_files(build.build_all(fab), fab).items():
        (GOLDEN / rel.replace("/", "__")).write_text(text, encoding="utf-8")
        print(f"written: {GOLDEN / rel.replace('/', '__')}")


if __name__ == "__main__":
    _regenerate()
    sys.exit(0)
