"""ISP default preference: an edge prefers its own ISP1 default, then its own ISP2 default, then
(all its ISP sessions lost) the default from the border leaves (the other edge / DCI path).
Deterministic by local-preference set inbound per ISP router from FabricDesign.isp_local_preference
(index = ISP router index), not by AS-path length.
Runs under pytest or plain python3."""
import copy
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import render_harness as H  # noqa: E402
from lab.fullab import failure_domain as F  # noqa: E402
from lab.fullab import border_checks as B  # noqa: E402
from lab.fullab import isp_edge as E  # noqa: E402

BASE = ROOT / "tests/expected-configs"
EDGES = ["DC1-BORDER-EDGE1", "DC2-BORDER-EDGE1"]
BGP_DEFAULT_LOCAL_PREF = 100      # EOS default local-preference: what the border-leaf default carries on the edge


def fixture(name):
    return json.loads((ROOT / f"tests/fixtures/config_{name}.json").read_text())


def design(fx):
    return fx["data"]["FabricDesign"]["edges"][0]["node"]


def renders(fx):
    try:
        H.render(fx["transform"], fx["data"])
        return True
    except Exception:  # noqa: BLE001 - the template stops the render with an undefined name
        return False


def preference(text: str) -> dict:
    """{neighbor ip: (ISP router name, local-preference or None)} of the IPv4 and IPv6 ISP sessions; plus the
    in-maps of the border-leaf sessions under key 'BL'."""
    lp = {}
    for name, body in re.findall(r"^route-map (\S+) permit 1\n((?:   .*\n)*)", text, re.M):
        m = re.search(r"^   set local-preference (\d+)$", body, re.M)
        lp[name] = int(m.group(1)) if m else None
    out, bl = {}, []
    for ip, router in re.findall(r"^   neighbor (\S+) description (\S+) \S+$", text, re.M):
        rin = re.search(rf"^   neighbor {re.escape(ip)} route-map (\S+) in$", text, re.M)
        if re.search(r"-ISP\d+$", router):
            out[ip] = (router, lp.get(rin.group(1)) if rin else None)
        elif re.search(r"-BL\d+$", router):
            bl.append(rin.group(1) if rin else None)
    out["BL"] = bl
    return out


def test_design_values_descend_above_bgp_default():
    for e in EDGES:
        lp = design(fixture(e))["isp_local_preference"]["value"]
        assert len(lp) >= 2 and all(isinstance(x, int) and x > BGP_DEFAULT_LOCAL_PREF for x in lp), lp
        assert all(a > b for a, b in zip(lp, lp[1:])), lp


def test_edge_render_prefers_own_isp1_then_own_isp2_then_border_leaves():
    for e in EDGES:
        text = (BASE / f"{e}.cfg").read_text()
        want = design(fixture(e))["isp_local_preference"]["value"]
        p = preference(text)
        bl = p.pop("BL")
        assert bl and all(x is None for x in bl), f"{e}: border-leaf sessions must carry no inbound policy: {bl}"
        by_router = {}
        for ip, (router, lp) in p.items():
            assert lp is not None, f"{e} {ip} ({router}): ISP inbound map without set local-preference"
            by_router.setdefault(router, set()).add(lp)
        assert all(len(v) == 1 for v in by_router.values()), by_router          # v4 and v6 agree per ISP router
        k = {r: int(re.search(r"-ISP(\d+)$", r).group(1)) - 1 for r in by_router}
        assert {r: v.pop() for r, v in by_router.items()} == {r: want[i] for r, i in k.items()}
        isp1, isp2 = sorted(k, key=k.get)[:2]
        assert want[k[isp1]] > want[k[isp2]] > BGP_DEFAULT_LOCAL_PREF


def test_template_refuses_bad_preference_lists():
    """Negative controls: each bad list stops the render; the good list renders."""
    good = fixture(EDGES[0])
    assert renders(good)
    for bad in (None, [], [150, 200], [200, 200], [200], [200, "150"], [200, 0]):
        fx = copy.deepcopy(good)
        design(fx)["isp_local_preference"]["value"] = bad
        assert not renders(fx), bad


def test_template_refuses_preference_at_or_below_bgp_default():
    """Review FIX: a positive descending list at or below the BGP default (100) must stop the render, in every
    border-pod template that carries the guard, or the border-leaf default would beat the edge's own ISP."""
    good = fixture(EDGES[0])
    for bad in ([90, 50], [150, 100], [101, 100], [100, 99]):
        fx = copy.deepcopy(good)
        design(fx)["isp_local_preference"]["value"] = bad
        assert not renders(fx), bad
    for t in ("edge", "border_leaf", "dci", "dmz", "service_leaf"):
        text = (ROOT / f"templates/{t}_config.j2").read_text(encoding="utf-8")
        assert "x <= BGP_DEFAULT_LOCAL_PREF" in text, t


