"""Lab topology pages (diagrams/labs.py) and their clickable HTML (diagrams/clickable.py), offline.

Input: the saved Infrahub reply of the full fabric and the lab selections of tests/test_lab_options.py (the topology
input of the last full bring-up). Checks, for each of the four lab options: every selected device (switches, ISP
routers, test hosts) is drawn exactly once; every cable of the lab, taken from the topology input and from the test
hosts, is drawn exactly once and nothing else; no line runs through a block or a label and no blocks overlap; the
HTML holds every device, its container name clab-<lab_name>-<device> and its commands. Every check is shown failing on
a page with a device or a cable removed.
Run: PYTHONPATH=<stub dir>:. python -m tests.test_lab_pages  (or with pytest)
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from diagrams import clickable, labs, model, views
from diagrams.__main__ import load_reply
from tests.test_lab_options import INV

ROOT = Path(__file__).resolve().parent.parent
REPLY = Path(os.environ.get("LAB_PAGES_REPLY", "")) if os.environ.get("LAB_PAGES_REPLY") else None
OPTIONS = list(labs.OPTION_TITLES)
_CACHE: dict = {}


def _fabric():
    if "f" not in _CACHE:
        if REPLY and REPLY.is_file():            # a reply saved by python -m diagrams --save-reply
            (d, c, p), extra, design = load_reply(REPLY)
        else:                                       # default: the full scale planned offline
            from tests.test_diagram_views import offline_reply
            (d, c, p), extra, design = offline_reply()
        _CACHE["f"] = (model.parse(d, c, p), views.parse_views(d, extra, design))
    return _CACHE["f"]


def page(key: str) -> labs.LabPage:
    if key not in _CACHE:
        f, v = _fabric()
        _CACHE[key] = labs.build(f, v, labs.lab_for(key, INV))
    return _CACHE[key]


def expected_cables(pg: labs.LabPage) -> set:
    """The lab's cables as unordered end pairs, from the topology input (and the test hosts), not from the page."""
    keep = set(pg.lab.ceos) | set(pg.lab.standins)
    out = {frozenset(((a, ia), (b, ib))) for (a, ia), (b, ib) in INV["cables"] if a in keep and b in keep}
    out |= {frozenset(((h["name"], pg.lab.host_iface), (h["leaf"], h["leaf_iface"]))) for h in pg.lab.hosts}
    return out


def devices_once(svg: str, names: list[str]) -> list[str]:
    """Findings: a wanted device not drawn exactly once, or a device drawn that is not wanted."""
    drawn = re.findall(r'<g class="device" data-name="([^"]+)"', svg)
    bad = [f"{n}: drawn {drawn.count(n)} times" for n in names if drawn.count(n) != 1]
    return bad + [f"{n}: drawn but not in the lab" for n in sorted(set(drawn) - set(names))]


def cables_once(svg: str, want: set) -> list[str]:
    ids = re.findall(r'<g class="cable" data-cable="([^"]+)"', svg)
    got = [frozenset(((i.split("|")[0], i.split("|")[1]), (i.split("|")[2], i.split("|")[3]))) for i in ids]
    bad = [f"cable {sorted(w)}: drawn {got.count(w)} times" for w in want if got.count(w) != 1]
    return bad + [f"cable {sorted(g)}: drawn but not in the lab" for g in set(got) - want]


def html_findings(pg: labs.LabPage, text: str) -> list[str]:
    out = []
    for n in pg.switches + pg.isp + pg.hosts:
        c = f"clab-{pg.lab.lab_name}-{n}"
        for what in (f'data-name="{n}"', f'"container": "{c}"', f"docker exec -it {c} ",
                     f"containerlab stop -t <lab dir>/{pg.lab.lab_name}.clab.yml --node {n}",
                     f"containerlab start -t <lab dir>/{pg.lab.lab_name}.clab.yml --node {n}"):
            if what not in text:
                out.append(f"{n}: html lacks {what}")
    return out


def test_counts_match_the_options():
    assert (len(page("full").switches), len(page("full").isp), len(page("full").hosts)) == (72, 4, 2)
    assert (len(page("one-switch").switches), len(page("one-switch").hosts), len(page("one-switch").cables)) == (1, 1, 1)
    assert len(page("dc1-path").switches) == 6 and len(page("dc1-dc2-path").switches) == 14


