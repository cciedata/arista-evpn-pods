"""Packet walks: the path of one packet drawn on the real topology it crosses, with numbered steps on the cables and
the step text beside the drawing. Devices sit on a fixed grid of cells chosen per walk; every value printed comes
from the parsed Infrahub reply (diagrams.views). Lab-only facts (the lab test host's cable) are passed in and
labelled as lab facts on the page.
"""
from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field

from diagrams import draw as D
from diagrams.model import Fabric
from diagrams.pages import addr_lines, cable_speed, natural, speed_legend, wrap
from diagrams.views import LOOPBACK0, VTEP_LOOPBACK, Views

CELL_W, CELL_H = 250, 190
PATH = "#cc4e00"
X0, Y0 = 40, 170


@dataclass
class Step:
    n: str                       # badge text, "4" or "4 · 8"
    title: str
    lines: list[str]
    hop: tuple | None = None    # the device pair whose cable carries the step, or a list of pairs (badge on the first)


@dataclass
class Walk:
    title: str
    subtitle: str
    cells: dict[str, tuple[float, float]]   # device -> (column, row) on the grid
    steps: list[Step]
    groups: list[tuple[str, list[str], str]] = field(default_factory=list)   # (label, devices, kind pair|zone)
    hosts: dict[str, list[str]] = field(default_factory=dict)              # host name -> lines (not in Infrahub)
    host_cables: list[tuple[str, str, str, str]] = field(default_factory=list)   # host, port, device, port
    absent: set[str] = field(default_factory=set)                          # in the design, not in the lab
    soft: list[tuple[str, str, str]] = field(default_factory=list)          # dashed link: a, b, label
    footer_notes: list[str] = field(default_factory=list)
    absent_text: str = "not in the lab yet"
    footer: str = ""             # page footer; the lab text when empty
    host_label: str = "test host"


def _lines(fabric: Fabric, v: Views, n: str) -> list[str]:
    role = {"isp_router": "ISP router", "dmz": "DMZ", "dci": "DCI"}.get(fabric.devices[n].role,
                                                         (fabric.devices[n].role or "-").replace("_", " "))
    out = [n, role + (f" · AS {v.asn[n]}" if v.asn.get(n) else "")]
    return out + addr_lines(v, n, mgmt=False)


