"""Pages drawn with diagrams.draw from the parsed fabric and views: the same data, queries and checks as the DOT views,
laid out on a fixed grid instead of by Graphviz."""
from __future__ import annotations

import re
from collections import defaultdict

from diagrams import draw as D
from diagrams.model import Fabric
from diagrams.views import (LOOPBACK0, VTEP_LOOPBACK, Views, _is_fw, _pod_site, bgp_speakers, fabric_cables,
                            service_cables)

MGMT_PORT = "Management1"
TIER_GAP = 230          # vertical room between two tiers: where the cables run
BAND_PAD = 34           # band padding around the blocks (room for the band label and the tiles)
H_GAP = 26              # minimum gap between blocks in a row
MARGIN = 32


def plural(word: str) -> str:
    return word[:-1] + "ves" if word.endswith("leaf") else word + "s"


def natural(s: str):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s)]


def _box_w(name: str, lines: list[str], ntop: int, nbottom: int) -> float:
    t = max([D.text_w(name, 12)] + [D.text_w(x, 9.5) for x in lines[1:]]) + 28
    return max(t, max(ntop, nbottom) * D.TILE_W + 16, 120)


def _tiers(cables) -> dict[str, int]:
    """Tier of each device: 0 for devices that are only ever the A end (the lower tier of a fabric cable), else one
    above the highest device that cables up to it."""
    up = defaultdict(set)
    names = set()
    for c in cables:
        up[c.a.device].add(c.b.device)
        names |= {c.a.device, c.b.device}
    tier = {n: 0 for n in names}
    for _ in range(len(names)):
        changed = False
        for a, bs in up.items():
            for b in bs:
                if tier[b] < tier[a] + 1:
                    tier[b] = tier[a] + 1
                    changed = True
        if not changed:
            break
    return tier


def _spread(order: list[str], widths: dict, x0: float, span: float) -> dict[str, float]:
    """Left x of each block: equal centre spacing across `span`."""
    n = len(order)
    step = span / n
    return {name: x0 + step * i + (step - widths[name]) / 2 for i, name in enumerate(order)}


def _settle(order: list[str], want: dict, widths: dict, x0: float) -> dict[str, float]:
    """Left x of each block as close to its wanted centre as the row allows, keeping order and the minimum gap."""
    xs, edge = {}, x0
    for n in order:
        x = max(want[n] - widths[n] / 2, edge)
        xs[n] = x
        edge = x + widths[n] + H_GAP
    return xs


def cable_speed(v: Views, c) -> int | None:
    """Speed of a cable from the port maps of its two ends; ends that disagree fail the page. An end without a port
    map (a firewall or ISP stand-in) takes the other end's speed."""
    a, b = v.speed.get((c.a.device, c.a.interface)), v.speed.get((c.b.device, c.b.interface))
    if a is not None and b is not None and a != b:
        raise ValueError(f"{c.name}: port speeds differ, {a} and {b} Gb/s")
    return a if a is not None else b


def speed_legend(v: Views, fabric: Fabric, cables, devices) -> tuple[list[tuple[str, str]], str]:
    """Legend rows for the speeds on the page, and a note naming the models whose port map is not verified."""
    speeds = sorted({cable_speed(v, c) for c in cables}, key=lambda g: (g is None, -(g or 0)))
    rows = [(f"speed:{g}", f"{g}G cable" if g else "cable, speed not in Infrahub") for g in speeds]
    unverified = sorted({n for n in devices if v.port_map_verified.get(n) is False})
    models = defaultdict(set)
    for n in unverified:
        models[v.model.get(n, "-")].add((fabric.devices[n].role or "-").replace("_", " "))
    note = ("Not yet verified on the switch: the port map, and so the speeds, of " +
            "; ".join(f"{m} ({', '.join(sorted(r))})" for m, r in sorted(models.items())) + "." if unverified else "")
    return rows, note


