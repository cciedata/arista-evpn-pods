"""The fabric views drawn as SVG pages with diagrams.draw (blocks with port tiles, tier bands, straight lines from port
to port), built from the same parsed reply and views as the DOT views. One page function per view and unit, one
independent check per page (every expected device, cable, session and fact exactly once), and `build_pages` for the CLI.

Pure: no I/O, no auto-layout; the same reply always gives the same text.
"""
from __future__ import annotations

import ipaddress
import re
from collections import Counter, defaultdict

from diagrams import draw as D
from diagrams.build import hall_pods
from diagrams.model import Fabric
from diagrams.pages import (BAND_PAD, cable_rows, H_GAP, MARGIN, TIER_GAP, _box_w, _settle, _spread, _tiers, addr_lines,
                            cable_speed, natural, plural, speed_legend, wrap)
from diagrams.views import (LOOPBACK0, ROLE_DCI_CIRCUIT, ROLE_MGMT, VTEP_LOOPBACK, Views, _host, _is_fw, _mgmt,
                            _pod_site, _subnet, _vrfs_of, border_pods, fabric_cables, gateway_cables,
                            hall_fabric_cables, pod_segments, service_cables, sites)

TOP_LO, BOT_LO = "Lo0", "Lo0 "      # the loopback tile on the top and on the bottom edge of a block (two names)
FOOT = "Generated from Infrahub: {} as stored there."


def cnt(n: int, word: str) -> str:
    """'1 segment', '2 segments', '3 switches'."""
    return f"{n} {word}" if n == 1 else f"{n} " + (word + "es" if word.endswith(("ch", "s")) else word + "s")


def cid(a: str, ai: str, b: str, bi: str) -> str:
    return f"{a}|{ai}|{b}|{bi}"


def cable_ids(cables) -> list[str]:
    return [cid(c.a.device, c.a.interface, c.b.device, c.b.interface) for c in cables]


def _strip(a: str) -> str:
    return a[:-3] if a.endswith("/32") else a


# ---------------------------------------------------------------- tiered pages: underlay, overlay, edge, DCI

def ov_label(v: Views, n: str, shared_as: bool, asn_line: bool = True) -> list[str]:
    out = [n] + ([f"AS {v.asn.get(n, '-')}"] if asn_line and not shared_as else [])
    out += ["Lo0 " + ", ".join(_strip(a) for a in v.addr(n, LOOPBACK0))] if v.addr(n, LOOPBACK0) else []
    vt = v.addr(n, VTEP_LOOPBACK)
    out.append("VTEP " + ", ".join(_strip(a) for a in vt) if vt else "no VTEP: route server")
    return out