def render(fabric: Fabric, v: Views, w: Walk) -> str:
    names = [n for n in w.cells if n in fabric.devices]
    cables = [c for c in fabric.cables if c.a.device in w.cells and c.b.device in w.cells]
    pos = {n: (X0 + D.GUTTER * 0 + col * CELL_W, Y0 + row * CELL_H) for n, (col, row) in w.cells.items()}
    lines = {n: _lines(fabric, v, n) for n in names}
    lines.update(w.hosts)
    width = {n: max(D.text_w(lines[n][0], 12), *(D.text_w(t, 9.5) for t in lines[n][1:])) + 28 for n in w.cells}
    boxes: dict[str, D.Box] = {}
    for n, (x, y) in pos.items():
        bw = max(width[n], 150)
        role = "host" if n in w.hosts else fabric.devices[n].role
        boxes[n] = D.Box(n, x + (CELL_W - bw) / 2, y, bw, D.role_fill(role), lines[n], h=D.box_h(len(lines[n])),
                         opacity=D.ABSENT if n in w.absent else 1.0)
    ends = [(c.a.device, c.a.interface, c.b.device, c.b.interface) for c in cables] + \
           [(h, hp, d, dp) for h, hp, d, dp in w.host_cables]
    # each cable end on the side facing its peer; ports on a side ordered by the peer's x (or y)
    side: dict[tuple[str, str], tuple[str, float]] = {}
    for a, ai, b, bi in ends:
        ax, ay = boxes[a].x + boxes[a].w / 2, boxes[a].y
        bx, by = boxes[b].x + boxes[b].w / 2, boxes[b].y
        if abs(ay - by) < 1:
            side[(a, ai)] = ("right" if bx > ax else "left", by)
            side[(b, bi)] = ("left" if bx > ax else "right", ay)
        else:
            side[(a, ai)] = ("top" if by < ay else "bottom", bx)
            side[(b, bi)] = ("bottom" if by < ay else "top", ax)
    for n, b in boxes.items():
        for s in ("top", "bottom", "left", "right"):
            ports = sorted((i for (d, i), (sd, _k) in side.items() if d == n and sd == s),
                           key=lambda i: (side[(n, i)][1], natural(i)))
            setattr(b, s, ports)
        if b.left or b.right:
            b.h = max(b.h, max(len(b.left), len(b.right)) * D.TILE_H + 24)
            grow = D.TILE_W * ((1 if b.left else 0) + (1 if b.right else 0)) / 2
            b.w += grow
            if b.left:
                b.x -= grow / 2

    body: list[str] = []
    right_edge = max(b.x + b.w for b in boxes.values()) + 40
    bottom = max(b.y + b.h for b in boxes.values()) + 50
    # zones and pairs
    for label, members, kind in w.groups:
        ms = [boxes[m] for m in members]
        x0 = min(b.x for b in ms) - (40 if kind == "zone" else 14)
        x1 = max(b.x + b.w for b in ms) + (40 if kind == "zone" else 14)
        y0 = min(b.y for b in ms) - (52 if kind == "zone" else 26)
        y1 = max(b.y + b.h for b in ms) + (36 if kind == "zone" else 26)
        if kind == "zone":
            body.append(f'<rect x="{x0:.1f}" y="{y0:.1f}" width="{x1 - x0:.1f}" height="{y1 - y0:.1f}" rx="10" '
                        f'fill="{D.PANEL}" stroke="{D.RULE}"/>')
            body.append(f'<text x="{x1 - 14:.1f}" y="{y0 + 20:.1f}" font-size="11" font-weight="700" '
                        f'fill="{D.MUTED}" text-anchor="end">{D.esc(label)}</text>')
        else:
            body.append(f'<rect x="{x0:.1f}" y="{y0:.1f}" width="{x1 - x0:.1f}" height="{y1 - y0:.1f}" rx="6" '
                        f'fill="none" stroke="{D.PAIR}" stroke-width="1.6" stroke-dasharray="6 4"/>')
    # cables, with the walked ones under a wide path stroke
    walked, shaded = {}, set()
    for st in w.steps:
        hops = st.hop if isinstance(st.hop, list) else [st.hop] if st.hop else []
        for hp in hops:
            shaded.add(frozenset(hp))
            if st.n not in walked.get(frozenset(hp), []):
                walked.setdefault(frozenset(hp), []).append(st.n)
    drawn_pairs: dict[frozenset, list] = {}
    for a, ai, b, bi in ends:
        drawn_pairs.setdefault(frozenset((a, b)), []).append((a, ai, b, bi))
    for key, cs in drawn_pairs.items():
        if key in shaded:
            a, ai, b, bi = cs[0]
            body.append(f'<g class="walked" data-walked="{D.esc("|".join(sorted(key)))}">' +
                        D.cable(boxes[a].port(ai), boxes[b].port(bi), colour=PATH, width=9).replace(
                            "stroke-linecap", 'stroke-opacity="0.35" stroke-linecap') + "</g>")
    for a, ai, b, bi in ends:
        c = next((c for c in cables if {c.a.device, c.b.device} == {a, b} and
                  {c.a.interface, c.b.interface} == {ai, bi}), None)
        body.append(D.cable(boxes[a].port(ai), boxes[b].port(bi),
                            colour=D.cable_colour(D.cable_role(c.a.role, c.b.role) if c else "host"),
                            width=D.speed_width(cable_speed(v, c) if c else None)))
    for a, b, label in w.soft:
        pa = (boxes[a].x + boxes[a].w, boxes[a].y + boxes[a].h / 2)
        pb = (boxes[b].x, boxes[b].y + boxes[b].h / 2)
        body.append(D.cable(pa, pb, colour=PATH, width=2.2, dashed=True))
        body.append(f'<text x="{(pa[0] + pb[0]) / 2:.1f}" y="{pa[1] - 18:.1f}" font-size="9.5" fill="{PATH}" '
                    f'text-anchor="middle">{D.esc(label)}</text>')
    for n in sorted(boxes, key=natural):
        if n in w.absent:
            b = boxes[n]
            top = D.TILE_H / 2 + 5 if b.top else 4
            bot = D.TILE_H / 2 + 5 if b.bottom else 4
            body.append(f'<rect x="{b.x - 6:.1f}" y="{b.y - top:.1f}" width="{b.w + 12:.1f}" '
                        f'height="{b.h + top + bot:.1f}" rx="5" fill="none" stroke="{D.INK}" stroke-width="1.2" '
                        f'stroke-dasharray="4 3"/>')
        body += boxes[n].svg()
    # step badges on the walked cable (or the dashed link), each away from the other cables and badges
    placed: list = []
    for key, ns in walked.items():
        a, ai, b, bi = drawn_pairs[key][0] if key in drawn_pairs else (None, None, None, None)
        if a is None:
            a2, b2 = sorted(key, key=lambda n: boxes[n].x)
            pa = (boxes[a2].x + boxes[a2].w, boxes[a2].y + boxes[a2].h / 2)
            pb = (boxes[b2].x, boxes[b2].y + boxes[b2].h / 2)
        else:
            pa, pb = boxes[a].port(ai), boxes[b].port(bi)
        badge = " · ".join(ns)
        others = [(boxes[a_].port(ai_), boxes[b_].port(bi_)) for a_, ai_, b_, bi_ in ends
                  if frozenset((a_, b_)) != key]
        # the point along this cable farthest from every other cable and from the badges already placed
        pts = [(pa[0] + (pb[0] - pa[0]) * t_, pa[1] + (pb[1] - pa[1]) * t_, t_) for t_ in
               [0.14 + 0.02 * k for k in range(37)]]
        best = max(pts, key=lambda q_: min([_seg_dist(q_[:2], o) for o in others] +
                                           [((q_[0] - x_) ** 2 + (q_[1] - y_) ** 2) ** 0.5 for x_, y_ in placed] +
                                           [80]) - abs(q_[2] - 0.5) * 6)
        placed.append(best[:2])
        body += _badge(best[0], best[1], badge)

    # step text beside the drawing
    tx = right_edge + 30
    ty = Y0 - 20
    tw = 470
    body.append(f'<text x="{tx:.1f}" y="{ty:.1f}" font-size="13" font-weight="700" fill="{D.INK}">'
                f'The walk, step by step</text>')
    ty += 22
    for st in w.steps:
        body += _badge(tx + 12, ty + 4, st.n.split(" ")[0])
        tl = wrap(st.title, tw - 40, 10.5)
        for i, t in enumerate(tl):
            body.append(f'<text x="{tx + 34:.1f}" y="{ty + 8 + i * 14:.1f}" font-size="10.5" font-weight="700" '
                        f'fill="{D.INK}">{D.esc(t)}</text>')
        ty += 14 * len(tl) + 4
        for ln in st.lines:
            for t in wrap(ln, tw - 40):
                body.append(f'<text x="{tx + 34:.1f}" y="{ty + 8:.1f}" font-size="9.5" fill="{D.INK}">'
                            f'{D.esc(t)}</text>')
                ty += 13
        ty += 12
    for note in w.footer_notes:
        for t in wrap(note, tw):
            body.append(f'<text x="{tx:.1f}" y="{ty + 8:.1f}" font-size="9.5" fill="{D.MUTED}">{D.esc(t)}</text>')
            ty += 13
        ty += 6
    page_w = tx + tw + 40
    sp_rows, sp_note = speed_legend(v, fabric, cables, names)
    y_key = max(bottom, ty + 20)
    roles = {fabric.devices[n].role for n in names if n not in w.absent}
    absent_roles = {fabric.devices[n].role for n in names if n in w.absent}
    cab_roles = {D.cable_role(c.a.role, c.b.role) for c in cables} | ({"host"} if w.host_cables else set())
    items = D.role_items(roles | ({"host"} if w.hosts else set()), labels={"host": w.host_label},
                         absent=absent_roles, absent_text=w.absent_text)
    items += [("port", "port"), *sp_rows, *D.cable_items(cab_roles - {"fabric"} if sp_rows else cab_roles)]
    items += [("pair", "switch pair")] if any(k == "pair" for _l, _m, k in w.groups) else []
    key, key_h = D.key_strip(MARGIN_L, y_key, page_w - 2 * MARGIN_L, items, note=sp_note)
    body += key
    body += _badge(MARGIN_L + 12, y_key + key_h + 10, "1")
    body.append(f'<text x="{MARGIN_L + 32:.1f}" y="{y_key + key_h + 14:.1f}" font-size="9.5" fill="{D.INK}">'
                f'step of the walk, on the cable that carries it; the shaded cables are the path</text>')
    page_h = y_key + key_h + 70
    return D.page(page_w, page_h, w.title, w.subtitle, body,
                  w.footer or "Generated from Infrahub: devices, cables, VRFs, segments, attachments and IP addresses as "
                  "stored there; the lab test host and its cable from the lab topology.")