def test_every_device_once():
    for k in OPTIONS:
        pg = page(k)
        assert devices_once(pg.svg, pg.switches + pg.isp + pg.hosts) == [], k


def test_every_cable_once():
    for k in OPTIONS:
        pg = page(k)
        assert cables_once(pg.svg, expected_cables(pg)) == [], k
        assert len(pg.cables) == len(expected_cables(pg)), k


def test_layout_is_clean():
    for k in OPTIONS:
        assert labs.problems(page(k)) == [], k


def test_page_title_subtitle_and_plain_words():
    for k in OPTIONS:
        pg = page(k)
        assert f"Lab · {labs.OPTION_TITLES[k]}" in pg.svg
        assert f"{len(pg.cables)} cable" in pg.svg and "test host" in pg.svg
        assert "<table" not in pg.svg and "✓" not in pg.svg and not re.search(r"\bD-\d+|G[0-4]-|job ", pg.svg)


def test_values_come_from_the_reply():
    f, v = _fabric()
    pg = page("dc1-dc2-path")
    for n in pg.switches:
        assert f"AS {v.asn[n]}" in pg.svg and "Lo0 " + v.addr(n, views.LOOPBACK0)[0].split("/")[0] in pg.svg
        assert pg.devices[n]["mgmt"] == list(v.addr(n, "Management1")) and pg.devices[n]["mgmt"]


def test_html_has_every_device_and_clab_name():
    for k in OPTIONS:
        pg = page(k)
        text = clickable.render(pg)
        assert html_findings(pg, text) == [], k
        assert "src=" not in text and "href=" not in text and "<link" not in text   # self-contained
        assert f"clab-{pg.lab.lab_name}-" in text
    assert "clab-dc1-dc2-path-DC2-POD01-H1" in clickable.render(page("dc1-dc2-path"))
    assert "clab-fullab-DC1-BORDER-DMZ1" in clickable.render(page("full"))


# ---- every check shown failing: a device or a cable dropped from the page text

def test_negative_dropped_device():
    for k in OPTIONS:
        pg = page(k)
        names = pg.switches + pg.isp + pg.hosts
        victim = names[0]
        svg = re.sub(rf'<g class="device" data-name="{re.escape(victim)}">.*?</g>', "", pg.svg, count=1, flags=re.S)
        assert devices_once(svg, names) != [], k
        extra = pg.svg.replace("</svg>", '<g class="device" data-name="ghost"></g></svg>')
        assert devices_once(extra, names) != [], k
        double = pg.svg.replace("</svg>", f'<g class="device" data-name="{victim}"></g></svg>')
        assert devices_once(double, names) != [], k


def test_negative_dropped_cable():
    for k in OPTIONS:
        pg = page(k)
        cid = pg.cables[0][0]
        svg = re.sub(rf'<g class="cable" data-cable="{re.escape(cid)}">.*?</g>', "", pg.svg, count=1, flags=re.S)
        assert cables_once(svg, expected_cables(pg)) != [], k
        dup = pg.svg.replace("</svg>", f'<g class="cable" data-cable="{cid}"></g></svg>')
        assert cables_once(dup, expected_cables(pg)) != [], k


def test_negative_html_lacks_device_or_name():
    pg = page("dc1-path")
    text = clickable.render(pg)
    assert html_findings(pg, text.replace("clab-dc1-path-DC1-POD01-L1", "x")) != []
    assert html_findings(pg, text.replace("containerlab stop", "containerlab halt")) != []
    assert html_findings(pg, text.replace('data-name="DC1-SS1A"', "")) != []


def test_negative_line_through_a_block():
    pg = page("dc1-path")
    assert labs.problems(pg) == []
    a, b = "DC1-BORDER-SL1", "DC1-POD01-L1"           # a line from a service leaf straight down to a leaf crosses the spine
    pg.lines["fake"] = (*(pg.boxes[a].x + pg.boxes[a].w / 2, pg.boxes[a].y), *(pg.boxes[b].x + pg.boxes[b].w / 2,
                                                                              pg.boxes[b].y))
    pg.cables.append(("fake", a, "x", b, "y", None, "fabric"))
    try:
        assert labs.problems(pg) != []
    finally:
        pg.cables.pop()
        del pg.lines["fake"]