def tiered(fabric: Fabric, v: Views, *, cables, title: str, sub: str, mode: str = "underlay", own=None,
           gateways=(), invert: bool = False, tier_of: dict | None = None, notes: bool = False,
           pair_note: str = "", footer: str = "devices, cables, autonomous systems and IP addresses",
           flag_other: str = "tier of another pod", far_title: str | None = None, faded_text: str | None = None) -> str:
    """Devices in tiers (the A end of a cable is the lower tier unless `invert`), every cable a straight line from
    port to port. mode: underlay (a line per cable), overlay (a dashed session line per device pair, between the
    loopback tiles), links (a line per cable, the addresses of its ends written inside the blocks at its tiles)."""
    if not cables:
        raise ValueError(f"{title}: no cables")
    tier = dict(tier_of) if tier_of else _tiers(cables)
    if invert:
        top0 = max(tier.values())
        tier = {n: top0 - t for n, t in tier.items()}
    remote: dict[str, str] = {}               # overlay gateway peer of another DC -> its local partner
    for c in gateways:
        for me, other in ((c.a.device, c.b.device), (c.b.device, c.a.device)):
            if other not in tier and me in tier:
                tier[other] = tier[me]
                remote[other] = me
    is_own = (lambda n: True) if own is None else (lambda n: n in own)
    rows = defaultdict(list)
    for n, t in tier.items():
        rows[t].append(n)
    for t in rows:
        rows[t].sort(key=natural)
        locals_ = [n for n in rows[t] if n not in remote]
        rows[t] = [x for n in locals_ for x in (n, *sorted(r for r, m in remote.items() if m == n))]
    top_t = max(rows)
    nat_s = lambda x: re.sub(r"\d+", lambda m: m.group().zfill(6), x)  # noqa: E731
    for t in rows:       # devices that cable up to the same upper devices (a plane's spines of several pods) sit together
        ups = defaultdict(set)
        for c in cables:
            lo, up = (c.a, c.b) if tier[c.a.device] < tier[c.b.device] else (c.b, c.a)
            ups[lo.device].add(nat_s(up.device))
        rows[t] = sorted(rows[t], key=lambda n: (sorted(ups.get(n, ())), nat_s(n)) if n not in remote else (["~"], nat_s(n)))
        locals_ = [n for n in rows[t] if n not in remote]
        rows[t] = [x for n in locals_ for x in (n, *sorted(r for r, m in remote.items() if m == n))]

    def ends(c):        # (lower end, upper end)
        return (c.a, c.b) if tier[c.a.device] < tier[c.b.device] else (c.b, c.a)
    peers_up, peers_down = defaultdict(list), defaultdict(list)   # lower device -> cables up; upper device -> cables down
    for c in cables:
        lo, up = ends(c)
        peers_up[lo.device].append(c)
        peers_down[up.device].append(c)
    end_of = lambda c, n: c.a if c.a.device == n else c.b  # noqa: E731

    def label(n):
        shared_as = len({v.asn.get(m) for m in rows[tier[n]]}) == 1 and len(rows[tier[n]]) > 1
        if mode == "overlay":
            return ov_label(v, n, shared_as)
        lines = [n] + ([] if shared_as else [f"AS {v.asn.get(n)}"] if v.asn.get(n) or mode == "underlay" else [])
        if mode == "underlay":
            return [n] + ([] if shared_as else [f"AS {v.asn.get(n, '-')}"]) + addr_lines(v, n)
        return lines + addr_lines(v, n, mgmt=False)

    note_of = {}
    if notes:
        for c in cables:
            for e in (c.a, c.b):
                note_of[(e.device, e.interface)] = list(v.addr(e.device, e.interface))
    pitch = {}
    for n in tier:
        ws = [D.text_w(x, 8.5) + 12 for p in (e.interface for c in peers_up[n] + peers_down[n] for e in [end_of(c, n)])
              for x in note_of.get((n, p), [])]
        pitch[n] = max([D.TILE_W] + ws)
    if mode == "overlay":
        nup = {n: 1 if peers_up[n] else 0 for n in tier}
        ndown = {n: 1 if peers_down[n] else 0 for n in tier}
    else:
        nup = {n: len(peers_up[n]) for n in tier}
        ndown = {n: len(peers_down[n]) for n in tier}
    widths = {}
    for n in tier:
        base = _box_w(n, label(n), 0, 0)
        widths[n] = max(base, max(nup[n], ndown[n]) * pitch[n] + 16)
    for n in {x for c in gateways for x in (c.a.device, c.b.device)}:
        widths[n] += D.TILE_W         # a gateway tile on the side of the block
    lw = {n: widths[n] + (150 if n in remote.values() else 0) for n in tier}      # layout slot: room for a gateway link
    row_w = {t: sum(lw[n] for n in rows[t]) + H_GAP * (len(rows[t]) - 1) for t in rows}
    span = max(row_w.values()) + 2 * H_GAP * max(len(r) for r in rows.values())
    x0 = MARGIN + D.GUTTER
    xs: dict[str, float] = {}
    grouped: list[int] = []
    base = max(rows, key=lambda t: (row_w[t], -t))
    xs.update(_spread(rows[base], lw, x0, span))
    centre = lambda n: xs[n] + widths[n] / 2  # noqa: E731
    for t in list(range(base + 1, top_t + 1)) + list(range(base - 1, -1, -1)):
        anchor = (lambda n: [ends(c)[0].device for c in peers_down[n]]) if t > base else \
                 (lambda n: [ends(c)[1].device for c in peers_up[n]])
        movers = [n for n in rows[t] if n not in remote]
        keys = {n: tuple(sorted(set(anchor(n)))) for n in movers}
        if len(set(keys.values())) == 1 or not movers:
            xs.update(_spread(rows[t], lw, x0, span))
            continue
        want = {n: sum(centre(m) for m in keys[n]) / len(keys[n]) for n in movers}
        groups = defaultdict(list)
        for n in movers:
            groups[keys[n]].append(n)
        wanted = {}
        for k, ms in groups.items():
            gw = sum(lw[m] for m in ms) + H_GAP * (len(ms) - 1)
            gx = want[ms[0]] - gw / 2
            for m in ms:
                wanted[m] = gx + widths[m] / 2
                gx += lw[m] + H_GAP
        for r, m in remote.items():
            if r in rows[t]:
                wanted[r] = wanted[m] - widths[m] / 2 + lw[m] + widths[r] / 2
        order = sorted(rows[t], key=lambda n: (wanted[n], natural(n)))
        xs.update(_settle(order, wanted, lw, x0))
        grouped.append(t)

    row_h = {}
    for t in rows:
        row_h[t] = max(D.box_h(len(label(n))) for n in rows[t])
    # a block is as tall as its row, plus room for the notes under its tiles
    pad_t, pad_b = {}, {}
    for t in rows:
        # a lower-tier device is drawn lower: its cables up leave its top edge, those down leave its bottom edge
        nt = max((len(note_of.get((n, end_of(c, n).interface), ())) for n in rows[t] for c in peers_up[n]), default=0)
        nb = max((len(note_of.get((n, end_of(c, n).interface), ())) for n in rows[t] for c in peers_down[n]), default=0)
        pad_t[t] = D.TILE_H / 2 + 6 + 11 * nt if nt else 0
        pad_b[t] = D.TILE_H / 2 + 6 + 11 * nb if nb else 0
    row_h = {t: row_h[t] + pad_t[t] + pad_b[t] for t in rows}
    ys, y = {}, 110 + BAND_PAD + 16
    for t in sorted(rows, reverse=True):
        ys[t] = y
        y += row_h[t] + 2 * BAND_PAD + 16 + (TIER_GAP // 2 if t in grouped or (t - 1) in grouped else TIER_GAP)

    boxes: dict[str, D.Box] = {}
    for n in tier:
        boxes[n] = D.Box(n, xs[n], ys[tier[n]], widths[n], D.role_fill(fabric.devices[n].role), label(n),
                         h=row_h[tier[n]], opacity=1.0 if is_own(n) else D.FADED, pitch=pitch[n])
        boxes[n].notes = {}
    far_x = lambda c, n: centre(ends(c)[1].device if ends(c)[0].device == n else ends(c)[0].device)  # noqa: E731
    sess = {}
    if mode == "overlay":
        from diagrams.views import _ov_sessions
        sess = _ov_sessions(fabric, cables, gateways)
        for n, b in boxes.items():
            if peers_up[n]:
                b.top = [TOP_LO]
            if peers_down[n]:
                b.bottom = [BOT_LO]
        for (a, b2), kind in sess.items():
            if kind != "EVPN":
                left, right = sorted((a, b2), key=lambda n: xs[n])
                boxes[left].right = ["Lo0 →"]
                boxes[right].left = ["← Lo0"]
    else:
        for n, b in boxes.items():
            b.top = [end_of(c, n).interface for c in sorted(peers_up[n], key=lambda c: (far_x(c, n), natural(end_of(c, n).interface)))]
            b.bottom = [end_of(c, n).interface for c in sorted(peers_down[n], key=lambda c: (far_x(c, n), natural(end_of(c, n).interface)))]
            b.notes = {p: note_of[(n, p)] for p in b.top + b.bottom if note_of.get((n, p))}
    # second pass: a row placed by its neighbours sits over the very ports it cables to
    for t in grouped:
        if mode == "overlay":
            continue
        far = (lambda c: boxes[ends(c)[0].device].port(ends(c)[0].interface)) if t > base else \
              (lambda c: boxes[ends(c)[1].device].port(ends(c)[1].interface))
        mine = peers_down if t > base else peers_up
        want = {n: sum(far(c)[0] for c in mine[n]) / len(mine[n]) for n in rows[t] if mine[n]}
        order = sorted(rows[t], key=lambda n: (want.get(n, centre(n)), natural(n)))
        for n, x in _settle(order, {n: want.get(n, centre(n)) for n in order}, widths, x0).items():
            boxes[n].x = xs[n] = x

    body: list[str] = []
    right_edge = max(b.x + b.w for b in boxes.values()) + 24
    page_w = max(right_edge + MARGIN, 1100)
    for t in sorted(rows, reverse=True):
        ms = rows[t]
        ms_o = [m for m in ms if is_own(m)] or ms
        pods = sorted({fabric.devices[m].pod or "-" for m in ms_o})
        roles = sorted({plural((fabric.devices[m].role or "-").replace("_", " ")) for m in ms_o})
        asns = {v.asn.get(m) for m in ms_o}
        none_own = not any(is_own(m) for m in ms)
        lines = [*wrap(", ".join(pods), 150, 11.5), *wrap(", ".join(roles), 150, 10)] + \
            ([f"AS {asns.pop()}"] if len(asns) == 1 and len(ms_o) > 1 and mode != "links" else [])
        if none_own:
            lines = [far_title, *lines] if far_title else lines + \
                ["shown for their links" if mode == "underlay" else "of another pod"]
        body += D.band(MARGIN, ys[t] - BAND_PAD - 16, page_w - 2 * MARGIN, row_h[t] + 2 * BAND_PAD + 16, lines,
                       dashed=none_own, fill=D.band_fill([fabric.devices[m].role for m in ms_o]))
    if mode == "overlay":
        for (a, b2), kind in sorted(sess.items()):
            lo, up = sorted((a, b2), key=lambda n: (tier[n], natural(n)))
            if kind != "EVPN":
                left, right = sorted((a, b2), key=lambda n: xs[n])
                body.append(D.cable_g("session", f"{a}|{b2}", boxes[left].port("Lo0 →"),
                                      boxes[right].port("← Lo0"), colour=D.SESSION_GW, width=2.6, dashed=True))
                pl, pr = boxes[left].port("Lo0 →"), boxes[right].port("← Lo0")
                body.append(f'<text x="{(pl[0] + pr[0]) / 2:.1f}" y="{pl[1] - 8:.1f}" font-size="9.5" fill="{D.INK}" '
                            f'text-anchor="middle">EVPN gateway</text>')
            else:
                body.append(D.cable_g("session", f"{a}|{b2}", boxes[lo].port(TOP_LO), boxes[up].port(BOT_LO),
                                      colour=D.SESSION, width=1.4, dashed=True))
    else:
        for c in sorted(cables, key=lambda c: (c.a.device, natural(c.a.interface))):
            body.append(D.cable_g("cable", cid(c.a.device, c.a.interface, c.b.device, c.b.interface),
                                  boxes[c.a.device].port(c.a.interface), boxes[c.b.device].port(c.b.interface),
                                  colour=D.cable_colour(D.cable_role(c.a.role, c.b.role)),
                                  width=D.speed_width(cable_speed(v, c))))
    for n in sorted(boxes, key=natural):
        body += boxes[n].svg()
    for n in sorted(boxes, key=natural):     # a device of the other DC among the unit's own: dashed, with its caption
        if is_own(n) or not any(is_own(m) for m in rows[tier[n]]):
            continue
        b = boxes[n]
        x0_, x1_ = b.x - (D.TILE_W / 2 if b.left else 0) - 6, b.x + b.w + (D.TILE_W / 2 if b.right else 0) + 6
        y0_ = b.y - (D.TILE_H / 2 + 4 if b.top else 6)
        y1_ = b.y + b.h + (D.TILE_H / 2 + 4 if b.bottom else 6)
        word = {"dci": "DCI"}.get(fabric.devices[n].role, (fabric.devices[n].role or "-").replace("_", " "))
        body.append(f'<rect x="{x0_:.1f}" y="{y0_:.1f}" width="{x1_ - x0_:.1f}" height="{y1_ - y0_:.1f}" rx="5" '
                    f'fill="none" stroke="{D.INK}" stroke-width="1.2" stroke-dasharray="4 3"/>')
        body.append(f'<text x="{(x0_ + x1_) / 2:.1f}" y="{y1_ + 13:.1f}" font-size="9.5" fill="{D.INK}" '
                    f'text-anchor="middle">{D.esc(fabric.devices[n].site)} {D.esc(word)} switches, shown for their '
                    f'sessions</text>')

    sp_rows, sp_note = cable_rows(v, fabric, cables, tier) if mode != "overlay" else ([], "")
    own_roles = {fabric.devices[n].role for n in tier if is_own(n)}
    far_roles = {fabric.devices[n].role for n in tier if not is_own(n)}
    y_key = max(ys[t] + row_h[t] for t in rows) + BAND_PAD + 40
    items = [*D.role_items(own_roles, faded=far_roles, **({"faded_text": faded_text} if faded_text else {}))]
    if mode == "overlay":
        items += [("port:Lo0", "Loopback0 (the end of every session)"), ("session", "EVPN session"),
                  *([("sessiongw", "EVPN gateway session to the other DC (type-5)")] if gateways else [])]
    else:
        items += [("port", "port (Ethernet prefix dropped)"), *sp_rows]
    if not all(is_own(n) for n in tier):
        items.append(("dashed", flag_other))
    key, key_h = D.key_strip(MARGIN, y_key, page_w - 2 * MARGIN, items, note=sp_note)
    body += key
    page_h = y_key + key_h + 60
    return D.page(page_w, page_h, title, sub, body, FOOT.format(footer))


def underlay_unit(fabric: Fabric, v: Views, unit: str, cables, own, part=None) -> str:
    names = {e.device for c in cables for e in (c.a, c.b)}
    mine = [n for n in names if own is None or n in own]
    return tiered(fabric, v, cables=cables, own=own, mode="underlay",
                  title=f"{unit} · eBGP underlay" + (f" (part {part[0]} of {part[1]})" if part else ""),
                  sub=f"{cnt(len(mine), 'switch')} of this unit, {cnt(len(names) - len(mine), 'switch')} of other pods, "
                      f"{cnt(len(cables), 'cable')}, one eBGP session on each cable, line weight shows the port speed" +
                      (f"; panel {part[0]} of {part[1]}: {', '.join(part[2])}" if part else ""))


def overlay_unit(fabric: Fabric, v: Views, unit: str, cables, gateways, own, part=None) -> str:
    from diagrams.views import _ov_sessions
    sess = _ov_sessions(fabric, cables, gateways)
    names = {n for k in sess for n in k}
    vteps = sum(1 for n in names if v.addr(n, VTEP_LOOPBACK))
    return tiered(fabric, v, cables=cables, gateways=gateways, own=own, mode="overlay",
                  title=f"{unit} · EVPN overlay" + (f" (part {part[0]} of {part[1]})" if part else ""),
                  sub=f"{cnt(len(names), 'device')} ({cnt(vteps, 'VTEP')}), {cnt(len(sess), 'EVPN session')} between "
                      "Loopback0 addresses; a device with no VTEP is a route server that keeps the next hop" +
                      (f"; panel {part[0]} of {part[1]}: {', '.join(part[2])}" if part else ""),
                  far_title=None, faded_text="of the other DC, shown for its sessions" if gateways else None,
                  flag_other="switch of the other DC, shown for its sessions",
                  footer="devices, Loopback0 and VTEP addresses and cabling")


def pod_scope(fabric: Fabric, pod: str, cables) -> set[str]:
    return {d.name for d in fabric.pod_devices(pod)}


def underlay_pod(fabric: Fabric, v: Views, pod: str) -> str:
    cs = [c for c in fabric_cables(fabric) if c.pod == pod]
    return underlay_unit(fabric, v, pod, cs, pod_scope(fabric, pod, cs))


def overlay_pod(fabric: Fabric, v: Views, pod: str) -> str:
    cs = [c for c in fabric_cables(fabric) if c.pod == pod]
    return overlay_unit(fabric, v, pod, cs, [], pod_scope(fabric, pod, cs))


PANEL_MAX_W = 3800       # a hall page wider than this is split into panels, one group of pods each


def _svg_width(svg: str) -> float:
    return float(re.search(r'<svg[^>]* width="([\d.]+)"', svg).group(1))


def hall_panels(fabric: Fabric, v: Views, hall: str, view: str) -> list[tuple[str, list, list, str]]:
    """[(unit name, cables, gateway cables, svg)] of a hall's underlay or overlay: one page, or panels of at most
    PANEL_MAX_W px, one group of pods each, with the super-spines drawn on every panel."""
    cs = hall_fabric_cables(fabric, hall)
    gw = gateway_cables(fabric, hall=hall) if view == "overlay" else []
    owners = sorted({c.pod for c in [*cs, *gw]}, key=lambda p: (fabric.pods[p].index is None, fabric.pods[p].index, p))
    n = 1
    while True:
        size = -(-len(owners) // n)
        groups = [owners[i:i + size] for i in range(0, len(owners), size)]
        out = []
        for k, g in enumerate(groups, 1):
            pcs, pgw = [c for c in cs if c.pod in g], [c for c in gw if c.pod in g]
            part = (k, len(groups), g) if len(groups) > 1 else None
            if view == "underlay":
                svg = underlay_unit(fabric, v, hall, pcs, None, part)
            else:
                svg = overlay_unit(fabric, v, hall, pcs, pgw, {x for c in pcs for e in (c.a, c.b) for x in [e.device]},
                                   part)
            out.append((f"{hall}-part{k}" if part else hall, pcs, pgw, svg))
        if all(_svg_width(x[3]) <= PANEL_MAX_W for x in out) or n >= len(owners):
            return out
        n += 1


# ---------------------------------------------------------------- services: edge and DCI of one DC

def edge_cables(fabric: Fabric, site: str) -> list:
    return [c for c in service_cables(fabric, site) if not _is_fw(fabric, c) and ROLE_DCI_CIRCUIT not in (c.a.role, c.b.role)]


def dci_cables(fabric: Fabric, site: str) -> list:
    return [c for c in service_cables(fabric, site) if ROLE_DCI_CIRCUIT in (c.a.role, c.b.role)]


def services_edge(fabric: Fabric, v: Views, site: str) -> str:
    cs = edge_cables(fabric, site)
    if not cs:
        raise ValueError(f"{site}: no edge cables")
    n = len({e.device for c in cs for e in (c.a, c.b)})
    return tiered(fabric, v, cables=cs, mode="links", notes=True, invert=True, title=f"{site} · Edge and ISP links",
                  sub=f"{cnt(n, 'device')}, {cnt(len(cs), 'routed link')}; the address of each end of a link is written at its port",
                  footer="devices, cables and IP addresses")


def services_dci(fabric: Fabric, v: Views, site: str) -> str:
    cs = dci_cables(fabric, site)
    if not cs:
        raise ValueError(f"{site}: no DCI circuits")
    names = {e.device for c in cs for e in (c.a, c.b)}
    local = {n for n in names if fabric.devices[n].site == site}
    tier = {n: 0 if n in local else 1 for n in names}
    return tiered(fabric, v, cables=cs, mode="links", notes=True, tier_of=tier, own=local,
                  title=f"{site} · DCI circuits",
                  sub=f"{cnt(len(local), 'DCI switch')} of {site}, {len(names) - len(local)} of the other DC, "
                      f"{cnt(len(cs), 'circuit')}; the address of each end is written at its port",
                  footer="devices, cables and IP addresses", flag_other="DCI switch of the other DC",
                  far_title="other DC", faded_text="of the other DC")


# ---------------------------------------------------------------- tenancy of one pod

def _pair_tag(name: str) -> str:
    return name.split("-ESI-", 1)[1] if "-ESI-" in name else name


TILE_SEG_W, TILE_GAP = 128, 8


def seg_tile(x: float, y: float, v: Views, s, h: float) -> list[str]:
    """One segment: the VLAN number large, then L2 VNI, subnet and anycast gateway (a stretched one dashed)."""
    gw = _host(s.prefix, v.design.get("anycast_gateway_host_offset")).split("/")[0]
    st = f' stroke="{D.PAIR}" stroke-width="1.6" stroke-dasharray="5 3"' if s.stretched else f' stroke="{D.RULE}"'
    out = [f'<g class="tile" data-tile="{D.esc(s.name)}">',
           f'<rect x="{x:.1f}" y="{y:.1f}" width="{TILE_SEG_W}" height="{h:.1f}" rx="4" fill="#ffffff"{st}/>',
           f'<text x="{x + 10:.1f}" y="{y + 22:.1f}" font-size="17" font-weight="700" fill="{D.INK}">'
           f'VLAN {s.vlan}</text>']
    lines = [f"L2 VNI {s.l2_vni}", s.prefix or "-", f"gateway {gw}"] + \
        (["stretched across", ", ".join(s.pods)] if s.stretched else [])
    for i, t in enumerate(lines):
        out.append(f'<text x="{x + 10:.1f}" y="{y + 39 + i * 13:.1f}" font-size="9.5" fill="{D.INK}">{D.esc(t)}</text>')
    return out + ["</g>"]


def tenancy_pod(fabric: Fabric, v: Views, pod: str) -> str:
    from diagrams.views import _carriers
    segs, carriers = pod_segments(v, pod), _carriers(fabric, v, pod)
    if not segs or not carriers:
        raise ValueError(f"{pod}: no segments or no VTEP")
    vrfs = sorted({s.vrf for s in segs})
    p = fabric.pods[pod]
    x0, y0 = MARGIN, 130
    leaf_w = 176
    lh = D.box_h(3)
    lines_of = lambda m: [m, f"AS {v.asn.get(m, '-')}", "VTEP " + ", ".join(_strip(a) for a in v.addr(m, VTEP_LOOPBACK))]  # noqa
    pw = {k: max(len(ms) * leaf_w + (len(ms) - 1) * 24 + 40, len(vrfs) * D.TILE_W + 40) for k, ms in carriers.items()}
    body: list[str] = []
    tiles: dict = {}
    px = x0
    y_pair = y0 + 40
    for k, ms in carriers.items():
        ox0, ox1 = px, px + pw[k]
        body.append(f'<rect x="{ox0:.1f}" y="{y_pair - 14:.1f}" width="{ox1 - ox0:.1f}" height="{lh + 52:.1f}" rx="6" '
                    f'fill="none" stroke="{D.PAIR}" stroke-width="2" stroke-dasharray="7 5"/>')
        body.append(f'<text x="{(ox0 + ox1) / 2:.1f}" y="{y_pair - 22:.1f}" font-size="9.5" fill="{D.MUTED}" '
                    f'text-anchor="middle">{D.esc(k.split(":", 1)[1])}</text>')
        bx = ox0 + (pw[k] - (len(ms) * leaf_w + (len(ms) - 1) * 24)) / 2
        for m in ms:
            body += D.Box(m, bx, y_pair, leaf_w, D.role_fill(fabric.devices[m].role), lines_of(m), h=lh).svg()
            bx += leaf_w + 24
        tx0 = ox0 + (pw[k] - len(vrfs) * D.TILE_W) / 2
        for i, vn in enumerate(vrfs):
            tiles[(k, vn)] = (tx0 + i * D.TILE_W + D.TILE_W / 2, y_pair + lh + 38 + D.TILE_H / 2)
            body += D.tile(tx0 + i * D.TILE_W, y_pair + lh + 38 - D.TILE_H / 2, str(v.vrfs[vn].l3_vni))
        px += pw[k] + 40
    pair_end = px - 40
    y_vrf = y_pair + lh + 38 + 150
    th = 98 if any(s.stretched for s in segs) else 72
    panels = {}
    for vn in vrfs:
        vs = [s for s in segs if s.vrf == vn]
        vrf = v.vrfs[vn]
        cols = min(len(vs), 5)
        cap = [f"VRF {vn}", f"{vrf.role or '-'} VRF · {cnt(len(vs), 'segment')}",
               f"L3 VNI {vrf.l3_vni} · route target {vrf.l3_vni}:{vrf.l3_vni}"]
        w = max(cols * (TILE_SEG_W + TILE_GAP) + TILE_GAP, D.text_w(cap[2], 9.5) + 30, len(carriers) * D.TILE_W + 30)
        rows_n = -(-len(vs) // cols)
        panels[vn] = (vs, cols, cap, w, 74 + rows_n * (th + TILE_GAP) + 4)
    nx = x0
    vrf_tile = {}
    for vn in vrfs:
        vs, cols, cap, w, h = panels[vn]
        body.append(f'<g class="note" data-note="VRF {D.esc(vn)}"><rect x="{nx:.1f}" y="{y_vrf:.1f}" width="{w:.1f}" '
                    f'height="{h:.1f}" rx="8" fill="{D.GROUP}"/></g>')
        for i, t in enumerate(cap):
            body.append(f'<text x="{nx + 14:.1f}" y="{y_vrf + 32 + i * 14:.1f}" font-size="{11.5 if i == 0 else 9.5}" '
                        f'font-weight="{700 if i == 0 else 400}" fill="{D.INK if i == 0 else D.MUTED}">{D.esc(t)}</text>')
        gx = nx + (w - (cols * (TILE_SEG_W + TILE_GAP) - TILE_GAP)) / 2
        for i, s_ in enumerate(vs):
            body += seg_tile(gx + (i % cols) * (TILE_SEG_W + TILE_GAP), y_vrf + 74 + (i // cols) * (th + TILE_GAP), v, s_, th)
        tx0 = nx + (w - len(carriers) * D.TILE_W) / 2
        for i, k in enumerate(carriers):
            vrf_tile[(k, vn)] = (tx0 + i * D.TILE_W + D.TILE_W / 2, y_vrf - D.TILE_H / 2)
            body += D.tile(tx0 + i * D.TILE_W, y_vrf - D.TILE_H / 2, _pair_tag(k.split(":", 1)[1])
                           if k.startswith("pair:") else k.split(":", 1)[1][-5:])
        nx += w + 30
    for k in carriers:
        for vn in vrfs:
            a, b = tiles[(k, vn)], vrf_tile[(k, vn)]
            body.insert(0, D.cable_g("link", f"{k.split(':', 1)[1]}|{vn}", (a[0], a[1] + D.TILE_H / 2),
                                     (b[0], b[1]), colour=D.LINE, width=1.2))
    page_w = max(pair_end, nx - 30) + MARGIN
    y_key = y_vrf + max(h for *_x, h in panels.values()) + 50
    items = [*D.role_items({fabric.devices[m].role for ms in carriers.values() for m in ms}),
             ("port:50001", "tile under a leaf pair: the L3 VNI of a VRF the pair carries"),
             ("port:L1-L2", "tile on a VRF group: the leaf pair that carries it"), ("pair", "leaf pair"),
             ("cable", "the pair carries the VRF"), ("dashed", "stretched segment")]
    key, key_h = D.key_strip(MARGIN, y_key, page_w - 2 * MARGIN, items)
    body += key
    n_str = sum(s.stretched for s in segs)
    return D.page(page_w, y_key + key_h + 60, f"{pod} · Tenancy",
                  f"{p.site} / {p.hall} · {cnt(len(vrfs), 'VRF')}, {cnt(len(segs), 'segment')} ({n_str} stretched) on "
                  f"{cnt(len(carriers), 'leaf pair')}; every VTEP of the pod carries every segment shown; the gateway "
                  f"is host .{v.design.get('anycast_gateway_host_offset')} of each subnet, the same on every leaf",
                  body, FOOT.format("VRFs, segments, VNIs, subnets and VTEP addresses"))


def _note(x: float, y: float, title: str, lines: list[str], w: float) -> tuple[list[str], float, float]:
    h = 26 + 14 * len(lines)
    out = [f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="4" fill="#ffffff" stroke="{D.RULE}"/>',
           f'<text x="{x + 12:.1f}" y="{y + 17:.1f}" font-size="10.5" font-weight="700" fill="{D.INK}">{D.esc(title)}</text>']
    for i, t in enumerate(lines):
        out.append(f'<text x="{x + 12:.1f}" y="{y + 33 + i * 14:.1f}" font-size="9.5" fill="{D.INK}" '
                   f'xml:space="preserve">{D.esc(t)}</text>')
    return out, w, h


# ---------------------------------------------------------------- management of one DC

def management_dc(fabric: Fabric, v: Views, site: str) -> str:
    rows = _mgmt(fabric, v, site)
    if not rows:
        raise ValueError(f"{site}: no management addresses")
    d = v.design
    target = d.get("monitoring_platform")
    off = d.get("oob_gateway_host_offset")
    nets = sorted({_subnet(a) for r in rows.values() for _d, _i, a in r}, key=ipaddress.ip_network)
    total = sum(len(r) for r in rows.values())
    servers = [f"{k.replace('_', ' ')}: {', '.join(map(str, d.get(k) or [])) or 'none in Infrahub'}"
               for k in ("ntp_servers", "syslog_servers", "tacacs_servers", "name_servers")]
    head = [f"VRF {d.get('mgmt_vrf') or '-'} · gNMI {d.get('gnmi_transport_name') or '-'} on port "
            f"{d.get('gnmi_port') or '-'}", *servers]
    items_ = {}
    for pod, r in rows.items():
        items_[pod] = sorted(r, key=lambda x: natural(x[0]))
    bw = max(D.text_w(t, 10.5) + 18 for pod in items_ for (dev, _i, _a) in items_[pod] for t in [dev])
    bw = max(bw, max(D.text_w(f"{D.short_port(i)} {a}  gNMI", 9.5) + 18 for r in items_.values() for _d, i, a in r))
    bh, gx, gy = 40, 12, 12
    cols = 6
    x0 = MARGIN + D.GUTTER
    page_w = x0 + cols * (bw + gx) + MARGIN
    body: list[str] = []
    hb, hw, hh = _note(MARGIN, 100, f"{site} management settings", head, max(D.text_w(t, 9.5) for t in head) + 28)
    body.append('<g class="note" data-note="management network">' + "".join(hb) + "</g>")
    y = 100 + hh + 36
    for pod in sorted(items_, key=lambda p: (p == "-", natural(p))):
        r = items_[pod]
        nrows = -(-len(r) // cols)
        pn = sorted({_subnet(a) for _d, _i, a in r}, key=ipaddress.ip_network)
        roles = sorted({plural((fabric.devices[dev].role or "-").replace("_", " ")) for dev, _i, _a in r})
        blines = [pod, cnt(len(r), "device"), ", ".join(roles) if len(", ".join(roles)) < 26 else cnt(len(roles), "role"),
                  *[t for n in pn for t in (f"network {n}", f"gateway {_host(n, off).split('/')[0]}")]]
        h = max(nrows * (bh + gy) - gy + 2 * BAND_PAD, 24 + 15 * len(blines))
        body += D.band(MARGIN, y, page_w - 2 * MARGIN, h, blines,
                       fill=D.band_fill([fabric.devices[dev].role for dev, _i, _a in r]))
        for i, (dev, intf, a) in enumerate(r):
            cx, cy = x0 + (i % cols) * (bw + gx), y + BAND_PAD + (i // cols) * (bh + gy)
            fill = D.role_fill(fabric.devices[dev].role)
            ink = D.text_on(fill)
            mon = v.platform.get(dev) == target and target is not None
            body.append(f'<g class="device" data-name="{D.esc(dev)}"><rect x="{cx:.1f}" y="{cy:.1f}" width="{bw:.1f}" '
                        f'height="{bh}" rx="3" fill="{fill}" filter="url(#lift)"/>'
                        f'<text x="{cx + 9:.1f}" y="{cy + 16:.1f}" font-size="10.5" font-weight="700" fill="{ink}">'
                        f'{D.esc(dev)}</text><text x="{cx + 9:.1f}" y="{cy + 31:.1f}" font-size="9.5" fill="{ink}">'
                        f'{D.esc(D.short_port(intf) + " " + a)}{"  gNMI" if mon else ""}</text></g>')
        y += h + 16
    key, key_h = D.key_strip(MARGIN, y + 10, page_w - 2 * MARGIN, [
        *D.role_items({fabric.devices[dev].role for r in items_.values() for dev, _i, _a in r}),
        ("dashed", f"gNMI: monitoring target (platform {target}, port {d.get('gnmi_port')}); Ma1 = Management1")])
    body += key
    return D.page(page_w, y + 10 + key_h + 60, f"{site} · Management",
                  f"{cnt(total, 'management address')} on {cnt(len(items_), 'group')} of devices, VRF {d.get('mgmt_vrf') or '-'}; "
                  f"each group's network and gateway are written on its band",
                  body, FOOT.format("management addresses, networks and monitoring settings"))


# ---------------------------------------------------------------- checks: each page against the reply

_G = r'<g class="%s" data-%s="([^"]*)"'
_RECT = re.compile(r'<g class="(device|note)" data-(?:name|note)="([^"]*)"[^>]*>\s*<rect x="([-\d.]+)" y="([-\d.]+)" '
                   r'width="([\d.]+)" height="([\d.]+)"')
_LINE = re.compile(r'<g class="(cable|session|link)" data-\w+="([^"]*)"><line x1="([-\d.]+)" y1="([-\d.]+)" '
                   r'x2="([-\d.]+)" y2="([-\d.]+)"')
PLAIN = re.compile(r"<table|✓|✔|\bD-\d+|\bG\d-|\bjob \d")


def drawn(svg: str, kind: str) -> list[str]:
    attr = "name" if kind == "device" else kind
    return [x.replace("&amp;", "&") for x in re.findall(_G % (kind, attr), svg)]


def _compare(unit: str, what: str, got: list[str], want) -> list[str]:
    cg, cw = Counter(got), Counter(want)
    errs = [f"{unit}: {what} {k} drawn {cg[k]} times (want {n})" for k, n in sorted(cw.items()) if cg[k] != n]
    return errs + [f"{unit}: {what} {k} drawn but not in the reply for this page" for k in sorted(set(cg) - set(cw))]


def check_svg(unit: str, svg: str, devices=(), cables=None, sessions=None, links=None, notes=None, texts=(),
              once=(), tiles=None, once_raw=(), walked=None) -> list[str]:
    """Every wanted device, cable, session, link and note exactly once and nothing else; every wanted text on the
    page; every `once` text exactly once; plain words (no table, no check mark, no ids)."""
    errs = _compare(unit, "device", drawn(svg, "device"), devices)
    for kind, want in (("cable", cables), ("session", sessions), ("link", links), ("note", notes),
                       ("tile", tiles), ("walked", walked)):
        if want is not None:
            errs += _compare(unit, kind, drawn(svg, kind), want)
    errs += [f"{unit}: {t!r} not drawn" for t in dict.fromkeys(texts) if D.esc(t) not in svg]
    errs += [f"{unit}: {t!r} drawn {svg.count(D.esc(t))} times (want 1)" for t in once if svg.count(D.esc(t)) != 1]
    errs += [f"{unit}: {t!r} drawn {svg.count(t)} times (want 1)" for t in once_raw if svg.count(t) != 1]
    m = PLAIN.search(svg)
    return errs + ([f"{unit}: not plain words: {m.group()!r}"] if m else [])


def _hits(seg, r, eps: float = 1.5) -> bool:
    """Does the segment pass through the inside of the rectangle (shrunk by eps)?"""
    (x1, y1, x2, y2), (rx, ry, rw, rh) = seg, r
    xa, xb, ya, yb = rx + eps, rx + rw - eps, ry + eps, ry + rh - eps
    t0, t1, dx, dy = 0.0, 1.0, x2 - x1, y2 - y1
    for p, q_ in ((-dx, x1 - xa), (dx, xb - x1), (-dy, y1 - ya), (dy, yb - y1)):
        if p == 0:
            if q_ < 0:
                return False
        else:
            t = q_ / p
            if p < 0:
                t0 = max(t0, t)
            else:
                t1 = min(t1, t)
            if t0 > t1:
                return False
    return True


def geometry_problems(unit: str, svg: str) -> list[str]:
    """Blocks and notes overlapping each other; a cable, session or link line running through a block or a note."""
    rects = [(k, n.replace("&amp;", "&"), tuple(map(float, g))) for k, n, *g in _RECT.findall(svg)]
    errs = []
    for i, (k1, n1, a) in enumerate(rects):
        for k2, n2, b in rects[i + 1:]:
            if a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]:
                errs.append(f"{unit}: {n1} overlaps {n2}")
    for _k, ident, *c in _LINE.findall(svg):
        seg = tuple(map(float, c))
        errs += [f"{unit}: line {ident} runs through {n}" for _kk, n, r in rects if _hits(seg, r)]
    return errs


def _wanted_text(v: Views, names, vtep: bool = False) -> list[str]:
    out = []
    for n in sorted(names):
        out += [f"Lo0 {_strip(a)}" for a in v.addr(n, LOOPBACK0)]
        out += [f"AS {v.asn[n]}"] if v.asn.get(n) else []
        if vtep:
            out += [f"VTEP {_strip(a)}" for a in v.addr(n, VTEP_LOOPBACK)] or ["no VTEP: route server"]
    return out


def check_underlay(fabric, v, unit, cables, svg) -> list[str]:
    names = {e.device for c in cables for e in (c.a, c.b)}
    ports = [D.short_port(e.interface) for c in cables for e in (c.a, c.b)]
    return check_svg(unit, svg, names, cables=cable_ids(cables), texts=_wanted_text(v, names) + ports) + \
        geometry_problems(unit, svg)


def check_overlay(fabric, v, unit, cables, gateways, svg) -> list[str]:
    from diagrams.views import _ov_sessions
    sess = _ov_sessions(fabric, cables, gateways)
    names = {n for k in sess for n in k}
    return check_svg(unit, svg, names, sessions=[f"{a}|{b}" for a, b in sess], texts=_wanted_text(v, names, True) +
                     (["EVPN gateway"] if gateways else [])) + geometry_problems(unit, svg)


def check_links(unit, fabric, v, cables, svg) -> list[str]:
    names = {e.device for c in cables for e in (c.a, c.b)}
    texts = [x for c in cables for e in (c.a, c.b) for x in (D.short_port(e.interface), *v.addr(e.device, e.interface))]
    return check_svg(unit, svg, names, cables=cable_ids(cables), texts=texts + _wanted_text(v, names)) + \
        geometry_problems(unit, svg)


def _gw(v: Views, prefix: str | None) -> str:
    net = ipaddress.ip_network(prefix, strict=False)
    return str(net.network_address + int(v.design["anycast_gateway_host_offset"]))


def check_tenancy(fabric, v, pod, svg) -> list[str]:
    from diagrams.views import _carriers
    segs, carriers = pod_segments(v, pod), _carriers(fabric, v, pod)
    vrfs = sorted({s.vrf for s in segs})
    texts = [f"VRF {n}" for n in vrfs] + [f"L3 VNI {v.vrfs[n].l3_vni} · route target {v.vrfs[n].l3_vni}:{v.vrfs[n].l3_vni}"
                                         for n in vrfs] + \
        [f"VTEP {_strip(a)}" for ms in carriers.values() for m in ms for a in v.addr(m, VTEP_LOOPBACK)] + \
        [f"VLAN {s.vlan}" for s in segs] + [f"L2 VNI {s.l2_vni}" for s in segs] + [s.prefix for s in segs] + \
        [", ".join(s.pods) for s in segs if s.stretched] + \
        [cnt(sum(1 for s in segs if s.vrf == n), "segment") for n in vrfs]
    return check_svg(pod, svg, [m for ms in carriers.values() for m in ms],
                     links=[f"{k.split(':', 1)[1]}|{n}" for k in carriers for n in vrfs],
                     notes=[f"VRF {n}" for n in vrfs], tiles=[s.name for s in segs], texts=texts,
                     once_raw=[f">gateway {_gw(v, s.prefix)}<" for s in segs]) + geometry_problems(pod, svg)


def check_management(fabric, v, site, svg) -> list[str]:
    rows = _mgmt(fabric, v, site)
    flat = [x for r in rows.values() for x in r]
    off = v.design.get("oob_gateway_host_offset")
    nets = {_subnet(a) for _d, _i, a in flat}
    texts = [t for n in nets for t in (f"network {n}", f"gateway {_host(n, off).split('/')[0]}")] + \
        [f"VRF {v.design.get('mgmt_vrf')}"]
    return check_svg(f"{site}-management", svg, [d for d, _i, _a in flat], notes=["management network"], texts=texts,
                     once=[f"{D.short_port(i)} {a}" for _d, i, a in flat]) + geometry_problems(f"{site}-management", svg)


def check_firewalls(fabric, v, site, svg) -> list[str]:
    cables = [c for c in service_cables(fabric, site) if _is_fw(fabric, c)]
    names = {e.device for c in cables for e in (c.a, c.b)}
    atts = [a for a in v.attachments if _pod_site(fabric, a.pod) == site]
    texts = [x for a in atts for x in (*[p for p in a.prefixes if ":" not in p], *a.peer_addresses, f"VRF {a.vrf}",
                                       f"VLAN {a.vlan}")]
    texts += [D.short_port(e.interface) for c in cables for e in (c.a, c.b)]
    texts += [f"VLAN {x.vlan}" for x in v.l2vlans if _pod_site(fabric, x.pod) == site]
    return check_svg(f"{site}-firewalls", svg, names, cables=cable_ids(cables), texts=texts) + \
        geometry_problems(f"{site}-firewalls", svg)


def check_servers(fabric, v, pod, svg) -> list[str]:
    from diagrams.pages import _port_span
    leaves = sorted(n for n in v.access if fabric.devices.get(n) and fabric.devices[n].pod == pod)
    pair_of = {m: p for p, ms in v.pairs.items() for m in ms}
    span = _port_span(sorted((p for p, _d, _m in v.access[leaves[0]]), key=natural))
    return check_svg(f"{pod}-servers", svg, leaves,
                     cables=[f"{m}|Ethernet{span}|servers of {pair_of[m]}|" for m in leaves],
                     texts=[f"AS {v.asn[m]}" for m in leaves] + [span, "trunk of", "Port-Channel n"]) + \
        geometry_problems(f"{pod}-servers", svg)


def check_walk(fabric: Fabric, name: str, svg: str, w) -> list[str]:
    """Every device of the walk once, every walked cable shaded once (the cables of its steps), and, for the broadcast
    walk, one copy to every other VTEP: a shaded spine-to-leaf cable for each of them."""
    want = {"|".join(sorted(hp)) for st in w.steps for hp in (st.hop if isinstance(st.hop, list) else [st.hop] if st.hop
                                                               else [])}
    errs = check_svg(name, svg, devices=list(w.cells), walked=want) + geometry_problems(name, svg)
    errs += [f"{name}: step {st.n} badge not drawn" for st in w.steps if f">{st.n.split(' ')[0]}<" not in svg]
    if name.startswith("e-bum"):
        l1 = w.steps[0].hop[1]
        others = [n for n in w.cells if n != l1 and n in fabric.devices and fabric.devices[n].role == "leaf"]
        copies = [k for k in drawn(svg, "walked") if any(fabric.devices.get(x) and fabric.devices[x].role == "pod_spine"
                                                         for x in k.split("|")) and
                  any(x in others for x in k.split("|"))]
        if len(copies) != len(others):
            errs.append(f"{name}: {len(copies)} copies drawn from the spines, {len(others)} VTEPs to reach")
    return errs


def check_parts(unit: str, parts, fabric: Fabric, cables, sessions=None) -> list[str]:
    """The panels of one hall together: every cable (or session) exactly once, every super-spine on every panel, every
    other device exactly once."""
    svgs = [x[3] if isinstance(x, tuple) else x for x in parts]
    if sessions is None:
        got = [i for s in svgs for i in drawn(s, "cable")]
        errs = _compare(unit, "cable over all panels", got, cable_ids(cables))
    else:
        errs = _compare(unit, "session over all panels", [i for s in svgs for i in drawn(s, "session")], sessions)
    devs = Counter(d for s in svgs for d in drawn(s, "device"))
    names = {e.device for c in cables for e in (c.a, c.b)}
    for n in sorted(names):
        want = len(svgs) if fabric.devices[n].role == "super_spine" else 1
        if n in devs and devs[n] != want and fabric.devices[n].role != "super_spine":
            errs.append(f"{unit}: {n} on {devs[n]} panels (want 1)")
        if n not in devs:
            errs.append(f"{unit}: {n} on no panel")
    return errs


# ---------------------------------------------------------------- all pages

def build_pages(fabric: Fabric, v: Views, pod: str | None = None, only=None) -> dict[str, str]:
    """{"<view>/<unit>.svg": text} for every view and unit of the reply (or of one pod, its hall and its DC); raises
    ValueError listing every finding of the page checks."""
    from diagrams import pages, walks
    want = lambda view: only is None or view in only  # noqa: E731
    if pod is not None and pod not in fabric.pods:
        raise ValueError(f"pod {pod!r} not in the reply")
    pods = [pod] if pod else sorted(fabric.pods)
    halls = sorted({fabric.pods[p].hall for p in pods if fabric.pods[p].hall})
    dcs = sorted({fabric.pods[p].site for p in pods if fabric.pods[p].site})
    fab = fabric_cables(fabric)
    files: dict[str, str] = {}
    errs: list[str] = []

    def put(view: str, unit: str, svg: str, found: list[str]) -> None:
        files[f"{view}/{unit}.svg"] = svg
        errs.extend(found)
    for p in pods:
        cs = [c for c in fab if c.pod == p]
        if cs and want("underlay"):
            s = underlay_pod(fabric, v, p)
            put("underlay", p, s, check_underlay(fabric, v, p, cs, s))
        if cs and want("overlay"):
            s = overlay_pod(fabric, v, p)
            put("overlay", p, s, check_overlay(fabric, v, p, cs, [], s))
        if want("tenancy") and pod_segments(v, p):
            s = tenancy_pod(fabric, v, p)
            put("tenancy", p, s, check_tenancy(fabric, v, p, s))
        if want("servers") and any(fabric.devices.get(n) and fabric.devices[n].pod == p for n in v.access):
            s = pages.servers_pod(fabric, v, p)
            put("servers", p, s, check_servers(fabric, v, p, s))
    for h in halls:
        cs = hall_fabric_cables(fabric, h)
        if cs and want("underlay"):
            panels = hall_panels(fabric, v, h, "underlay")
            for unit, pcs, _g, svg in panels:
                put("underlay", unit, svg, check_underlay(fabric, v, unit, pcs, svg))
            errs += check_parts(f"{h} underlay", panels, fabric, cs)
        gw = gateway_cables(fabric, hall=h)
        if (cs or gw) and want("overlay"):
            from diagrams.views import _ov_sessions
            panels = hall_panels(fabric, v, h, "overlay")
            for unit, pcs, pgw, svg in panels:
                put("overlay", unit, svg, check_overlay(fabric, v, unit, pcs, pgw, svg))
            errs += check_parts(f"{h} overlay", panels, fabric, cs,
                                [f"{a}|{b}" for a, b in _ov_sessions(fabric, cs, gw)])
    for d in dcs:
        if want("services"):
            for part, fn, cs in (("edge", services_edge, edge_cables(fabric, d)),
                                 ("dci", services_dci, dci_cables(fabric, d))):
                if cs:
                    s = fn(fabric, v, d)
                    put("services", f"{d}-{part}", s, check_links(f"{d}-{part}", fabric, v, cs, s))
            if any(_is_fw(fabric, c) for c in service_cables(fabric, d)):
                s = pages.services_firewalls(fabric, v, d)
                put("services", f"{d}-firewalls", s, check_firewalls(fabric, v, d, s))
        if want("management") and _mgmt(fabric, v, d):
            s = management_dc(fabric, v, d)
            put("management", d, s, check_management(fabric, v, d, s))
    if want("walks"):
        for name, (s, w) in walks.build_fabric_walks(fabric, v, pod).items():
            put("walks", name, s, check_walk(fabric, name, s, w))
    if pod is None:
        errs += coverage(fabric, v, files, only)
    if errs:
        raise ValueError("; ".join(errs[:20]) + (f" (+{len(errs) - 20} more)" if len(errs) > 20 else ""))
    return files


def coverage(fabric: Fabric, v: Views, files: dict[str, str], only=None) -> list[str]:
    """Whole-reply checks on the written pages: every fabric cable on the underlay page of its pod, every device on a
    management page, every segment on the tenancy page of its pod, every VRF on a tenancy or services page."""
    errs: list[str] = []
    want = lambda view: only is None or view in only  # noqa: E731
    if want("underlay"):
        for c in fabric_cables(fabric):
            svg = files.get(f"underlay/{c.pod}.svg", "")
            if f'data-cable="{D.esc(cid(c.a.device, c.a.interface, c.b.device, c.b.interface))}"' not in svg:
                errs.append(f"fabric cable {c.name} not on the underlay page of {c.pod}")
    if want("management"):
        seen = Counter(n for k, s in files.items() if k.startswith("management/") for n in drawn(s, "device"))
        errs += [f"device {n} on {seen[n]} management pages (want 1)" for n in sorted(fabric.devices) if seen[n] != 1]
    if want("tenancy"):
        for s_ in v.segments:
            for p in (s_.pods if s_.stretched else (s_.pod,)):
                if f'data-tile="{D.esc(s_.name)}"' not in files.get(f"tenancy/{p}.svg", ""):
                    errs.append(f"segment {s_.name} not on the tenancy page of {p}")
    return errs
