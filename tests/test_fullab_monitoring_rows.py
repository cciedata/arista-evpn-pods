"""Offline tests of the MON row judges (lab/fullab/monitoring_rows.py).

Design: objects/07-design.yml through monitoring.design.parse_design (tests/test_monitoring.py helpers). Prometheus
replies are crafted in the /api/v1/query shape. Lab: the built lab topology input of tests/test_fullab_bringup.py.
Every assertion passes on the fixture and fails on its own negative.
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import test_fullab_bringup as GB  # noqa: E402
import test_monitoring as TM  # noqa: E402
from lab.fullab import monitoring_rows as R  # noqa: E402
from monitoring.design import parse_design  # noqa: E402

D = parse_design(TM.reply_for(copy.deepcopy(TM.design_from_objects()), {"DC1": "10.200.0.0/16", "DC2": "10.201.0.0/16"}))
LAB = {"A", "B"}
KEYS = R.alert_keys(D)


def vec(*rows):
    return {"status": "success", "data": {"resultType": "vector",
                                          "result": [{"metric": m, "value": [0, v]} for m, v in rows]}}


def alert(name, src, **kw):
    return ({"__name__": "ALERTS", "alertname": name, "alertstate": "firing", "source": src, **kw}, "1")


def test_vector_needs_success():
    with pytest.raises(ValueError):
        R.vector({"status": "error"})


def test_peer_label_is_the_neighbor_label():
    assert KEYS["bgp_session_down"] == "neighbor" and KEYS["probe_failed"] == "instance"


def test_mon1_up_and_every_device():
    up = vec(({"job": "gnmic"}, "1"))
    assert R.mon1(up, vec(({"source": "A"}, "3"), ({"source": "B"}, "3")), LAB)[0]
    assert not R.mon1(up, vec(({"source": "A"}, "3")), LAB)[0]
    assert not R.mon1(vec(({"job": "gnmic"}, "0")), vec(({"source": "A"}, "3"), ({"source": "B"}, "3")), LAB)[0]


def test_mon2_every_device_and_module():
    rows = [({"source": s, "module": m}, "1") for s in LAB for m in ("eapi", "gnmi")]
    assert R.mon2(vec(*rows), LAB, ["eapi", "gnmi"])[0]
    rows[0] = (rows[0][0], "0")
    assert not R.mon2(vec(*rows), LAB, ["eapi", "gnmi"])[0]
    assert not R.mon2(vec(*rows[1:]), LAB, ["eapi", "gnmi"])[0]


def test_firing_keys_and_state():
    f = R.firing(vec(alert("bgp_session_down", "A", neighbor="10.0.0.1", instance="gnmic:9804"),
                     ({**alert("probe_failed", "B")[0], "alertstate": "pending"}, "1")), KEYS)
    assert f == {("bgp_session_down", "A", "10.0.0.1")}


def test_mon3_records_only_absent_bgp_peers():
    addrs = {"10.0.0.1": "B"}
    ok, _, _ = R.mon3({("bgp_session_down", "A", "198.51.100.9")}, addrs)          # peer on no lab node
    assert ok
    assert not R.mon3({("bgp_session_down", "A", "10.0.0.1")}, addrs)[0]          # lab peer down
    assert not R.mon3({("probe_failed", "A", "x")}, addrs)[0]


def test_mon_new_only_expected_and_at_least_one():
    base = {("bgp_session_down", "A", "198.51.100.9")}
    allowed = {("A", "10.0.0.1"), ("B", "10.0.0.2")}
    assert R.mon_new(base | {("bgp_session_down", "A", "10.0.0.1")}, base, "bgp_session_down", allowed)[0]
    assert not R.mon_new(base, base, "bgp_session_down", allowed)[0]
    assert not R.mon_new({("bgp_session_down", "C", "10.0.0.3")}, base, "bgp_session_down", allowed)[0]
    assert R.mon_new({("probe_failed", "A", "a:443")}, set(), "probe_failed", {("A", "")})[0]
    assert not R.mon_new({("probe_failed", "B", "b:443")}, set(), "probe_failed", {("A", "")})[0]


def test_overlay_pick_from_the_renders():
    dev, asn, ip, peer, back = R.overlay_pick(GB.CFG, GB.DOC, GB.lab())
    assert dev.startswith("DC1-BORDER-") and peer.startswith("DC1-SS") and asn
    from lab.checks.intent import parse_config
    assert ip in {p for p, _ in parse_config(GB.CFG[dev])["overlay"]}
    assert back in {p for p, _ in parse_config(GB.CFG[peer])["overlay"]}


def test_overlay_pick_needs_a_lab_peer():
    doc = copy.deepcopy(GB.DOC)
    doc["nodes"] = [n for n in doc["nodes"] if "-SS" not in n["name"] and "-BORDER-" not in n["name"]
                    or "-BORDER-" in n["name"] and n["kind"] != "arista_ceos" or n["name"] == "DC1-BORDER-BL1"]
    with pytest.raises(ValueError, match="no border device"):
        R.overlay_pick(GB.CFG, doc, GB.lab())


def test_wait_for_stops_on_ok_or_timeout():
    t = [0.0]
    r, s = R.wait_for(lambda: (t[0] >= 20, "x"), 100, 10, now=lambda: t[0], sleep=lambda x: t.__setitem__(0, t[0] + x))
    assert r[0] and s == 20
    t[0] = 0.0
    r, s = R.wait_for(lambda: (False, "x"), 30, 10, now=lambda: t[0], sleep=lambda x: t.__setitem__(0, t[0] + x))
    assert not r[0] and s == 30


def test_overlay_pick_skips_a_peer_without_the_session_back():
    dev, _, ip, peer, back = R.overlay_pick(GB.CFG, GB.DOC, GB.lab())
    cfg = dict(GB.CFG)
    cfg[peer] = cfg[peer].replace(f"neighbor {back} ", "neighbor 198.51.100.77 ")
    got = R.overlay_pick(cfg, GB.DOC, GB.lab())
    assert (got[0], got[3]) != (dev, peer) and got[4] != "198.51.100.77"