def cable_rows(v: Views, fabric: Fabric, cables, devices) -> tuple[list[tuple[str, str]], str]:
    """Legend rows for the cables of a page, drawn as the lines are: grey rows by speed when every cable is plain
    fabric; else one row per (cable kind, speed) in the kind's colour and the speed's weight."""
    rows, note = speed_legend(v, fabric, cables, devices)
    kind = lambda c: D.cable_role(c.a.role, c.b.role)  # noqa: E731
    kinds = {kind(c) for c in cables}
    if kinds <= {"fabric"}:
        return rows, note
    out = []
    for role in D.CABLE_FILL:
        if role not in kinds:
            continue
        for g in sorted({cable_speed(v, c) for c in cables if kind(c) == role}, key=lambda g: (g is None, -(g or 0))):
            out.append((f"speed:{g or ''}:{role}", f"{g}G {D.CABLE_LABEL[role]}" if g else
                        f"{D.CABLE_LABEL[role]}, speed not in Infrahub"))
    return out, note


def addr_lines(v: Views, n: str, mgmt: bool = True) -> list[str]:
    """Loopback0, VTEP and management address lines for a block; a host /32 is printed without its length."""
    strip = lambda a: a[:-3] if a.endswith("/32") else a  # noqa: E731
    out = []
    if v.addr(n, LOOPBACK0):
        out.append("Lo0 " + ", ".join(strip(a) for a in v.addr(n, LOOPBACK0)))
    if v.addr(n, VTEP_LOOPBACK):
        out.append("VTEP " + ", ".join(strip(a) for a in v.addr(n, VTEP_LOOPBACK)))
    if mgmt and v.addr(n, MGMT_PORT):
        out.append("Mgmt " + ", ".join(v.addr(n, MGMT_PORT)))
    return out


# ---------------------------------------------------------------- underlay of one pod

def underlay_pod(fabric: Fabric, v: Views, pod: str) -> str:
    """The pod's eBGP underlay page (drawn by diagrams.svgviews.tiered, shared with the overlay, edge and DCI pages)."""
    from diagrams import svgviews
    return svgviews.underlay_pod(fabric, v, pod)


# ---------------------------------------------------------------- services: firewalls and DMZ of one DC

def note_block(x: float, y: float, title: str, lines: list) -> tuple[list[str], float, float]:
    """A white note on the drawing: a bold title and lines; a line given as a tuple is set in aligned columns.
    Returns (svg, width, height)."""
    cols = [ln for ln in lines if isinstance(ln, tuple)]
    cw = [max(D.text_w(r[i], 9.5) for r in cols if len(r) > i) + 12 for i in range(max((len(r) for r in cols),
                                                                                      default=0))]
    widths = [sum(cw[:len(ln)]) if isinstance(ln, tuple) else D.text_w(ln, 9.5) for ln in lines]
    w = max([D.text_w(title, 10.5)] + widths) + 26
    h = 26 + 14 * len(lines)
    out = [f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="4" fill="#ffffff" stroke="{D.RULE}"/>',
           f'<text x="{x + 12:.1f}" y="{y + 17:.1f}" font-size="10.5" font-weight="700" fill="{D.INK}">'
           f'{D.esc(title)}</text>']
    for i, ln in enumerate(lines):
        cells = ln if isinstance(ln, tuple) else (ln,)
        cx = x + 12
        for j, t in enumerate(cells):
            out.append(f'<text x="{cx:.1f}" y="{y + 33 + i * 14:.1f}" font-size="9.5" fill="{D.INK}">'
                       f'{D.esc(t)}</text>')
            cx += cw[j] if isinstance(ln, tuple) else 0
    return out, w, h