MARGIN_L = 32


def _seg_dist(p, seg) -> float:
    (x1, y1), (x2, y2) = seg
    dx, dy = x2 - x1, y2 - y1
    L = dx * dx + dy * dy or 1
    t = max(0.0, min(1.0, ((p[0] - x1) * dx + (p[1] - y1) * dy) / L))
    return ((p[0] - x1 - t * dx) ** 2 + (p[1] - y1 - t * dy) ** 2) ** 0.5


def _badge(x: float, y: float, text: str) -> list[str]:
    r = 11 if len(text) <= 2 else 8 + len(text) * 3.2
    return [f'<rect x="{x - r:.1f}" y="{y - 11:.1f}" width="{2 * r:.1f}" height="22" rx="11" fill="{PATH}" '
            f'stroke="#ffffff" stroke-width="2"/>',
            f'<text x="{x:.1f}" y="{y + 4:.1f}" font-size="10.5" font-weight="700" fill="#ffffff" '
            f'text-anchor="middle">{D.esc(text)}</text>']


# ---------------------------------------------------------------- the walks

def _one(xs, what):
    xs = list(xs)
    if len(xs) != 1:
        raise ValueError(f"{what}: expected one, found {len(xs)}")
    return xs[0]


def _strip(a: str) -> str:
    return a.split("/")[0]


def _segment(v: Views, pod: str, vlan: int):
    return _one((s for s in v.segments if s.pod == pod and s.vlan == vlan), f"segment {vlan} of {pod}")


def _host_addr(prefix: str, offset: int) -> str:
    return str(ipaddress.ip_network(prefix)[offset])


def _gateway(v: Views, prefix: str) -> str:
    return _host_addr(prefix, int(v.design["anycast_gateway_host_offset"]))


def _cable_addr(fabric: Fabric, v: Views, a: str, b: str) -> tuple[str, str, str, str]:
    """(a port, a IPv4, b port, b IPv4) of the first cable between a and b."""
    c = _one([c for c in fabric.cables if {c.a.device, c.b.device} == {a, b}][:1], f"cable {a} - {b}")
    ea, eb = (c.a, c.b) if c.a.device == a else (c.b, c.a)
    v4 = lambda e: next((x for x in v.addr(e.device, e.interface) if ":" not in x), "-")  # noqa: E731
    return ea.interface, v4(ea), eb.interface, v4(eb)


def _vtep(v: Views, n: str) -> str:
    return _strip(_one(v.addr(n, VTEP_LOOPBACK), f"VTEP of {n}"))


def _first(lab: set[str] | None):
    """Sort key that puts the devices of the lab first and keeps the given order inside each group (no lab: none)."""
    return (lambda n: 0) if lab is None else (lambda n: n not in lab)