def test_template_index_comes_from_the_asn():
    """isp_asn_offset moved by one: ISP1 maps to index -1 and the render stops (index from Infrahub, not the name)."""
    fx = fixture(EDGES[0])
    design(fx)["isp_asn_offset"]["value"] += 1
    assert not renders(fx)
    fx = fixture(EDGES[0])
    design(fx)["isp_local_preference"]["value"] = [300, 120]
    text = H.render(fx["transform"], fx["data"])
    assert sorted({v[1] for k, v in preference(text).items() if k != "BL"}) == [120, 300]


# ---------------------------------------------------------------- lab ISP-1 phase d

LAB = F.load_lab(B.LAB)
TOPO = json.loads((ROOT / "tests/fixtures/fullab/border_topology.json").read_text())
CFG = F.load_configs(BASE)
EDGE = "DC1-BORDER-EDGE1"


def route(*nhs):
    return {"vrfs": {"default": {"routes": {"0.0.0.0/0": {"routeType": "eBGP",
                                                          "vias": [{"nexthopAddr": n} for n in nhs]}}}}}


def test_isp1_plan_takes_the_order_from_the_rendered_local_preference():
    pe = E.build_plan(CFG, TOPO, LAB)["edges"][EDGE]
    t = pe["tested"]
    assert [x["router"] for x in t] == ["DC1-BORDER-ISP1", "DC1-BORDER-ISP2"]
    assert t[0]["local_preference"] > t[1]["local_preference"] > BGP_DEFAULT_LOCAL_PREF
    # the render, not the description order, decides: swap the values and ISP2 becomes the tested primary
    sw = dict(CFG)
    a, b = t[0]["local_preference"], t[1]["local_preference"]
    sw[EDGE] = re.sub(r"set local-preference (\d+)", lambda m: f"set local-preference {b if int(m.group(1)) == a else a}",
                      CFG[EDGE])
    assert [x["router"] for x in E.build_plan(sw, TOPO, LAB)["edges"][EDGE]["tested"]] == ["DC1-BORDER-ISP2",
                                                                                          "DC1-BORDER-ISP1"]


def test_isp1_plan_refuses_a_tie_or_a_missing_preference():
    tie = dict(CFG)
    tie[EDGE] = re.sub(r"set local-preference \d+", "set local-preference 150", CFG[EDGE])
    for cfgs in (tie, {**CFG, EDGE: re.sub(r"^   set local-preference \d+\n", "", CFG[EDGE], flags=re.M)}):
        try:
            E.build_plan(cfgs, TOPO, LAB)
        except ValueError as ex:
            assert "local-preference" in str(ex)
        else:
            raise AssertionError("plan accepted an ISP order without distinct local-preference")


def test_isp1_phase_d_expects_local_isp2_not_the_border_leaves():
    pe = E.build_plan(CFG, TOPO, LAB)["edges"][EDGE]
    isp1, isp2 = (x["isp_ip"] for x in pe["tested"][:2])
    bl = re.findall(r"^   neighbor ([\d.]+) description \S+-BL\d+ ", CFG[EDGE], re.M)
    base = {"pre_rows": [["pre", True, "ok"]], "a": {"summary": {}, "route": route(isp1), "new_log": []},
            "b": {"summary": {}, "new_log": []}, "c": {"summary_after_breach": {}, "summary_after_hold": {}},
            "restore": {}}
    good = dict(base, d={"route_isp1_down": route(isp2), "route_isp1_back": route(isp1)})
    rows = {r[0]: r for r in E.edge_rows(pe, good, LAB["isp"]["warning_log_regex"])}
    assert rows["ISP d ISP1 shut: default via ISP2"][1] == "PASS"
    assert "local-preference own ISP1" in rows["ISP d ISP1 shut: default via ISP2"][2]
    for wrong in (route(*bl[:2]), route(isp2, bl[0])):          # via the borders (the old AS-path tie), or ECMP
        bad = dict(base, d={"route_isp1_down": wrong, "route_isp1_back": route(isp1)})
        rows = {r[0]: r for r in E.edge_rows(pe, bad, LAB["isp"]["warning_log_regex"])}
        assert rows["ISP d ISP1 shut: default via ISP2"][1] == "FAIL", wrong


if __name__ == "__main__":
    bad = 0
    for n, f in sorted(globals().items()):
        if n.startswith("test_"):
            try:
                f()
                print("PASS", n)
            except Exception as e:  # noqa: BLE001
                bad += 1
                print("FAIL", n, type(e).__name__, str(e)[:160])
    sys.exit(1 if bad else 0)
