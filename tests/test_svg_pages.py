"""The SVG fabric pages of diagrams/svgviews.py (underlay, overlay, tenancy, services, management, servers, walks), offline.

Input: a saved Infrahub reply of the full fabric (SVG_PAGES_REPLY, else LAB_PAGES_REPLY). Checks: every page of the
reply builds and passes its own check (every expected device, cable, session and link once, its facts present, no block
overlapping another, no line through a block, plain words); the whole run is deterministic; and each check is shown
failing once on a broken page (a device or a cable removed, a cable twice, a fact changed, a block moved onto
another, a line through a block, a table).
Run: PYTHONPATH=<stub dir>:. python -m tests.test_svg_pages  (or with pytest)
"""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

from diagrams import model, svgviews as SV, views
from diagrams.__main__ import load_reply

REPLY = Path(os.environ.get("SVG_PAGES_REPLY") or os.environ.get("LAB_PAGES_REPLY") or "")
_C: dict = {}


def fv():
    if "fv" not in _C:
        if REPLY and REPLY.is_file():            # a reply saved by python -m diagrams --save-reply
            (d, c, p), extra, design = load_reply(REPLY)
        else:                                       # default: the full scale planned offline
            from tests.test_diagram_views import offline_reply
            (d, c, p), extra, design = offline_reply()
        _C["fv"] = (model.parse(d, c, p), views.parse_views(d, extra, design))
    return _C["fv"]


def pages() -> dict:
    if "pages" not in _C:
        f, v = fv()
        _C["pages"] = SV.build_pages(f, v)
    return _C["pages"]


def test_every_page_builds_and_passes_its_checks():
    p = pages()
    kinds = {k.split("/")[0] for k in p}
    assert kinds == {"underlay", "overlay", "tenancy", "services", "management", "servers", "walks"}, kinds
    f, _v = fv()
    assert f"underlay/{next(iter(f.pods))}.svg" in p or any(k.startswith("underlay/") for k in p)
    for name in ("underlay/DC1-POD01.svg", "underlay/DC1-H1-part1.svg", "underlay/DC1-H1-part2.svg", "overlay/DC1-POD01.svg", "overlay/DC2-CENTRAL.svg",
                 "tenancy/DC1-POD01.svg", "services/DC1-edge.svg", "services/DC1-dci.svg", "services/DC2-firewalls.svg",
                 "management/DC1.svg", "servers/DC1-POD01.svg", "walks/a-same-vlan-DC1-POD01.svg",
                 "walks/b-two-pods-DC1-POD01-DC1-POD02.svg", "walks/e-bum-DC1-POD01.svg"):
        assert name in p, name


def test_deterministic():
    f, v = fv()
    again = SV.build_pages(f, v)
    h = lambda d: hashlib.md5("".join(k + x for k, x in sorted(d.items())).encode()).hexdigest()  # noqa: E731
    assert h(again) == h(pages())


def test_no_table_and_plain_words():
    for k, s in pages().items():
        assert "<table" not in s and not SV.PLAIN.search(s), k


def _drop(svg: str, kind: str, attr: str, ident: str) -> str:
    out, n = re.subn(rf'<g class="{kind}" data-{attr}="{re.escape(ident)}">.*?</g>', "", svg, count=1, flags=re.S)
    assert n == 1, (kind, ident)
    return out


def _first(svg: str, kind: str) -> str:
    return SV.drawn(svg, kind)[0]


def _broken(unit: str, svg: str, check) -> None:
    """The check passes on the page and fails once on each way of breaking it."""
    assert check(svg) == [], unit
    dev = _first(svg, "device")
    got = check(_drop(svg, "device", "name", dev))
    assert any(f"device {dev} drawn 0 times" in e for e in got), (unit, got[:3])
    for kind in ("cable", "session", "link", "tile", "note", "walked"):
        ids = SV.drawn(svg, kind)
        if not ids:
            continue
        got = check(_drop(svg, kind, kind, ids[0]))
        assert any(f"{kind} {ids[0]} drawn 0 times" in e for e in got), (unit, kind, got[:3])
        m = re.search(rf'<g class="{kind}" data-{kind}="{re.escape(ids[0])}">.*?</g>', svg, flags=re.S)
        got = check(svg.replace(m.group(0), m.group(0) * 2, 1))
        assert any(f"{kind} {ids[0]} drawn 2 times" in e for e in got), (unit, kind, got[:3])
    got = check(svg.replace("</svg>", "<table></table></svg>"))
    assert any("not plain words" in e for e in got), unit