def internet_walk(fabric: Fabric, v: Views, site: str, pod: str, vlan: int, host_offset: int,
                  lab_host: tuple[str, str, str, str], lab: set[str] | None = None) -> Walk:
    """A lab host in `pod`, VLAN `vlan`, to the internet: leaf, pod spine, super-spine, service leaf, the tenant's
    firewall pair, the transit firewall pair, service leaf, super-spine, border leaf, edge, ISP.

    lab: the devices of the lab being drawn (None: the full lab). The leaf, spine, super-spine, border leaf, service
    leaf, edge and ISP router are taken from the lab first; devices of the design that are not in it are drawn as
    design-only."""
    host, hport, leaf, lport = lab_host
    first = _first(lab)
    seg = _segment(v, pod, vlan)
    vrf = v.vrfs[seg.vrf]
    transit = _one((x for x in v.vrfs.values() if x.role == "transit"), "transit VRF")
    att = _one((a for a in v.attachments if a.vrf == seg.vrf and fabric.pods[a.pod].site == site), "tenant hand-off")
    att_t = _one((a for a in v.attachments if a.vrf == transit.name and fabric.pods[a.pod].site == site),
                 "transit hand-off")
    sl1, sl2 = sorted(v.pairs[att.pair], key=first)
    fw, fw_b = sorted(att.peers, key=natural)
    fwt, fwt_b = sorted(att_t.peers, key=natural)
    border = fabric.devices[sl1].pod
    by_role = lambda r: sorted(sorted((n for n, d in fabric.devices.items() if d.pod == border and d.role == r),  # noqa
                                      key=natural), key=first)
    bl1, bl2 = by_role("border_leaf")[:2]
    e1, e2 = by_role("edge")[:2]
    isp1, isp2 = by_role("isp_router")[:2]
    # the underlay hops: the leaf's first pod spine, and the super-spine both it and the border switches cable to
    up = lambda n: sorted({(c.b.device if c.a.device == n else c.a.device) for c in fabric.cables  # noqa: E731
                           if n in (c.a.device, c.b.device) and c.a.role == "fabric"
                           and fabric.devices[c.b.device if c.a.device == n else c.a.device].role in
                           ("pod_spine", "super_spine")}, key=natural)
    up_ = lambda n: sorted(up(n), key=first)  # noqa: E731
    spine = up_(leaf)[0]
    ss = _one([s for s in up_(spine) if s in up(sl1) and s in up(bl1)][:1], "shared super-spine")
    pair_leaf = sorted(next(p for p in v.pairs.values() if leaf in p), key=lambda n: n != leaf)
    host_ip = _host_addr(seg.prefix, host_offset)
    gw = _gateway(v, seg.prefix)
    bl_p, bl_ip, e_p, e_ip = _cable_addr(fabric, v, bl1, e1)
    e_ip_p, e_isp_ip, isp_p, isp_ip = _cable_addr(fabric, v, e1, isp1)
    cells = {isp1: (0, 0), isp2: (1, 0), e1: (0, 1), e2: (1, 1),
             fw: (3, 1), fw_b: (4, 1), fwt: (5, 1), fwt_b: (6, 1),
             bl1: (0, 2.3), bl2: (1, 2.3), sl1: (4, 2.3), sl2: (5, 2.3),
             ss: (2.5, 3.4), spine: (2.5, 4.4), pair_leaf[0]: (2, 5.4), pair_leaf[1]: (3, 5.4), host: (2, 6.4)}
    steps = [
        Step("1", f"{host} sends to its gateway", [
            f"{host_ip} in VLAN {vlan} ({seg.prefix}, VRF {seg.vrf}) sends to the anycast gateway {gw} on {leaf}."],
            (host, leaf)),
        Step("2", f"{leaf} routes in VRF {seg.vrf} and takes the default route", [
            f"The default comes from {sl1} and {sl2} as an EVPN type-5 route; they learn it from the {seg.vrf} "
            f"firewall pair over eBGP.",
            f"VXLAN, L3 VNI {vrf.l3_vni}: outer {_vtep(v, leaf)} to {_vtep(v, sl1)} ({sl1})."], (leaf, spine)),
        Step("3", f"{spine} and {ss} forward on the outer header", [
            "The underlay carries the packet: pod spine, then the plane's super-spine, then the service leaf."],
            (spine, ss)),
        Step("4", f"{ss} delivers to {sl1}", [
            f"Still VXLAN, L3 VNI {vrf.l3_vni}, in VRF {seg.vrf}; this cable carries step 8 too."], (ss, sl1)),
        Step("5", f"{sl1} hands the packet to the {seg.vrf} firewall pair", [
            f"Decapsulates, routes in VRF {seg.vrf} on VLAN {att.vlan} ({', '.join(att.prefixes)}) to "
            f"{', '.join(_strip(a) for a in att.peer_addresses)} on {fw} / {fw_b} (AS {att.peer_asn})."],
            (sl1, fw)),
        Step("6", "Firewall policy, then into the transit firewall pair", [
            f"How the packet gets from the {seg.vrf} pair ({fw} / {fw_b}) to the {transit.name} pair "
            f"({fwt} / {fwt_b}) belongs to the firewall layer, not to this fabric."], (fw_b, fwt)),
        Step("7", f"{fwt} sends it back into VRF {transit.name}", [
            f"VLAN {att_t.vlan} ({', '.join(p for p in att_t.prefixes if ':' not in p)}) from "
            f"{', '.join(_strip(a) for a in att_t.peer_addresses if ':' not in a)} (AS {att_t.peer_asn}) to "
            f"{sl1}."], (fwt, sl1)),
        Step("8", f"{sl1} back to {ss}, now in VRF {transit.name}", [
            f"The same cable as step 4, the other way: VXLAN, L3 VNI {transit.l3_vni}, toward the border leaf."],
            (ss, sl1)),
        Step("9", f"{ss} delivers to {bl1}", [
            f"{sl1} routed in VRF {transit.name}: the default there is a type-5 route from {bl1} and {bl2}.",
            f"VXLAN, L3 VNI {transit.l3_vni}: outer {_vtep(v, sl1)} to {_vtep(v, bl1)} ({bl1}), "
            f"through {ss}."], (ss, bl1)),
        Step("10", f"{bl1} routes to {e1}", [
            f"{bl_p} {bl_ip} to {e_p} {e_ip}, a routed /31 in VRF {transit.name}; the border leaves use both "
            f"edges and both links to each."], (bl1, e1)),
        Step("11", f"{e1} sends it to {isp1}", [
            f"{e_ip_p} {e_isp_ip} to {isp1} {isp_p} {isp_ip} (AS {v.asn.get(isp1, '-')}). The edge holds the "
            f"internet default from its ISPs and sends the border leaves only that default."], (e1, isp1)),
    ]
    return Walk(
        title=f"Lab · {site} internet path from {pod}",
        subtitle=f"One packet from a host in VLAN {vlan} (VRF {seg.vrf}) to the internet, on the cables it crosses",
        cells=cells, steps=steps,
        groups=[("internet (ISP routers)", [isp1, isp2], "zone"),
                (f"{border}", [e1, e2, bl1, bl2, sl1, sl2, fw, fw_b, fwt, fwt_b], "zone"),
                ("", [bl1, bl2], "pair"), ("", [sl1, sl2], "pair"), ("", list(pair_leaf), "pair")],
        hosts={host: [host, "lab test host", f"{host_ip} (example)", f"VLAN {vlan} · gw {gw}"]},
        host_cables=[(host, hport, leaf, lport)],
        absent={fw, fw_b, fwt, fwt_b} | ({n for n in cells if n in fabric.devices and n not in lab}
                                         if lab is not None else set()),
        soft=[(fw_b, fwt, "firewall layer")],
        absent_text="not in this lab" if lab is not None else "not in the lab yet",
        footer_notes=([
            "Devices drawn faded with a dashed outline are in the design and not in this lab. The lab has no firewall "
            "units, so steps 5 to 7 cannot carry traffic here.",
            f"The lab host has one cable, to {leaf} {lport}; a production server has a leg to each leaf of the pair.",
            "Return traffic takes the same path in reverse: ISP, edge, border leaf, the transit firewall pair, the "
            f"{seg.vrf} firewall pair, then the leaf."] if lab is not None else [
            "In the lab: steps 10 and 11 ran against FRR ISP routers; route limits and default failover passed on all "
            "four edges (two per DC). The lab has no firewall units yet, so steps 5 to 7 are configured and checked on the "
            "switches but carry no traffic.",
            f"The lab host has one cable, to {leaf} {lport}; a production server has a leg to each leaf of the pair.",
            "Return traffic takes the same path in reverse: ISP, edge, border leaf, the transit firewall pair, the "
            f"{seg.vrf} firewall pair, then the leaf."]))