def services_firewalls(fabric: Fabric, v: Views, site: str) -> str:
    cables = [c for c in service_cables(fabric, site) if _is_fw(fabric, c)]
    if not cables:
        raise ValueError(f"{site}: no firewall cables")
    atts = sorted((a for a in v.attachments if _pod_site(fabric, a.pod) == site), key=lambda a: natural(a.peers[0]))
    l2s = sorted((x for x in v.l2vlans if _pod_site(fabric, x.pod) == site), key=lambda x: x.vlan or 0)
    is_fw = lambda n: fabric.devices[n].role == "firewall"  # noqa: E731
    fws = sorted({e.device for c in cables for e in (c.a, c.b) if is_fw(e.device)}, key=natural)
    ends = [((c.a, c.b) if is_fw(c.a.device) else (c.b, c.a)) for c in cables]      # (firewall end, switch end)
    reach = defaultdict(set)
    for f, s_ in ends:
        reach[s_.device].add(f.device)
    upper = sorted((s_ for s_, fs in reach.items() if fs == set(fws)), key=natural)   # reach every firewall
    lower = sorted((s_ for s_ in reach if s_ not in upper), key=natural)              # reach some: drawn below
    pair_of = {m: p for p, ms in v.pairs.items() for m in ms}
    speakers = bgp_speakers(fabric, v)

    # firewall pairs: the peers of one VRF hand-off, else a firewall alone; the hand-off is written on each unit
    fw_pairs: list[tuple[str, ...]] = []
    seen: set = set()
    for a in atts:
        ps = tuple(sorted(a.peers, key=natural))
        if not seen & set(ps):
            fw_pairs.append(ps)
            seen |= set(ps)
    fw_pairs += [(f,) for f in fws if f not in seen]
    fw_pairs.sort(key=lambda ps: natural(ps[0]))
    vrf_link = defaultdict(list)
    for a in atts:
        vrf = v.vrfs.get(a.vrf)
        for f in a.peers:
            vrf_link[f] += [f"VRF {a.vrf} · L3 VNI {vrf.l3_vni if vrf else '-'}",
                           f"VLAN {a.vlan} · " + ", ".join(p for p in a.prefixes if ":" not in p),
                           *(f"FW {ad}" for ad in a.peer_addresses)]
    fw_lines = {f: [f, f"AS {v.asn.get(f, '-')}"] + vrf_link[f] for f in fws}

    def sw_lines(n):
        asn = f"AS {v.asn.get(n, '-')}" if n in speakers else "layer 2 only, no BGP"
        return [n, asn] + addr_lines(v, n)

    up_ports = {f: sorted((fe.interface for fe, se in ends if fe.device == f and se.device in upper), key=natural)
                for f in fws}
    dn_ports = {f: sorted((fe.interface for fe, se in ends if fe.device == f and se.device in lower), key=natural)
                for f in fws}
    fw_w = {f: max(_box_w(f, fw_lines[f], len(up_ports[f]), len(dn_ports[f])), 150) for f in fws}
    fw_h = D.box_h(max(len(x) for x in fw_lines.values()))
    x = MARGIN + D.GUTTER
    fw_x, pair_box = {}, {}
    for ps in fw_pairs:
        inner = sum(fw_w[f] for f in ps) + H_GAP * (len(ps) - 1)
        fx = x + 18
        for f in ps:
            fw_x[f] = fx
            fx += fw_w[f] + H_GAP
        pair_box[ps] = (x, inner + 36)
        x += inner + 36 + 30
    row_end = x - 30

    up_h = D.box_h(max(len(sw_lines(n)) for n in upper))
    y_up = 110 + BAND_PAD + 16
    y_fw = y_up + up_h + 2 * BAND_PAD + 16 + TIER_GAP
    y_dn = y_fw + fw_h + 2 * BAND_PAD + 16 + 130
    centre_fw = {f: fw_x[f] + fw_w[f] / 2 for f in fws}

    boxes: dict[str, D.Box] = {}
    sw_w = {s_: _box_w(s_, sw_lines(s_), 0, len(reach[s_])) for s_ in upper}
    gap_up = 140
    row_w = sum(sw_w.values()) + gap_up * (len(upper) - 1)
    sx = MARGIN + D.GUTTER + max(0, (row_end - MARGIN - D.GUTTER - row_w) / 2)
    for s_ in upper:
        b = D.Box(s_, sx, y_up, sw_w[s_], D.role_fill(fabric.devices[s_].role), sw_lines(s_), h=up_h)
        b.bottom = [se.interface for fe, se in sorted(((fe, se) for fe, se in ends if se.device == s_),
                                                      key=lambda e: (centre_fw[e[0].device], natural(e[1].interface)))]
        boxes[s_] = b
        sx += sw_w[s_] + gap_up
    for f in fws:
        b = D.Box(f, fw_x[f], y_fw, fw_w[f], D.role_fill("firewall"), fw_lines[f], h=fw_h)
        b.top = up_ports[f]
        boxes[f] = b
    # the switches below sit under the firewalls they cable to
    lw = {s_: max(_box_w(s_, sw_lines(s_), len(reach[s_]), 0), 160) for s_ in lower}
    lx = {}
    groups = defaultdict(list)
    for s_ in lower:
        fs = sorted(reach[s_], key=natural)
        groups[tuple(fs)].append(s_)
    for fs, ms in groups.items():
        c = sum(centre_fw[f] for f in fs) / len(fs)
        gw = sum(lw[m] for m in ms) + H_GAP * (len(ms) - 1)
        gx = c - gw / 2
        for m in ms:
            lx[m] = gx + lw[m] / 2
            gx += lw[m] + H_GAP
    xs = _settle(sorted(lower, key=lambda s_: lx[s_]), lx, lw, MARGIN + D.GUTTER)
    dn_h = D.box_h(max((len(sw_lines(n)) for n in lower), default=1))
    for s_ in lower:
        b = D.Box(s_, xs[s_], y_dn, lw[s_], D.role_fill(fabric.devices[s_].role), sw_lines(s_), h=dn_h)
        b.top = [se.interface for fe, se in sorted(((fe, se) for fe, se in ends if se.device == s_),
                                                   key=lambda e: (centre_fw[e[0].device], natural(e[1].interface)))]
        boxes[s_] = b
    for f in fws:
        boxes[f].bottom = sorted(dn_ports[f], key=lambda i: next(xs[se.device] for fe, se in ends
                                                                  if fe.device == f and fe.interface == i))

    right = max([b.x + b.w for b in boxes.values()] + [row_end]) + 40
    body: list[str] = []

    def outline(members, colour, fill="none"):
        x0 = min(boxes[m].x for m in members) - 14
        x1 = max(boxes[m].x + boxes[m].w for m in members) + 14
        y0 = min(boxes[m].y - (D.TILE_H / 2 + 8 if boxes[m].top else 10) for m in members)
        y1 = max(boxes[m].y + boxes[m].h + (D.TILE_H / 2 + 8 if boxes[m].bottom else 10) for m in members)
        dash = ' stroke-dasharray="7 5"' if fill == "none" else ""
        body.append(f'<rect x="{x0:.1f}" y="{y0:.1f}" width="{x1 - x0:.1f}" height="{y1 - y0:.1f}" rx="6" '
                    f'fill="{fill}" stroke="{colour}" stroke-width="{2 if fill == "none" else 0}"{dash}/>')
        return x0, y0, x1, y1

    def one_segment(members):
        return len(members) > 1 and pair_of.get(members[0]) and all(pair_of.get(m) == pair_of[members[0]]
                                                                     for m in members)

    def tier_band(y, h, lines, members, x0=MARGIN):
        body.extend(D.band(x0, y - BAND_PAD - 16, right - x0, h + 2 * BAND_PAD + 16, lines,
                           fill=D.band_fill([fabric.devices[m].role for m in members])))

    if upper:
        tier_band(y_up, up_h, [fabric.devices[upper[0]].pod or "-", "service leaves",
                               *([f"pair {pair_of[upper[0]]}"] if one_segment(upper) else [])], upper)
        if one_segment(upper):
            outline(upper, D.PAIR)
    tier_band(y_fw, fw_h, [fabric.devices[fws[0]].pod or "-", "firewalls", "a pair per VRF"], fws)
    for ps in fw_pairs:
        outline(list(ps), D.RULE, fill=D.PANEL)
    if lower:
        role = fabric.devices[lower[0]].role
        by_pair = defaultdict(list)
        for s_ in lower:
            by_pair[pair_of.get(s_, s_)].append(s_)
        notes = []                          # the layer 2 VLANs of a pair, as a note to its left
        for pr, ms in sorted(by_pair.items()):
            grp = defaultdict(list)
            for x2 in l2s:
                if x2.pair == pr:
                    grp[x2.gateways].append(x2)
            for gws, xs2 in sorted(grp.items()):
                lines = [" · ".join([f"VLAN {x2.vlan}", *x2.prefixes]) for x2 in xs2]
                gw = sorted({a.split("/")[0].rsplit(".", 1)[-1] for x2 in xs2 for a in x2.gateway_addresses
                             if ":" not in a})
                gw6 = sorted({a.split("/")[0].rsplit(":", 1)[-1] for x2 in xs2 for a in x2.gateway_addresses
                              if ":" in a})
                lines.append(f"gateway: host .{', .'.join(gw)}" + (f" and ::{', ::'.join(gw6)}" if gw6 else "") +
                             " of each subnet, on " + " / ".join(gws))
                notes.append((ms, f"{len(xs2)} layer 2 VLANs on {pr}", lines))
        note_h = max((note_block(0, 0, t_, ls)[2] for _m, t_, ls in notes), default=0)
        band_inner = max(dn_h, note_h - 40)
        y_box = y_dn + (band_inner - dn_h) / 2
        for s_ in lower:
            boxes[s_].y = y_box
        tier_band(y_dn, band_inner, [fabric.devices[lower[0]].pod or "-",
                                     ("DMZ" if role == "dmz" else (role or "-").replace("_", " ")) + " switches"], lower)
        for pr, ms in sorted(by_pair.items()):
            if one_segment(ms):
                outline(ms, D.PAIR)
        for ms, title_, lines in notes:
            ox0 = min(boxes[m].x for m in ms) - 14
            nb, nw, nh = note_block(0, 0, title_, lines)
            nx, ny = ox0 - 60 - nw, y_dn - 8 + band_inner / 2 - nh / 2
            nb, nw, nh = note_block(nx, ny, title_, lines)
            body += nb
            body.append(f'<line x1="{nx + nw:.1f}" y1="{ny + nh / 2:.1f}" x2="{ox0:.1f}" y2="{ny + nh / 2:.1f}" '
                        f'stroke="{D.MUTED}" stroke-width="1" stroke-dasharray="3 3"/>')
        dn_h = band_inner
    spd = {}
    for c in cables:
        spd[(c.a.device, c.a.interface)] = spd[(c.b.device, c.b.interface)] = cable_speed(v, c)
    for fe, se in sorted(ends, key=lambda e: (natural(e[0].device), natural(e[0].interface))):
        body.append(D.cable_g("cable", f"{fe.device}|{fe.interface}|{se.device}|{se.interface}",
                            boxes[fe.device].port(fe.interface), boxes[se.device].port(se.interface),
                            colour=D.cable_colour(D.cable_role(fe.role, se.role)),
                            width=D.speed_width(spd[(fe.device, fe.interface)])))
    for n in sorted(boxes, key=natural):
        body += boxes[n].svg()

    page_w = max(right + MARGIN, 1100)
    sp_rows, sp_note = cable_rows(v, fabric, cables, list(boxes))
    y_key = (y_dn + dn_h if lower else y_fw + fw_h) + BAND_PAD + 40
    key, key_h = D.key_strip(MARGIN, y_key, page_w - 2 * MARGIN, [
        *D.role_items({fabric.devices[n].role for n in boxes}),
        ("port", "port (Ethernet prefix dropped)"), *sp_rows,
        ("pair", "switch pair sharing one Ethernet segment"), ("pairpanel", "firewall pair"),
    ], note=sp_note)
    body += key
    page_h = y_key + key_h + 60
    title = f"{site} · Firewalls and DMZ"
    sub = (f"{len(fws)} firewalls in {len(fw_pairs)} pairs, one VRF hand-off each; {len(upper)} service leaves, "
           f"{len(lower)} DMZ switches, {len(cables)} cables; line weight shows the port speed")
    return D.page(page_w, page_h, title, sub, body,
                  "Generated from Infrahub: devices, cables, VRF attachments, VLANs and IP addresses as stored there.")