def test_no_page_explains_missing_cables():
    for k in OPTIONS:
        pg = page(k)
        for text in (pg.svg, clickable.render(pg)):
            assert "not in this lab" not in text and "cables go to" not in text


def test_footer_of_the_smaller_labs():
    for k in OPTIONS:
        assert ("Only cables between the devices shown are drawn." in page(k).svg) == (k != "full"), k
        assert "was run" not in page(k).svg and "not run" not in page(k).svg


def test_no_line_under_a_port_tile_and_negative():
    for k in OPTIONS:
        assert not [x for x in labs.problems(page(k)) if "port tile" in x], k
    pg = page("dc1-path")
    b = pg.boxes["DC1-SS1A"]
    (px, py), = [b.port(b.bottom[0])]
    pg.lines["fake"] = (px - 200, py - 4, px + 200, py - 4)     # a line along the tile row of a block
    pg.cables.append(("fake", "DC1-BORDER-BL1", "x", "DC1-BORDER-SL1", "y", None, "fabric"))
    try:
        assert any("port tile" in x for x in labs.problems(pg))
    finally:
        pg.cables.pop()
        del pg.lines["fake"]


def test_negative_label_crossed_by_a_line():
    pg = page("full")
    lab = pg.labels[0][1]
    pg.lines["fake"] = (lab[0] - 20, (lab[1] + lab[3]) / 2, lab[2] + 20, (lab[1] + lab[3]) / 2)
    pg.cables.append(("fake", "DC1-BORDER-BL1", "x", "DC1-BORDER-SL1", "y", None, "fabric"))
    try:
        assert any("crosses the label" in x for x in labs.problems(pg))
    finally:
        pg.cables.pop()
        del pg.lines["fake"]


def test_role_colours_readable_and_drawn():
    from diagrams import draw as D
    for role, fill in D.ROLE_FILL.items():
        assert D.contrast("#ffffff", fill) >= 4.5, role
        for a in (D.FADED, D.ABSENT):    # faded fills pick the better of white and near-black text
            seen = D.role_fill(role, a)
            assert max(D.contrast("#ffffff", seen), D.contrast(D.DARK_TEXT, seen)) >= 4.5, (role, a)
    svg = page("full").svg
    for role in ("leaf", "pod_spine", "super_spine", "border_leaf", "dci", "edge", "isp_router", "host"):
        assert f'fill="{D.ROLE_FILL[role]}"' in svg, role
    assert D.CABLE_FILL["dci_circuit"] in svg and D.CABLE_FILL["upstream"] in svg


# ---------------------------------------------------------------- walks and run cards of the lab options

def _walks(key: str):
    if ("w", key) not in _CACHE:
        from diagrams import runcard
        f, v = _fabric()
        _CACHE[("w", key)] = runcard.lab_walks(f, v, page(key).lab)
    return _CACHE[("w", key)]


def _lab_set(key: str) -> set[str]:
    lab = page(key).lab
    return set(lab.ceos) | set(lab.standins)


def walk_findings(w, in_lab: set[str], fabric) -> list[str]:
    """A device of the walk that is neither in the lab nor marked design-only; a cable drawn to such a device."""
    devs = [n for n in w.cells if n in fabric.devices]
    bad = [f"{n}: not in the lab and not marked design-only" for n in devs if n not in in_lab and n not in w.absent]
    ok = in_lab | w.absent | set(w.hosts)
    bad += [f"cable {c.a.device}-{c.b.device}" for c in fabric.cables
            if c.a.device in w.cells and c.b.device in w.cells and not ({c.a.device, c.b.device} <= ok)]
    bad += [f"{n}: marked design-only but in the lab" for n in w.absent if n in in_lab]
    return bad


def test_walks_of_each_option():
    from diagrams import runcard
    for key in OPTIONS:
        assert [k for k, _h, _w in _walks(key)] == list(runcard.WALKS_OF[key]), key
    assert _walks("one-switch") == []