def dci_walk(fabric: Fabric, v: Views, pod_a: str, vlan_a: int, pod_b: str, vlan_b: int, host_offset: int,
             lab_host: tuple[str, str, str, str], lab: set[str] | None = None) -> Walk:
    """A lab host in pod_a to a host in pod_b in the other DC, same VRF: leaf, pod spine, super-spine, DCI switch,
    DCI circuit, DCI switch, super-spine, pod spine, leaf."""
    host, hport, leaf, lport = lab_host
    first = _first(lab)
    sa, sb = _segment(v, pod_a, vlan_a), _segment(v, pod_b, vlan_b)
    if sa.vrf != sb.vrf:
        raise ValueError("the DCI walk needs both hosts in one VRF")
    vrf = v.vrfs[sa.vrf]
    site_a, site_b = fabric.pods[pod_a].site, fabric.pods[pod_b].site
    neigh = lambda n, roles: sorted({(c.b.device if c.a.device == n else c.a.device) for c in fabric.cables  # noqa
                                     if n in (c.a.device, c.b.device)
                                     and fabric.devices[c.b.device if c.a.device == n else c.a.device].role in roles},
                                    key=natural)
    nb = lambda n, roles: sorted(neigh(n, roles), key=first)  # noqa: E731
    spine_a = nb(leaf, ("pod_spine",))[0]
    dcis_a = sorted(sorted((n for n, d in fabric.devices.items() if d.site == site_a and d.role == "dci"),
                           key=natural), key=first)
    dci_a = dcis_a[0]
    dci_b = _one(nb(dci_a, ("dci",))[:1], "DCI peer")
    dci2_a = dcis_a[1]
    dci2_b = _one(nb(dci2_a, ("dci",))[:1], "DCI peer 2")
    ss_a = _one([s for s in nb(spine_a, ("super_spine",)) if s in neigh(dci_a, ("super_spine",))][:1], "SS A")
    leaves_b = sorted((n for n, d in fabric.devices.items() if d.pod == pod_b and d.role == "leaf"), key=natural)
    if lab is not None and any(n in lab for n in leaves_b):
        leaf_b = next(n for n in leaves_b if n in lab)
    else:
        leaf_b = leaves_b[2] if len(leaves_b) > 2 else leaves_b[0]
    spine_b = nb(leaf_b, ("pod_spine",))[0]
    ss_b = _one([s for s in nb(spine_b, ("super_spine",)) if s in neigh(dci_b, ("super_spine",))][:1], "SS B")
    host_ip = _host_addr(sa.prefix, host_offset)
    dst_ip = _host_addr(sb.prefix, host_offset)
    pa, ipa, pb, ipb = _cable_addr(fabric, v, dci_a, dci_b)
    n_circ = len([c for c in fabric.cables if {c.a.device, c.b.device} == {dci_a, dci_b}])
    cells = {host: (0, 4.4), leaf: (0, 3.3), spine_a: (0, 2.2), ss_a: (0, 1.1), dci_a: (1.2, 0),
             dci_b: (2.8, 0), ss_b: (4, 1.1), spine_b: (4, 2.2), leaf_b: (4, 3.3)}
    steps = [
        Step("1", f"{host} sends to its gateway", [
            f"{host_ip} in VLAN {vlan_a} ({sa.prefix}) to {dst_ip} in {pod_b} ({sb.prefix}), both VRF {sa.vrf}."],
            (host, leaf)),
        Step("2", f"{leaf} routes in VRF {sa.vrf}", [
            f"{sb.prefix} is a type-5 route whose next hop is a {site_a} DCI switch: the DCI switches re-advertise "
            f"the other DC's routes with their own VTEP.",
            f"VXLAN, L3 VNI {vrf.l3_vni}: outer {_vtep(v, leaf)} to {_vtep(v, dci_a)} ({dci_a})."], (leaf, spine_a)),
        Step("3", f"{spine_a} and {ss_a} forward on the outer header", [
            "Pod spine, then the plane's super-spine, which cables directly to the DCI switches."], (spine_a, ss_a)),
        Step("4", f"{ss_a} delivers to {dci_a}", [f"{dci_a} decapsulates and routes in VRF {sa.vrf}."], (ss_a, dci_a)),
        Step("5", f"{dci_a} sends it across the DCI", [
            f"VXLAN again, L3 VNI {vrf.l3_vni}: outer {_vtep(v, dci_a)} to {_vtep(v, dci_b)} ({dci_b}).",
            f"{n_circ} circuits between the two, e.g. {pa} {ipa} to {pb} {ipb}; the only underlay routes on them are "
            f"the two DCI switches' loopbacks."], (dci_a, dci_b)),
        Step("6", f"{dci_b} routes in VRF {sa.vrf} into {site_b}", [
            f"Decapsulates, then VXLAN, L3 VNI {vrf.l3_vni}: outer {_vtep(v, dci_b)} to a {pod_b} leaf, here "
            f"{_vtep(v, leaf_b)} ({leaf_b})."], (dci_b, ss_b)),
        Step("7", f"{ss_b} and {spine_b} carry it to {leaf_b}", [
            f"{leaf_b} decapsulates and routes into VLAN {vlan_b}; if the host sits on another leaf of the pod, "
            f"one more routed hop inside the pod follows."], [(ss_b, spine_b), (spine_b, leaf_b)]),
    ]
    pair_a = next(p for p in v.pairs.values() if leaf in p)
    return Walk(
        title=f"Lab · {site_a} to {site_b} path",
        subtitle=f"One packet from {pod_a} to {pod_b}, VRF {sa.vrf}, routed through the DCI gateways",
        cells=cells, steps=steps,
        groups=[(site_a, [host, leaf, spine_a, ss_a, dci_a], "zone"), (site_b, [dci_b, ss_b, spine_b, leaf_b], "zone")],
        hosts={host: [host, "lab test host", f"{host_ip} (example)", f"VLAN {vlan_a}"]},
        host_cables=[(host, hport, leaf, lport)],
        absent={n for n in cells if n in fabric.devices and n not in lab} if lab is not None else set(),
        footer_notes=([
            f"Only {pair_a[0]}'s side of the leaf pair is drawn; {pair_a[1]} works the same way."] if lab is not None
        else [
            f"In the lab this path passed: the next hop, the DCI ASN and the route target as described. All lab flows "
            f"went through {dci2_a} and {dci2_b} (VTEPs {_vtep(v, dci2_a)} / {_vtep(v, dci2_b)}); the {dci_a} path "
            f"drawn here is the same design. Whether flows should spread across both DCI switches is still open.",
            f"Only {pair_a[0]}'s side of the leaf pair is drawn; {pair_a[1]} works the same way."]))