# ---------------------------------------------------------------- server connectivity of one pod

def _ranges(nums: list[int]) -> str:
    """1010, 1011, 1012, 1500 -> 1010-1012, 1500"""
    out, run = [], []
    for n in sorted(set(nums)):
        if run and n == run[-1] + 1:
            run.append(n)
            continue
        if run:
            out.append(f"{run[0]}-{run[-1]}" if len(run) > 1 else str(run[0]))
        run = [n]
    if run:
        out.append(f"{run[0]}-{run[-1]}" if len(run) > 1 else str(run[0]))
    return ", ".join(out)


def _port_span(ports: list[str]) -> str:
    """Ethernet1..Ethernet32 -> 1-32 (the names are EOS front-panel ports)"""
    nums = [int(p[len("Ethernet"):]) for p in ports if p.startswith("Ethernet") and p[8:].isdigit()]
    return _ranges(nums) if len(nums) == len(ports) else ", ".join(ports)


def wrap(text: str, width: float, size: float = 9.5) -> list[str]:
    """Split text at ", " or spaces so each line fits the width."""
    out, cur = [], ""
    for word in text.split(" "):
        nxt = (cur + " " + word).strip()
        if cur and D.text_w(nxt, size) > width:
            out.append(cur)
            cur = word
        else:
            cur = nxt
    return out + ([cur] if cur else [])