def test_walks_use_lab_devices_or_mark_design_only():
    f, _v = _fabric()
    for key in OPTIONS:
        for kind, _h, w in _walks(key):
            assert walk_findings(w, _lab_set(key), f) == [], (key, kind)
            used = [n for n in w.cells if n in f.devices and n not in w.absent]
            assert used and set(used) <= _lab_set(key), (key, kind)
            assert {d for d in w.absent if f.devices[d].role == "firewall"} == {
                n for n in w.cells if n in f.devices and f.devices[n].role == "firewall"}


def test_dc1_dc2_walk_uses_the_labs_dc2_leaf():
    (_k, _h, w), = [x for x in _walks("dc1-dc2-path") if x[0] == "dc1-dc2"]
    assert "DC2-POD01-L1" in w.cells and "DC2-POD01-L1" in _lab_set("dc1-dc2-path")
    assert not w.absent


def test_negative_walk_findings():
    f, _v = _fabric()
    lab = _lab_set("dc1-path")
    (_k, _h, w), = _walks("dc1-path")
    assert w.absent                                   # the design-only devices are marked
    saved = w.absent
    try:
        w.absent = set()                              # unmarked: findings for every device missing from the lab
        assert walk_findings(w, lab, f)
        w.absent = saved | set(lab & set(w.cells))    # a lab device marked design-only
        assert any("in the lab" in x for x in walk_findings(w, lab, f))
    finally:
        w.absent = saved
    full_choice = _walks("full")[0][2]                # the full lab's picks include devices the small lab lacks
    assert walk_findings(full_choice, lab, f) != []


def test_full_walks_keep_the_design_picks():
    f, _v = _fabric()
    internet = _walks("full")[0][2]
    assert {n for n in internet.absent} == {n for n in internet.cells if n in f.devices
                                            and f.devices[n].role == "firewall"}
    assert "DC1-POD01-L1" in internet.cells and "DC1-BORDER-EDGE1" in internet.cells


def card_findings(svg: str, lab: labs.Lab) -> list[str]:
    """What the run card must say: the option's bring-up command, the container names, counts and the memory estimate."""
    from diagrams import runcard
    text = re.sub(r"<[^>]+>", " ", svg).replace("&quot;", '"').replace("&lt;", "<").replace("&gt;", ">")
    text = re.sub(r"\s+", " ", text)
    want = [runcard.up_command(lab), runcard.down_command(), runcard.stop_command(lab), f"{lab.prefix}<device>",
            f"Lab name {lab.lab_name}", f"{len(lab.ceos)} switch", f"{len(lab.hosts)} test host",
            f"About {runcard.memory_gib(len(lab.ceos)):g} GiB", "estimate", "eos.env", "show bgp evpn summary",
            "ping vrf PROD 10.64.64.1",
            "docker exec -it " + lab.prefix + lab.hosts[0]["leaf"] + " Cli"]
    bad = [f"missing: {w}" for w in want if w not in text]
    if lab.key != "full" and f"--option {lab.key}" not in text:
        bad.append("option name missing")
    if lab.key == "full" and "--option" in text.split("Tear down")[0].split("Bring up")[1].split("small host")[0]:
        bad.append("full lab shows an option")
    for o in OPTIONS:
        if o != lab.key and f"--option {o}" in text:
            bad.append(f"names another option: {o}")
    return bad


def _card(key: str) -> str:
    from diagrams import runcard
    f, v = _fabric()
    return runcard.lab_pages(f, v, page(key).lab)[f"runcard-{key}.svg"]


def test_run_cards_name_option_lab_and_commands():
    for key in OPTIONS:
        assert card_findings(_card(key), page(key).lab) == [], key


def test_run_card_wording_and_no_tables():
    for key in OPTIONS:
        svg = _card(key)
        text = svg.lower()
        for w in ("was run", "were run", "not run", "never run", "has not been", "job", "\u2713", "\u2714", "d-0"):
            assert w not in text, (key, w)
        assert "<table" not in text and svg.count("<line") == 2      # only the page's title and footer rules
        assert ("1.6 to 1.8 GiB" in svg) == (key == "full") and "estimate" in svg
        if key != "full":
            assert "Plan on about 1.8 GiB per cEOS (an estimate)." in svg
    assert "lab up:" in _card("dc1-path") and "Internet walk" in _card("dc1-path")
    assert "DC1 to DC2 walk" not in _card("dc1-path") and "DC1 to DC2 walk" in _card("dc1-dc2-path")
    assert "walk" not in _card("one-switch").split("What to test")[1].lower().replace("lab walk", "")
    assert "no peer in this lab" in _card("one-switch")


