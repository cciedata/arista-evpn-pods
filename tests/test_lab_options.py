"""Lab options (lab/options/*.yml): the switches of each smaller lab are chosen by rule from the inventory.

Input: the topology input of the last full lab bring-up (configs/lab/lab_topology_input.json) turned back into an
inventory as lab/fullab/bringup.py fetch returns it. Checks: each option picks the expected count and one switch of each
role on the path, the full lab is unchanged, the test hosts sit on the picked leaves, and each rule fails on its own
negative (a missing cable, a leaf without a free server port, DCI switches not cabled to each other).
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import pytest

from lab.fullab import bringup as U

ROOT = Path(__file__).resolve().parent.parent
OPT = ROOT / "lab" / "options"


def inventory() -> dict:
    t = json.loads((ROOT / "configs/lab/lab_topology_input.json").read_text())
    devs = []
    for n in t["nodes"]:
        g = n.get("groups") or {}
        if g.get("role") == "test-host":
            continue
        pod = g.get("pod")
        m = re.search(r"POD(\d+)$", pod or "")
        devs.append({"name": n["name"], "role": {"isp": "isp_router"}.get(g.get("role"), g.get("role")),
                     "site": g.get("dc"), "hall": g.get("hall"), "pod": pod,
                     "pod_index": int(m.group(1)) if m else (0 if pod else None),
                     "pod_class": ("border" if pod and pod.endswith("-BORDER") else "lab" if pod else None),
                     "model": n.get("model"), "groups": []})
    names = {d["name"] for d in devs}
    cables = [[[ln["a"]["node"], ln["a"]["interface"]], [ln["b"]["node"], ln["b"]["interface"]]] for ln in t["links"]
              if ln["a"]["node"] in names and ln["b"]["node"] in names]
    ifaces = [{"device": d["name"], "name": f"Ethernet{i}", "role": "access"} for d in devs if d["role"] == "leaf"
              for i in (1, 2)]
    return {"devices": devs, "models": {m: {"interfaces": v["interfaces"]} for m, v in t["models"].items()},
            "cables": cables, "interfaces": ifaces}


INV = inventory()


def pick(option: str, inv: dict = INV) -> tuple[dict, list]:
    lab = U.load_lab(OPT / f"{option}.yml")
    sel = U.select_checked(inv, lab)
    return sel, U.test_hosts(inv, sel, lab)


def roles(sel: dict) -> list[str]:
    by = {d["name"]: d for d in INV["devices"]}
    return sorted(f"{by[n]['site']}:{by[n]['role']}" for n in sel["ceos"])


def test_full_lab_unchanged():
    sel = U.select_checked(INV, U.load_lab())
    assert sel["counts"]["ceos"] == 72


def test_one_switch():
    sel, hosts = pick("one-switch")
    assert roles(sel) == ["DC1:leaf"] and sel["standins"] == {}
    assert [(h["leaf"], h["leaf_iface"]) for h in hosts] == [(sel["ceos"][0], "Ethernet1")]


def test_dc1_path():
    sel, hosts = pick("dc1-path")
    assert roles(sel) == ["DC1:border_leaf", "DC1:edge", "DC1:leaf", "DC1:pod_spine", "DC1:service_leaf",
                          "DC1:super_spine"]
    assert len(sel["standins"]) == 1 and len(hosts) == 1 and hosts[0]["leaf"] in sel["ceos"]


def test_dc1_dc2_path():
    sel, hosts = pick("dc1-dc2-path")
    assert len(sel["ceos"]) == 14 and {h["site"] for h in hosts} == {"DC1", "DC2"}
    assert roles(sel).count("DC1:dci") == 1 and roles(sel).count("DC2:dci") == 1


def test_every_path_switch_is_cabled_to_the_next():
    sel, _h = pick("dc1-path")
    keep = set(sel["ceos"]) | set(sel["standins"])
    peers = {}
    for a, b in INV["cables"]:
        if a[0] in keep and b[0] in keep:
            peers.setdefault(a[0], set()).add(b[0])
            peers.setdefault(b[0], set()).add(a[0])
    assert all(peers.get(n) for n in keep)              # nothing picked that the lab cannot reach


def test_missing_super_spine_cable_fails():
    # the service leaf loses its cables to the pod spine's plane: no super-spine is cabled to both any more
    sel, _h = pick("dc1-path")
    by = {d["name"]: d for d in INV["devices"]}
    spine = next(n for n in sel["ceos"] if by[n]["role"] == "pod_spine")
    plane = {e[0] for c in INV["cables"] for e in c if spine in (c[0][0], c[1][0]) and "-SS" in e[0]}
    inv = copy.deepcopy(INV)
    inv["cables"] = [c for c in inv["cables"] if not ({c[0][0], c[1][0]} & {"DC1-BORDER-SL1"} and
                                                      {c[0][0], c[1][0]} & plane)]
    with pytest.raises(ValueError, match="cabled to all of"):
        pick("dc1-path", inv)


def test_leaf_without_free_server_port_fails():
    inv = copy.deepcopy(INV)
    inv["interfaces"] = []
    with pytest.raises(ValueError, match="free access port"):
        pick("one-switch", inv)


def test_dci_not_cabled_fails():
    inv = copy.deepcopy(INV)
    inv["cables"] = [c for c in inv["cables"] if not all("-DCI" in e[0] for e in c)]
    with pytest.raises(ValueError, match="not cabled to each other"):
        pick("dc1-dc2-path", inv)


def test_count_guard():
    lab = U.load_lab(OPT / "dc1-path.yml")
    lab["select"]["expected_ceos"] = 7
    with pytest.raises(ValueError, match="expected 7"):
        U.select_checked(INV, lab)