def test_checks_fail_on_broken_pages():
    f, v = fv()
    p = pages()
    cs = [c for c in SV.fabric_cables(f) if c.pod == "DC1-POD01"]
    _broken("underlay", p["underlay/DC1-POD01.svg"], lambda s: SV.check_underlay(f, v, "DC1-POD01", cs, s))
    hall = SV.hall_fabric_cables(f, "DC2-CENTRAL")
    gw = SV.gateway_cables(f, hall="DC2-CENTRAL")
    _broken("overlay", p["overlay/DC2-CENTRAL.svg"], lambda s: SV.check_overlay(f, v, "DC2-CENTRAL", hall, gw, s))
    _broken("edge", p["services/DC1-edge.svg"], lambda s: SV.check_links("DC1-edge", f, v, SV.edge_cables(f, "DC1"), s))
    _broken("dci", p["services/DC1-dci.svg"], lambda s: SV.check_links("DC1-dci", f, v, SV.dci_cables(f, "DC1"), s))
    _broken("firewalls", p["services/DC1-firewalls.svg"], lambda s: SV.check_firewalls(f, v, "DC1", s))
    _broken("tenancy", p["tenancy/DC1-POD01.svg"], lambda s: SV.check_tenancy(f, v, "DC1-POD01", s))
    _broken("management", p["management/DC1.svg"], lambda s: SV.check_management(f, v, "DC1", s))
    _broken("servers", p["servers/DC1-POD01.svg"], lambda s: SV.check_servers(f, v, "DC1-POD01", s))


def test_facts_are_checked():
    f, v = fv()
    p = pages()
    s = p["services/DC1-edge.svg"]
    assert any("not drawn" in e for e in SV.check_links("DC1-edge", f, v, SV.edge_cables(f, "DC1"),
                                                         s.replace("10.64.60.0/31", "10.64.60.99/31")))
    t = p["tenancy/DC1-POD01.svg"]
    bad = t.replace("gateway 10.64.64.1<", "gateway 10.64.64.9<")
    assert bad != t and any("10.64.64.1" in e for e in SV.check_tenancy(f, v, "DC1-POD01", bad))
    m = p["management/DC1.svg"]
    bad = m.replace("Ma1 10.200.1.15/24", "Ma1 10.200.1.99/24")
    assert any("10.200.1.15/24" in e for e in SV.check_management(f, v, "DC1", bad))
    o = p["overlay/DC1-POD01.svg"]
    cs = [c for c in SV.fabric_cables(f) if c.pod == "DC1-POD01"]
    assert any("VTEP" in e for e in SV.check_overlay(f, v, "DC1-POD01", cs, [], o.replace("VTEP 10.64.127.5", "VTEP x")))


def test_layout_checks_fail_on_overlap_and_line_through_block():
    f, v = fv()
    s = pages()["services/DC1-edge.svg"]
    assert SV.geometry_problems("edge", s) == []
    m = re.search(r'<g class="device" data-name="DC1-BORDER-EDGE2">\s*<rect x="([\d.]+)" y="([\d.]+)"', s)
    other = re.search(r'<g class="device" data-name="DC1-BORDER-EDGE1">\s*<rect x="([\d.]+)" y="([\d.]+)"', s)
    moved = s.replace(m.group(0), m.group(0).replace(f'x="{m.group(1)}"', f'x="{other.group(1)}"'), 1)
    assert any("overlaps" in e for e in SV.geometry_problems("edge", moved))
    through = s.replace("</svg>", f'<g class="cable" data-cable="x"><line x1="{float(other.group(1)) + 30}" '
                        f'y1="{float(other.group(2)) - 40}" x2="{float(other.group(1)) + 30}" '
                        f'y2="{float(other.group(2)) + 90}" stroke="#000"/></g></svg>')
    assert any("runs through" in e for e in SV.geometry_problems("edge", through))