# ---------------------------------------------------------------- the walks of the fabric (servers are examples)

FOOTER = ("Generated from Infrahub: devices, cables, VRFs, segments, VNIs and IP addresses as stored there. The servers "
          "and their cables are examples inside the real subnets: servers are not in Infrahub.")


def _neigh(fabric: Fabric, n: str, roles) -> list[str]:
    return sorted({(c.b.device if c.a.device == n else c.a.device) for c in fabric.cables if n in (c.a.device, c.b.device)
                   and fabric.devices[c.b.device if c.a.device == n else c.a.device].role in roles}, key=natural)


def _pairs_of_pod(v: Views, fabric: Fabric, pod: str) -> list[tuple[str, ...]]:
    return [tuple(sorted(ms, key=natural)) for _p, ms in sorted(v.pairs.items(), key=lambda kv: natural(kv[0]))
            if ms and all(fabric.devices[m].pod == pod and fabric.devices[m].role == "leaf" for m in ms)]


def _server_port(v: Views) -> str:
    return list(v.design["leaf_server_ports"])[0]


def same_vlan_walk(fabric: Fabric, v: Views, pod: str, vlan: int, off_a: int = 20, off_b: int = 30) -> Walk:
    """(a) a server on the first leaf pair to a server on the second pair, one VLAN: bridged on L2 VNI."""
    seg = _segment(v, pod, vlan)
    vrf = v.vrfs[seg.vrf]
    (l1, l2), (l3, l4) = _pairs_of_pod(v, fabric, pod)[:2]
    spines = _neigh(fabric, l1, ("pod_spine",))
    sp = spines[0]
    ha, hb = "H1", "H2"
    ip_a, ip_b = _host_addr(seg.prefix, off_a), _host_addr(seg.prefix, off_b)
    pair_b = next(k for k, m in v.pairs.items() if l3 in m)
    port = _server_port(v)
    cells = {s_: (1 + i, 0) for i, s_ in enumerate(spines)}
    cells.update({l1: (0.5, 1.5), l2: (1.5, 1.5), l3: (3.5, 1.5), l4: (4.5, 1.5), ha: (1, 2.8), hb: (4, 2.8)})
    steps = [
        Step("1", f"{ha} sends to {hb}'s MAC", [
            f"{ip_a} to {ip_b}, both in VLAN {vlan} ({seg.prefix}, VRF {seg.vrf}): one subnet, so the frame is bridged. "
            f"No routing, the TTL does not change.",
            f"{ha} already knows {hb}'s MAC from ARP. It hashes the frame onto one member of its bond, here to {l1}."],
            (ha, l1)),
        Step("2", f"{l1} looks up the destination MAC in VLAN {vlan}", [
            f"It has a type-2 MAC route for {hb} from {l3} and {l4}, both naming {hb}'s Ethernet segment "
            f"({pair_b}). The type-1 routes of that segment let {l1} load-share across both leaves."]),
        Step("3", f"{l1} encapsulates with L2 VNI {seg.l2_vni}", [
            f"Outer source {_vtep(v, l1)} ({l1}'s VTEP), outer destination {_vtep(v, l3)} ({l3}'s VTEP), UDP 4789."],
            (l1, sp)),
        Step("4", f"{sp} forwards on the underlay", [
            f"{l1} hashes the outer packet onto one of its {len(spines)} uplinks. The pod spine forwards on the "
            f"underlay /32 of {_vtep(v, l3)}."], (sp, l3)),
        Step("5", f"{l3} decapsulates and bridges", [
            f"VNI {seg.l2_vni} maps to VLAN {vlan}; {l3} sends the frame out the port-channel to {hb}."], (l3, hb)),
    ]
    return Walk(
        title=f"{pod} · Same VLAN, two leaf pairs",
        subtitle=f"One frame from {ha} to {hb}, both in VLAN {vlan} (VRF {seg.vrf}): bridged on L2 VNI {seg.l2_vni}",
        cells=cells, steps=steps, groups=[("", [l1, l2], "pair"), ("", [l3, l4], "pair")],
        hosts={ha: [ha, "server (example)", f"{ip_a} (example)", f"VLAN {vlan}"],
               hb: [hb, "server (example)", f"{ip_b} (example)", f"VLAN {vlan}"]},
        host_cables=[(ha, "eth1", l1, port), (ha, "eth2", l2, port), (hb, "eth1", l3, port), (hb, "eth2", l4, port)],
        footer=FOOTER, host_label="server (example)",
        footer_notes=[f"The return path is the same with the roles swapped, and may use {l4} instead of {l3}. If {hb} were "
                      f"on {l2}, the partner of {l1}, the frame would still cross a spine: the pair has no peer link."])