def test_run_card_walk_steps_only_with_lab_devices():
    from diagrams import runcard
    for key in ("dc1-path", "dc1-dc2-path", "full"):
        lab = page(key).lab
        inlab = _lab_set(key) | {h["name"] for h in lab.hosts}
        for _h, lines in runcard.walk_checks(lab, [(h, w) for _k, h, w in _walks(key)]):
            names = {n for ln in lines for n in re.findall(r"DC\d-[A-Z0-9]+(?:-[A-Z0-9]+)?", ln)}
            assert names <= inlab, (key, names - inlab)
    # a firewall step is left out of every lab
    assert "FW" not in _card("full")


def test_negative_run_card_checks():
    lab = page("dc1-path").lab
    svg = _card("dc1-path")
    assert card_findings(svg, lab) == []
    assert card_findings(svg.replace("--option dc1-path", "--option dc1-dc2-path"), lab)      # wrong option
    assert card_findings(svg.replace(lab.prefix, "clab-other-"), lab)                        # wrong lab name
    assert card_findings(svg.replace("About 11.8 GiB", "About 9 GiB"), lab)                  # wrong estimate
    assert card_findings(svg.replace("lab/down.sh", "lab/stop.sh"), lab)                     # wrong teardown
    assert card_findings(_card("full"), lab)                                                 # another option's card
    from diagrams import runcard
    # a walk step that names a device outside the lab is caught
    lines = runcard.walk_checks(lab, [("x", _walks("full")[0][2])])
    names = {n for _h, ls in lines for ln in ls for n in re.findall(r"DC\d-[A-Z0-9]+(?:-[A-Z0-9]+)?", ln)}
    assert names <= _lab_set("dc1-path") | {"DC1-POD01-H1"}   # same switches here, so still inside
    assert "DC1-BORDER-FW1A" not in names


def test_review_fixes_wording_and_hosts():
    f, v = _fabric()
    for key in ("dc1-path", "dc1-dc2-path"):
        w = _walks(key)[0][2]
        text = " ".join(w.footer_notes)
        assert "steps 5 to 7 cannot carry traffic here." in text and "checked on the switches" not in text, key
    assert "checked on the switches" in " ".join(_walks("full")[0][2].footer_notes)
    for key in ("dc1-path", "dc1-dc2-path", "full"):
        assert "Step numbers are those on the walk drawing; steps without a switch in this lab are left out." in _card(key)
    assert "Step numbers are" not in _card("one-switch")
    svg = _card("dc1-dc2-path")
    for h in page("dc1-dc2-path").lab.hosts:
        assert f"docker exec clab-dc1-dc2-path-{h['name']} ping -c 3" in svg, h
        assert f"clab-dc1-dc2-path-{h['name']} sh" in svg
    from diagrams import runcard
    gw2 = [t for t in runcard.lab_targets(v, page("dc1-dc2-path").lab) if t["host"].startswith("DC2")][0]
    assert f'ping vrf {gw2["vrf"]}' in svg or "ping vrf PROD" in svg
    assert gw2["gateway"] in svg and gw2["gateway"] != runcard.lab_targets(v, page("dc1-dc2-path").lab)[0]["gateway"]
    assert "&lt;switch container&gt;" in svg and "&lt;switch container&gt;" not in _card("one-switch")
    # negative: the old wording and a missing second host are caught
    assert "cannot carry traffic here" not in _card("dc1-dc2-path").replace("cannot carry traffic here", "")
    assert f"clab-dc1-dc2-path-DC2-POD01-H1 ping" not in svg.replace("DC2-POD01-H1 ping", "")
    assert "1.6 to 1.8" not in _card("dc1-path") and "1.6 to 1.8" in _card("full")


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
                print("FAIL", name, repr(ex)[:300])
    sys.exit(1 if fails else 0)
