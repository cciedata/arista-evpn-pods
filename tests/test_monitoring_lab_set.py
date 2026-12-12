"""Offline tests of the lab device-set filter of the monitoring targets (lab: the 72 lab cEOS at their lab
management addresses). Reuses the device and design fixtures of tests/test_monitoring.py.
Every assertion passes on the fixture and fails on its own negative.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from monitoring import probes, targets  # noqa: E402
from test_monitoring import OOB, SENTINEL, devices, node, reply_for  # noqa: E402
from monitoring.design import parse_design  # noqa: E402

D = parse_design(reply_for(SENTINEL, OOB))
LAB = {"DC1-L1": "192.0.2.11", "DC2-L1": "192.0.2.12"}


def test_only_the_set_at_lab_addresses():
    t = targets.build_targets(devices(), D, device_set=LAB)
    assert set(t) == {"192.0.2.11:61234", "192.0.2.12:61234"}
    assert {v["name"] for v in t.values()} == set(LAB)
    assert t["192.0.2.11:61234"]["event-tags"]["qpod"] == "DC1-POD01"      # labels still from Infrahub


def test_set_and_site_combine():
    assert [v["name"] for v in targets.build_targets(devices(), D, "DC2", LAB).values()] == ["DC2-L1"]


def test_set_name_not_monitored_fails():
    with pytest.raises(targets.TargetsError, match="DC9-X"):
        targets.build_targets(devices(), D, device_set={**LAB, "DC9-X": "192.0.2.13"})
    stand_in = devices() + [node("DC1-ISP1", role="isp_router", platform="Other", addr="10.0.9.2/24")]
    with pytest.raises(targets.TargetsError, match="DC1-ISP1"):
        targets.build_targets(stand_in, D, device_set={**LAB, "DC1-ISP1": "192.0.2.14"})


def test_set_duplicate_lab_address_fails():
    with pytest.raises(targets.TargetsError, match="share management address"):
        targets.build_targets(devices(), D, device_set={"DC1-L1": "192.0.2.11", "DC1-L2": "192.0.2.11"})


def test_probe_targets_follow_the_set():
    sd = probes.probe_targets(targets.monitored_devices(devices(), D, device_set=LAB), D)
    assert {t.split(":")[0].strip("[]") for e in sd for t in e["targets"]} == set(LAB.values())


def test_lab_device_set_from_topology_input():
    topo = {"nodes": [{"name": "A", "kind": "arista_ceos", "mgmt_ipv4": "192.0.2.20"},
                      {"name": "H", "kind": "linux", "mgmt_ipv4": "192.0.2.21"}]}
    assert targets.lab_device_set(topo) == {"A": "192.0.2.20"}