def two_pods_walk(fabric: Fabric, v: Views, pod_a: str, vlan_a: int, pod_b: str, vlan_b: int, off: int = 20) -> Walk:
    """(b) a server in pod_a to a server in pod_b, one VRF, two VLANs: routed, the remote leaf routes a second time."""
    sa, sb = _segment(v, pod_a, vlan_a), _segment(v, pod_b, vlan_b)
    if sa.vrf != sb.vrf or vlan_a == vlan_b:
        raise ValueError("walk b needs one VRF and two different VLANs")
    vrf = v.vrfs[sa.vrf]
    (a1, a2), _x = _pairs_of_pod(v, fabric, pod_a)[:2]
    (b1, b2), (b3, b4) = _pairs_of_pod(v, fabric, pod_b)[:2]
    sp_a = _neigh(fabric, a1, ("pod_spine",))[0]
    ss = _neigh(fabric, sp_a, ("super_spine",))[0]
    sp_b = next(s_ for s_ in _neigh(fabric, b1, ("pod_spine",)) if ss in _neigh(fabric, s_, ("super_spine",)))
    ha, hb = "H1", "H3"
    ip_a, ip_b = _host_addr(sa.prefix, off), _host_addr(sb.prefix, off)
    gw = _gateway(v, sa.prefix)
    port = _server_port(v)
    cells = {ss: (2.5, 0), sp_a: (1, 1.4), sp_b: (4, 1.4), a1: (0, 2.8), a2: (1, 2.8), b1: (3, 2.8), b3: (4, 2.8),
             b4: (5, 2.8), ha: (0.5, 4.1), hb: (4.5, 4.1)}
    steps = [
        Step("1", f"{ha} sends to its gateway", [
            f"{ip_a} in VLAN {vlan_a} ({sa.prefix}) to {ip_b} in VLAN {vlan_b} of {pod_b} ({sb.prefix}), both VRF "
            f"{sa.vrf}. The destination MAC is the anycast gateway {gw} on {a1}."], (ha, a1)),
        Step("2", f"{a1} routes in VRF {sa.vrf}", [
            f"It has no host route for {ip_b}, because type-2 routes stop at the pod boundary. The longest match is the "
            f"type-5 route {sb.prefix}, which every {pod_b} leaf advertises. It picks one of up to four next hops, here "
            f"{b1}."]),
        Step("3", f"{a1} encapsulates with L3 VNI {vrf.l3_vni}", [
            f"Outer source {_vtep(v, a1)}, outer destination {_vtep(v, b1)} ({b1}). The inner destination MAC is "
            f"{b1}'s router MAC, taken from the route."], (a1, sp_a)),
        Step("4", f"The underlay carries it", [
            f"{pod_a} spine {sp_a}, then the plane's super-spine {ss}, then the {pod_b} spine {sp_b} of the same plane, "
            f"then {b1}."], [(sp_a, ss), (ss, sp_b), (sp_b, b1)]),
        Step("5", f"{b1} decapsulates and routes again in VRF {sa.vrf}", [
            f"Inside its own pod it does have the host route {ip_b}/32, from the type-2 MAC-IP route of {b3} and {b4}."]),
        Step("6", f"{b1} encapsulates again", [
            f"VNI {vrf.l3_vni}, outer {_vtep(v, b1)} to {_vtep(v, b3)} ({b3}), through a {pod_b} spine."],
            [(b1, sp_b), (sp_b, b3)]),
        Step("7", f"{b3} routes into VLAN {vlan_b}", [f"{b3} decapsulates and sends the packet to {hb}."], (b3, hb)),
    ]
    return Walk(
        title=f"{pod_a} to {pod_b} · Different VLANs, same VRF",
        subtitle=f"One packet from {ha} (VLAN {vlan_a}, {pod_a}) to {hb} (VLAN {vlan_b}, {pod_b}), VRF {sa.vrf}: routed "
                 f"on L3 VNI {vrf.l3_vni}",
        cells=cells, steps=steps, groups=[("", [a1, a2], "pair"), ("", [b3, b4], "pair")],
        hosts={ha: [ha, "server (example)", f"{ip_a} (example)", f"VLAN {vlan_a}"],
               hb: [hb, "server (example)", f"{ip_b} (example)", f"VLAN {vlan_b}"]},
        host_cables=[(ha, "eth1", a1, port), (ha, "eth2", a2, port), (hb, "eth1", b3, port), (hb, "eth2", b4, port)],
        footer=FOOTER, host_label="server (example)",
        footer_notes=[f"{ha} sends with TTL 64. {hb} receives it with TTL 62 when the first remote leaf is {hb}'s own leaf, "
                      f"and with 61 when a second leaf routes it, as here. The extra hop costs one more spine crossing "
                      f"inside {pod_b}; in return no leaf carries the host routes of the other pods.",
                      f"Within one pod the case is simpler: {a1} has the /32 of a host on another leaf and sends it there "
                      f"directly with VNI {vrf.l3_vni}."])