def servers_pod(fabric: Fabric, v: Views, pod: str) -> str:
    from diagrams.views import pod_segments
    d = v.design
    leaves = sorted((n for n in v.access if fabric.devices.get(n) and fabric.devices[n].pod == pod), key=natural)
    if not leaves:
        raise ValueError(f"{pod}: no server ports in the reply")
    ports_of = {n: sorted((p for p, _d, _m in v.access[n]), key=natural) for n in leaves}
    want = list(d["leaf_server_ports"] or [])
    for n in leaves:
        if ports_of[n] != sorted(want, key=natural):
            raise ValueError(f"{n}: server ports differ from the design's leaf_server_ports")
    pairs = sorted(((p, ms) for p, ms in v.pairs.items() if set(ms) <= set(leaves)), key=lambda x: natural(x[0]))
    paired = {m for _p, ms in pairs for m in ms}
    if paired != set(leaves):
        raise ValueError(f"{pod}: leaves with server ports outside a switch pair: {sorted(set(leaves) - paired)}")
    if d["server_homing"] != "esi_all_active":
        raise ValueError(f"server homing {d['server_homing']!r}: only all-active homing is drawn")
    segs = pod_segments(v, pod)
    vlans = _ranges([s_.vlan for s_ in segs if s_.vlan is not None])
    stretched = sorted(s_.vlan for s_ in segs if s_.stretched)
    speeds = {v.speed.get((n, p)) for n in leaves for p in ports_of[n]}
    speed = speeds.pop() if len(speeds) == 1 else None
    nport = len(want)
    yes = lambda x: "on" if x else "off"  # noqa: E731

    leaf_lines = {n: [n, f"AS {v.asn.get(n, '-')}"] + addr_lines(v, n, mgmt=False) for n in leaves}
    leaf_h = D.box_h(max(len(x) for x in leaf_lines.values()))
    leaf_w = 190
    pair_w = 2 * leaf_w + 60 + 40
    gap = 60
    x0 = MARGIN + D.GUTTER
    y_leaf = 130 + BAND_PAD
    y_srv = y_leaf + leaf_h + 230
    width = x0 + len(pairs) * (pair_w + gap) - gap + 40
    sw = pair_w - 60
    # the text of a server rack: the same for every pair except the rack and any per-port override
    trunk = wrap(f"trunk of {len(segs)} VLANs: {vlans}", sw - 24)
    srv_lines_n = 1 + len(trunk) + (1 if stretched else 0) + 1
    srv_h = 52 + 14 * srv_lines_n
    body: list[str] = []
    body += D.band(MARGIN, y_leaf - BAND_PAD - 16, width - MARGIN, leaf_h + 2 * BAND_PAD + 16,
                   [pod, "leaves", f"{len(pairs)} pairs"], fill=D.band_fill([fabric.devices[n].role for n in leaves]))
    body += D.band(MARGIN, y_srv - 30, width - MARGIN, srv_h + 60, ["servers", "a pattern: servers", "are not in Infrahub"],
                   fill=D.PANEL, dashed=True)
    span = _port_span(ports_of[leaves[0]])
    for k, (pname, ms) in enumerate(pairs):
        px = x0 + k * (pair_w + gap) + 20
        boxes = []
        for i, m in enumerate(ms):
            b = D.Box(m, px + i * (leaf_w + 60), y_leaf, leaf_w, D.role_fill(fabric.devices[m].role), leaf_lines[m], h=leaf_h)
            b.bottom = [f"Ethernet{span}"]
            boxes.append(b)
        ox0, ox1 = boxes[0].x - 12, boxes[-1].x + boxes[-1].w + 12
        body.append(f'<rect x="{ox0:.1f}" y="{y_leaf - 12:.1f}" width="{ox1 - ox0:.1f}" '
                    f'height="{leaf_h + 34:.1f}" rx="6" fill="none" stroke="{D.PAIR}" stroke-width="2" '
                    f'stroke-dasharray="7 5"/>')
        body.append(f'<text x="{(ox0 + ox1) / 2:.1f}" y="{y_leaf - 20:.1f}" font-size="9.5" fill="{D.MUTED}" '
                    f'text-anchor="middle">{D.esc(pname)}</text>')
        racks = sorted({fabric.devices[m].rack or "-" for m in ms}, key=natural)
        over = sorted(f"{m} {p} {pps} pps" for m in ms for p, _d, pps in v.access[m] if pps is not None)
        sx = px + 30
        body.append(f'<rect x="{sx:.1f}" y="{y_srv:.1f}" width="{sw:.1f}" height="{srv_h:.1f}" rx="3" '
                    f'fill="#ffffff" stroke="{D.MUTED}" stroke-width="1.2" stroke-dasharray="5 3"/>')
        for r in range(3):
            body.append(f'<rect x="{sx + 10:.1f}" y="{y_srv + 8 + r * 8:.1f}" width="{sw - 20:.1f}" height="5" '
                        f'rx="1" fill="{D.GROUP}"/>')
        lines = [(f"{', '.join(racks)}: servers 1-{nport}", True)] + [(t, False) for t in trunk]
        if stretched:
            lines.append((f"stretched among them: {_ranges(stretched)}", False))
        lines.append(("storm-control overrides: " + ("; ".join(over) if over else "none"), False))
        for i, (t, bold) in enumerate(lines):
            body.append(f'<text x="{sx + 12:.1f}" y="{y_srv + 46 + i * 14:.1f}" font-size="{10 if bold else 9.5}" '
                        f'font-weight="{700 if bold else 400}" fill="{D.INK}">{D.esc(t)}</text>')
        # the two legs of server n, drawn once, inside the LACP ellipse as in the vendor drawings
        cx = sx + sw / 2
        ends = [(cx + (i - (len(boxes) - 1) / 2) * 70, y_srv) for i in range(len(boxes))]
        for b, e in zip(boxes, ends):
            body.append(D.cable_g("cable", f"{b.name}|{b.bottom[0]}|servers of {pname}|", b.port(b.bottom[0]), e,
                                  colour=D.cable_colour("access"), width=D.speed_width(speed)))
        ey = y_srv - 100
        xs_e = [a[0] + (e[0] - a[0]) * (ey - a[1]) / (e[1] - a[1])
                for a, e in zip((b.port(b.bottom[0]) for b in boxes), ends)]
        rx = (max(xs_e) - min(xs_e)) / 2 + 12
        body.append(f'<ellipse cx="{cx:.1f}" cy="{ey:.1f}" rx="{rx:.1f}" ry="7" fill="none" '
                    f'stroke="{D.INK}" stroke-width="1.1"/>')
        lx = cx + rx + 34      # clear of the two legs, which spread as they rise
        bundle = [("Port-Channel n", True), ("= Ethernet n on both leaves", False),
                  (f"{speed}G each, LACP {d['server_lacp_mode']}, rate {d['access_lacp_rate']}" if speed
                   else f"LACP {d['server_lacp_mode']}, rate {d['access_lacp_rate']}", False),
                  ("one Ethernet segment, all-active", False),
                  (f"edge port {yes(d['server_port_stp_edge'])}, BPDU guard {yes(d['server_port_bpduguard'])}", False)]
        for i, (t, bold) in enumerate(bundle):
            body.append(f'<text x="{lx:.1f}" y="{ey - 22 + i * 13:.1f}" font-size="{10 if bold else 9.5}" '
                        f'font-weight="{700 if bold else 400}" fill="{D.INK}">{D.esc(t)}</text>')
        for b in boxes:
            body += b.svg()

    page_w = width + MARGIN
    y_key = y_srv + srv_h + 70
    unver = [] if all(v.port_map_verified.get(n) for n in leaves) else [n for n in leaves]
    key, key_h = D.key_strip(MARGIN, y_key, page_w - 2 * MARGIN, [
        *D.role_items({fabric.devices[n].role for n in leaves}), ("port:1-32", "server ports (Ethernet prefix dropped)"),
        (f"speed:{speed or ''}:access", f"{speed}G server leg" if speed else "server leg"),
        ("pair", "leaf pair"), ("dashed", "servers: a pattern, not devices in Infrahub"),
    ], note="Not yet verified on the switch: the leaf port map." if unver else "")
    body += key
    page_h = y_key + key_h + 60
    return D.page(page_w, page_h, f"{pod} · Server connectivity",
                  f"{len(leaves)} leaves in {len(pairs)} pairs, {nport} server ports on each leaf; every server is "
                  f"dual-homed all-active to both leaves of its pair",
                  body, "Generated from Infrahub: leaf server ports, switch pairs, design settings and segments as "
                        "stored there.")