def test_hall_and_pod_scope():
    f, _v = fv()
    p = pages()
    hall = p["underlay/DC1-H1-part1.svg"] + p["underlay/DC1-H1-part2.svg"]
    pods = {x for x in f.pods if f.pods[x].hall == "DC1-H1"}
    spines = {d.name for d in f.devices.values() if d.pod in pods and d.role == "pod_spine"}
    assert spines <= set(SV.drawn(hall, "device"))        # every pod's spines of the hall, over the two panels
    assert any(f.devices[n].role == "super_spine" for n in SV.drawn(hall, "device"))
    assert "route server" in p["overlay/DC1-POD01.svg"] and "EVPN gateway" in p["overlay/DC2-CENTRAL.svg"]


def test_review_fixes():
    f, v = fv()
    p = pages()
    # panels: no hall page wider than 3800 px; the parts together cover every cable and device once
    for k, s in p.items():
        if k.split("/")[0] in ("underlay", "overlay") and "-H" in k or "-CENTRAL" in k:
            assert SV._svg_width(s) <= SV.PANEL_MAX_W, k
    parts = SV.hall_panels(f, v, "DC1-H1", "underlay")
    cs = SV.hall_fabric_cables(f, "DC1-H1")
    assert len(parts) == 2 and "part 1 of 2" in parts[0][3] and SV.check_parts("h", parts, f, cs) == []
    assert any("on no panel" in e or "over all panels" in e for e in SV.check_parts("h", parts[:1], f, cs))
    # overlay of the DC2 border hall: only the other DC's DCI switches dashed, with their caption; own pod solid
    o = p["overlay/DC2-CENTRAL.svg"]
    assert "DC1 DCI switches, shown for their sessions" in o and 'stroke-width="1.5" stroke-dasharray="7 5"' not in o
    # DCI page: the legend swatch is the drawn line (brown, 400G weight); the far DC's group reads "other DC"
    d = p["services/DC1-dci.svg"]
    assert "400G DCI circuit" in d and "400G cable" not in d and ">other DC<" in d
    assert d.count('stroke="#6d4c41" stroke-width="3.6"') >= 9
    # walks: no second grey fabric row; every copy of the broadcast drawn, and the check fails when one is missing
    assert "fabric cable" not in p["walks/a-same-vlan-DC1-POD01.svg"]
    from diagrams import walks as W
    name = "e-bum-DC1-POD01"
    (svg, w), = [x for k, x in W.build_fabric_walks(f, v, "DC1-POD01").items() if k.startswith("e-bum")]
    assert SV.check_walk(f, name, svg, w) == []
    spine_leaf = [i for i in SV.drawn(svg, "walked") if "-S" in i and "L1|" not in i + "|"][0]
    got = SV.check_walk(f, name, _drop(svg, "walked", "walked", spine_leaf), w)
    assert any("copies drawn" in e for e in got) or any("walked" in e for e in got)
    # plurals and tenancy tiles
    assert not [k for k, s in p.items() if re.search(r"(?<![\d.])1 (segments|devices|VRFs|circuits|leaf pairs|switches)", s)]
    t = p["tenancy/DC1-POD01.svg"]
    assert "1 segment" in t and len(SV.drawn(t, "tile")) == len(views.pod_segments(v, "DC1-POD01"))
    # management: the network and gateway are on the pod's band
    m = p["management/DC1.svg"]
    assert ">gateway 10.200.1.1<" in m and "network 10.200.1.0/24 \u00b7" not in m


if __name__ == "__main__":
    import sys
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception as ex:  # noqa: BLE001
                fails += 1
                print("FAIL", name, repr(ex)[:400])
    sys.exit(1 if fails else 0)