def bum_walk(fabric: Fabric, v: Views, pod: str, vlan: int) -> Walk:
    """(e) an ARP broadcast from a server: ingress replication, one unicast copy from the first leaf to every other
    VTEP of the segment."""
    from diagrams.views import _carriers
    seg = _segment(v, pod, vlan)
    pairs = _pairs_of_pod(v, fabric, pod)
    l1, l2 = pairs[0]
    leaves = [m for ms in _carriers(fabric, v, pod).values() for m in ms]
    spines = _neigh(fabric, l1, ("pod_spine",))
    others = [m for m in leaves if m != l1]
    ha = "H1"
    port = _server_port(v)
    cells = {s_: (1.0 + 1.6 * i - 0.3, 0) for i, s_ in enumerate(spines)}
    cells.update({m: (0.8 * i, 1.6) for i, m in enumerate(leaves)})
    cells[ha] = (0.4, 2.9)
    copy_via = [(spines[i % len(spines)], m) for i, m in enumerate(others)]
    steps = [
        Step("1", f"{ha} sends an ARP broadcast", [
            f"In VLAN {vlan} ({seg.prefix}, VRF {seg.vrf}); it hashes the frame onto one member of its bond, here {l1}."],
            (ha, l1)),
        Step("2", f"{l1} builds its flood list from type-3 routes", [
            f"Type-3 (inclusive multicast) routes for VNI {seg.l2_vni} stay in the pod, so the list holds the other "
            f"{len(others)} leaves of {pod} and nothing else."]),
        Step("3", f"{l1} sends one unicast copy to each of them", [
            f"Each copy is a unicast VXLAN packet, VNI {seg.l2_vni}, from {_vtep(v, l1)} to the VTEP of one leaf: " +
            ", ".join(_vtep(v, m) for m in others) + ". The copies are hashed onto the uplinks."],
            [(l1, s_) for s_ in spines]),
        Step("4", "The spines forward each copy on the underlay", [
            "There is no multicast in the underlay: every copy is plain unicast routed on the outer header."],
            copy_via),
        Step("5", f"Only one leaf of the pair sends to {ha}", [
            f"Of {l1} and {l2}, only the designated forwarder for VLAN {vlan}, elected with type-4 routes, sends flooded "
            f"traffic to the server. The copy that arrives from the partner is not sent back onto the same segment."],
            (l2, ha)),
        Step("6", "Nothing leaves the pod", [
            "No copies go to other pods, the border pod or the other DC. A stretched VNI floods to the leaves of its "
            "spanned pods only."]),
    ]
    return Walk(
        title=f"{pod} · Broadcast, unknown unicast and multicast",
        subtitle=f"One ARP broadcast in VLAN {vlan} (L2 VNI {seg.l2_vni}): ingress replication, a copy to each of the "
                 f"{len(others)} other VTEPs of the pod",
        cells=cells, steps=steps, groups=[("", list(p), "pair") for p in pairs],
        hosts={ha: [ha, "server (example)", f"VLAN {vlan}"]},
        host_cables=[(ha, "eth1", l1, port), (ha, "eth2", l2, port)],
        footer=FOOTER, host_label="server (example)",
        footer_notes=[f"A server pod floods to every other leaf of the pod; the copies are drawn on one spine each, the "
                      f"fabric hashes them over all {len(spines)}."])


def build_fabric_walks(fabric: Fabric, v: Views, pod: str | None = None) -> dict:
    """{name: (svg, walk)}: walks a, b and e on the first server pods of the first DC (empty when the reply has no two server
    pods with two leaf pairs and a shared tenant VRF)."""
    from diagrams.views import pod_segments
    server = sorted((p for p in fabric.pods if fabric.pods[p].pod_class != "border"),
                    key=lambda p: (fabric.pods[p].site or "", fabric.pods[p].index or 0, p))
    server = [p for p in server if len(_pairs_of_pod(v, fabric, p)) >= 2 and pod_segments(v, p)]
    if len(server) < 2:
        return {}
    a, b = [p for p in server if fabric.pods[p].site == fabric.pods[server[0]].site][:2]
    if pod is not None and pod not in (a, b):
        return {}
    tenant = [x for x in sorted(v.vrfs.values(), key=lambda x: x.name) if x.role == "tenant"]
    vrf = next(x.name for x in tenant if x.name == "PROD") if any(x.name == "PROD" for x in tenant) else tenant[0].name
    own = lambda p: sorted(s.vlan for s in pod_segments(v, p) if s.vrf == vrf and not s.stretched)  # noqa: E731
    va = own(a)[0]
    vb = next(x for x in own(b) if x != va)
    out = {f"a-same-vlan-{a}": same_vlan_walk(fabric, v, a, va),
           f"b-two-pods-{a}-{b}": two_pods_walk(fabric, v, a, va, b, vb),
           f"e-bum-{a}": bum_walk(fabric, v, a, va)}
    return {k: (render(fabric, v, w), w) for k, w in out.items()}
