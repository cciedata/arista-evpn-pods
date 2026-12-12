"""Topology pages of the four lab options (full lab, one switch, the DC1 path, the DC1 and DC2 paths).

The devices of a lab are the ones lab/fullab/bringup.py selects (cEOS switches and the ISP stand-ins) plus the lab's test
hosts; the page draws them in the style of diagrams.draw: tiers as bands, switch blocks with port tiles, one straight
line per cable. Every value on the page (role, AS, Loopback0, VTEP, management address, ports, speeds) is read from the
parsed Infrahub reply (diagrams.model, diagrams.views); only the test hosts and their cable come from the lab option.
The result also carries what the clickable page (diagrams.clickable) needs: per device and per cable facts.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from diagrams import draw as D
from diagrams.model import Fabric
from diagrams.pages import BAND_PAD, H_GAP, MARGIN, addr_lines, cable_speed, natural, speed_legend, wrap
from diagrams.views import LOOPBACK0, VTEP_LOOPBACK, Views

ROOT = Path(__file__).resolve().parent.parent
OPTION_TITLES = {"full": "full lab", "one-switch": "one switch", "dc1-path": "DC1 path",
                 "dc1-dc2-path": "DC1 and DC2 paths"}
ROW_OF = {"isp_router": 0, "edge": 1, "border_leaf": 2, "service_leaf": 2, "dmz": 2, "dci": 2, "super_spine": 3,
          "pod_spine": 4, "leaf": 5}
HOST_ROW = 6
BORDER_ORDER = ("border_leaf", "service_leaf", "dmz", "dci")
ROW_TITLE = {0: "ISP routers", 1: "Edge switches", 2: "Border pod", 3: "Super-spines", 4: "Pod spines", 5: "Leaves",
             6: "Test hosts"}
ROLE_WORD = {"isp_router": "ISP router", "dmz": "DMZ", "dci": "DCI"}
ROLE_PLURAL = {"border_leaf": "border leaves", "service_leaf": "service leaves", "dmz": "DMZ", "dci": "DCI"}
GAP = 190                 # room between two bands: where the cables run (small labs use SMALL_GAP)
SMALL_GAP = 110
SITE_GAP = 70
DCI_GAP = 190             # between the two ends of a DCI pair: the circuits run here
X0 = MARGIN + D.GUTTER + 24
Y0 = 134


@dataclass
class Lab:
    key: str
    title: str
    lab_name: str
    prefix: str                       # container name prefix, clab-<lab_name>-
    ceos: list[str]
    standins: dict[str, str]
    hosts: list[dict]                 # {name, pod, site, leaf, leaf_iface}
    host_iface: str


def lab_for(key: str, inv: dict) -> Lab:
    """The lab of option `key` ('full' is lab/fullab/bringup_lab.yml), selected as lab/fullab/bringup.py does."""
    from lab.fullab import bringup as U
    lab = U.load_lab() if key == "full" else U.load_lab(ROOT / "lab" / "options" / f"{key}.yml")
    sel = U.select_checked(inv, lab)
    hosts = U.test_hosts(inv, sel, lab)
    return Lab(key, OPTION_TITLES[key], lab["lab_name"], lab["container_prefix"].format(lab_name=lab["lab_name"]),
               list(sel["ceos"]), dict(sel["standins"]), hosts, lab["test_hosts"]["iface"])


@dataclass
class LabPage:
    lab: Lab
    svg: str
    switches: list[str]               # cEOS switches
    isp: list[str]                    # ISP routers (FRR)
    hosts: list[str]
    cables: list[tuple]               # (id, a, a port, b, b port, gbps or None, cable role)
    devices: dict[str, dict] = field(default_factory=dict)   # facts per device, for the clickable page
    boxes: dict[str, D.Box] = field(default_factory=dict)
    labels: list[tuple[str, tuple[float, float, float, float]]] = field(default_factory=list)
    lines: dict[str, tuple] = field(default_factory=dict)    # cable id -> (x1, y1, x2, y2)


def cable_id(a: str, ai: str, b: str, bi: str) -> str:
    return f"{a}|{ai}|{b}|{bi}"


def _spread(order: list[str], widths: dict, x0: float, span: float) -> dict[str, float]:
    step = span / len(order)
    return {n: x0 + step * i + (step - widths[n]) / 2 for i, n in enumerate(order)}


def _role_text(fabric: Fabric, n: str) -> str:
    r = fabric.devices[n].role or "-"
    return "ISP router (FRR in the lab)" if r == "isp_router" else ROLE_WORD.get(r, r.replace("_", " "))


def _lines(fabric: Fabric, v: Views, n: str) -> list[str]:
    out = [n, _role_text(fabric, n) + (f" · AS {v.asn[n]}" if v.asn.get(n) else "")] + addr_lines(v, n)
    if not any(t.startswith("Mgmt") for t in out):
        out.append("Mgmt not in Infrahub")
    return out


def _box_w(lines: list[str], nports: int) -> float:
    t = max([D.text_w(lines[0], 12)] + [D.text_w(x, 9.5) for x in lines[1:]]) + 28
    return max(t, nports * D.TILE_W + 16, 120)


def rect_of(b: D.Box) -> tuple[float, float, float, float]:
    """The block with its port tiles: (x0, y0, x1, y1)."""
    x0 = b.x - (D.TILE_W / 2 if b.left else 0)
    x1 = b.x + b.w + (D.TILE_W / 2 if b.right else 0)
    y0 = b.y - (D.TILE_H / 2 if b.top else 0)
    y1 = b.y + b.h + (D.TILE_H / 2 if b.bottom else 0)
    return x0, y0, x1, y1


def seg_hits_rect(p, q, r, eps: float = 0.5) -> bool:
    """Does the segment p-q pass through the inside of rect r (Liang-Barsky on the rect shrunk by eps)?"""
    x0, y0, x1, y1 = r[0] + eps, r[1] + eps, r[2] - eps, r[3] - eps
    dx, dy = q[0] - p[0], q[1] - p[1]
    t0, t1 = 0.0, 1.0
    for pp, qq in ((-dx, p[0] - x0), (dx, x1 - p[0]), (-dy, p[1] - y0), (dy, y1 - p[1])):
        if pp == 0:
            if qq < 0:
                return False
        else:
            t = qq / pp
            if pp < 0:
                if t > t1:
                    return False
                t0 = max(t0, t)
            else:
                if t < t0:
                    return False
                t1 = min(t1, t)
    return t0 < t1


def tile_rects(b: D.Box) -> list[tuple[str, tuple[float, float, float, float]]]:
    """Every port tile of the block: (port, (x0, y0, x1, y1))."""
    out = []
    for side in ("top", "bottom", "left", "right"):
        for p in getattr(b, side):
            px, py = b.port(p)
            r = {"top": (px - D.TILE_W / 2, py, px + D.TILE_W / 2, py + D.TILE_H),
                 "bottom": (px - D.TILE_W / 2, py - D.TILE_H, px + D.TILE_W / 2, py),
                 "left": (px, py - D.TILE_H / 2, px + D.TILE_W, py + D.TILE_H / 2),
                 "right": (px - D.TILE_W, py - D.TILE_H / 2, px, py + D.TILE_H / 2)}[side]
            out.append((p, r))
    return out


def problems(page: LabPage) -> list[str]:
    """Layout findings: a line through a block it does not belong to or through a label; blocks that overlap."""
    out = []
    names = list(page.boxes)
    for cid, (a, _ai, b, _bi, _g, _r) in ((c[0], c[1:]) for c in page.cables):
        p, q = page.lines[cid][:2], page.lines[cid][2:]
        for n in names:
            if n not in (a, b) and seg_hits_rect(p, q, rect_of(page.boxes[n])):
                out.append(f"cable {cid} passes through {n}")
        for what, r in page.labels:
            if seg_hits_rect(p, q, r):
                out.append(f"cable {cid} crosses the label {what}")
        for n in names:
            for port, r in tile_rects(page.boxes[n]):
                if seg_hits_rect(p, q, r, eps=1.0):
                    out.append(f"cable {cid} runs under the port tile {n} {port}")
    for what, r in page.labels:
        for n in names:
            rb = rect_of(page.boxes[n])
            if r[0] < rb[2] and rb[0] < r[2] and r[1] < rb[3] and rb[1] < r[3]:
                out.append(f"the label {what} overlaps {n}")
    for i, n in enumerate(names):
        for m in names[i + 1:]:
            ra, rb = rect_of(page.boxes[n]), rect_of(page.boxes[m])
            if ra[0] < rb[2] and rb[0] < ra[2] and ra[1] < rb[3] and rb[1] < ra[3]:
                out.append(f"{n} overlaps {m}")
    return out


def build(fabric: Fabric, v: Views, lab: Lab) -> LabPage:
    switches = list(lab.ceos)
    isp = sorted(lab.standins, key=natural)
    names = switches + isp
    missing = [n for n in names if n not in fabric.devices]
    if missing:
        raise ValueError(f"{lab.title}: not in the Infrahub reply: {missing}")
    for n in names:
        if fabric.devices[n].role not in ROW_OF:
            raise ValueError(f"{n}: role {fabric.devices[n].role} has no tier on the lab page")
    cables = [c for c in fabric.cables if c.a.device in names and c.b.device in names]
    cables.sort(key=lambda c: (natural(c.a.device), natural(c.a.interface)))
    host_names = [h["name"] for h in lab.hosts]
    for h in lab.hosts:
        if h["leaf"] not in names:
            raise ValueError(f"{h['name']}: its leaf {h['leaf']} is not in the lab")
    dev = fabric.devices
    row = {n: ROW_OF[dev[n].role] for n in names}
    row.update({h: HOST_ROW for h in host_names})
    sites = sorted({dev[n].site for n in names})
    site_of = {n: dev[n].site for n in names}
    for h in lab.hosts:
        site_of[h["name"]] = h["site"]

    # cable ends: (a, a port, b, b port, Cable or None, gbps)
    ends = []
    for c in cables:
        ends.append((c.a.device, c.a.interface, c.b.device, c.b.interface, c, cable_speed(v, c)))
    for h in lab.hosts:
        ends.append((h["name"], lab.host_iface, h["leaf"], h["leaf_iface"], None, v.speed.get((h["leaf"], h["leaf_iface"]))))
    ends.sort(key=lambda e: (natural(e[0]), natural(e[1])))

    # same-row cables are the DCI circuits between the two DCs
    side_ports: dict[str, dict[str, list]] = {n: {"left": [], "right": []} for n in names}
    vert: dict[str, dict[str, list]] = {n: {"up": [], "down": []} for n in names + host_names}
    cross: list[tuple[str, str]] = []
    for a, ai, b, bi, _c, _g in ends:
        if row[a] == row[b]:
            if site_of[a] == site_of[b]:
                raise ValueError(f"cable {a} {ai} - {b} {bi}: two devices of one tier in one DC")
            if sites.index(site_of[a]) > sites.index(site_of[b]):
                a, ai, b, bi = b, bi, a, ai
            side_ports[a]["right"].append((ai, b))
            side_ports[b]["left"].append((bi, a))
            if (a, b) not in cross:
                cross.append((a, b))
        elif row[a] < row[b]:
            vert[a]["down"].append((ai, b))
            vert[b]["up"].append((bi, a))
        else:
            vert[b]["down"].append((bi, a))
            vert[a]["up"].append((ai, b))

    lines = {n: _lines(fabric, v, n) for n in names}
    for h in lab.hosts:
        lines[h["name"]] = [h["name"], "lab test host", f"{lab.host_iface} to {h['leaf']} {h['leaf_iface']}",
                            "Mgmt not in Infrahub"]
    widths, heights = {}, {}
    for n in names + host_names:
        nv = max(len(vert[n]["up"]), len(vert[n]["down"]))
        widths[n] = _box_w(lines[n], nv)
        heights[n] = D.box_h(len(lines[n]))
        if n in side_ports:
            for s in ("left", "right"):
                if side_ports[n][s]:
                    widths[n] += D.TILE_W / 2
            ns = max(len(side_ports[n]["left"]), len(side_ports[n]["right"]))
            heights[n] = max(heights[n], ns * D.TILE_H + 24)
    widths.update({h: max(widths[h], 150) for h in host_names})

    # ---- x: DC columns, the DCI pairs between the two DCs
    dci_pair = {n for ab in cross for n in ab}
    if len(sites) > 2 and cross:
        raise ValueError("the lab page draws DCI circuits between two DCs only")
    members: dict[tuple[str, int], list[str]] = {}
    for n in names:
        if n not in dci_pair:
            members.setdefault((site_of[n], row[n]), []).append(n)

    cabled = {e[0] for e in ends} | {e[2] for e in ends}

    def order_key(n):
        r = dev[n].role
        return (BORDER_ORDER.index(r) if row[n] == 2 else 0, dev[n].pod or "", natural(n))
    for k in members:
        members[k].sort(key=order_key)
        # switches with no cable in the lab go to the outer edge of their DC, clear of the cables that fan across it
        loose = [m for m in members[k] if m not in cabled]
        rest = [m for m in members[k] if m in cabled]
        members[k] = loose + rest if sites.index(k[0]) == 0 else rest + loose
    xs: dict[str, float] = {}
    site_x: dict[str, tuple[float, float]] = {}
    x = X0
    center_at = None
    for i, s in enumerate(sites):
        span = 300.0
        for (ss, _r), ms in members.items():
            if ss == s:
                span = max(span, len(ms) * (max(widths[m] for m in ms) + H_GAP))
        for (ss, _r), ms in members.items():
            if ss == s:
                pitch = max(widths[m] for m in ms) + H_GAP + 30
                if len(ms) * pitch < 0.6 * span:       # a sparse tier (edge, ISP): its blocks stay together, centred
                    xs.update(_spread(ms, widths, x + (span - len(ms) * pitch) / 2, len(ms) * pitch))
                else:
                    xs.update(_spread(ms, widths, x, span))
        site_x[s] = (x, x + span)
        x += span + SITE_GAP
        if i == 0 and cross:
            center_at = x
            comps = sorted(cross, key=lambda ab: natural(ab[0]))
            for a, b in comps:
                xs[a] = x
                xs[b] = x + widths[a] + DCI_GAP
                x += widths[a] + DCI_GAP + widths[b] + SITE_GAP
    right_edge = x - SITE_GAP
    # hosts sit under their leaf
    for h in lab.hosts:
        xs[h["name"]] = xs[h["leaf"]] + widths[h["leaf"]] / 2 - widths[h["name"]] / 2

    # ---- y: one band per tier present
    present = sorted({row[n] for n in names + host_names})
    row_h = {r: max(heights[n] for n in names + host_names if row[n] == r) for r in present}
    note_h = {r: 0 for r in present}
    ys, band_top, y = {}, {}, Y0 + BAND_PAD + 16
    for r in present:
        ys[r] = y
        band_top[r] = y - BAND_PAD - 16
        y += row_h[r] + note_h[r] + 2 * BAND_PAD + 16 + (GAP if len(names) > 20 else SMALL_GAP)
    bottom = max(ys[r] + row_h[r] + note_h[r] + BAND_PAD for r in present)

    fills = {n: D.role_fill(dev[n].role) for n in names}
    fills.update({h: D.role_fill("host") for h in host_names})
    boxes: dict[str, D.Box] = {}
    for n in names + host_names:
        boxes[n] = D.Box(n, xs[n], ys[row[n]], widths[n], fills[n], lines[n], h=row_h[row[n]])
    cx = lambda m: boxes[m].x + boxes[m].w / 2  # noqa: E731
    for n, b in boxes.items():
        b.top = [p for p, _m in sorted(vert[n]["up"], key=lambda t: (cx(t[1]), natural(t[0])))]
        b.bottom = [p for p, _m in sorted(vert[n]["down"], key=lambda t: (cx(t[1]), natural(t[0])))]
        if n in side_ports:
            b.left = [p for p, _m in sorted(side_ports[n]["left"], key=lambda t: natural(t[0]))]
            b.right = [p for p, _m in sorted(side_ports[n]["right"], key=lambda t: natural(t[0]))]

    page_w = max(right_edge + MARGIN + 40, 1000)
    body: list[str] = []
    labels: list[tuple[str, tuple]] = []
    # site headings
    for s in sites:
        n_sw = sum(1 for n in names if site_of[n] == s)
        sx0, sx1 = site_x[s]
        mid = (sx0 + sx1) / 2
        body.append(f'<text x="{mid:.1f}" y="106" font-size="15" font-weight="700" fill="{D.INK}" '
                    f'text-anchor="middle">{D.esc(s)}</text>')
        w_ = D.text_w(s, 15)
        labels.append((s, (mid - w_ / 2, 92, mid + w_ / 2, 110)))
    # bands
    for r in present:
        ms = [n for n in names + host_names if row[n] == r]
        if r == HOST_ROW:
            ttl = [ROW_TITLE[r], "green: not in Infrahub"]
        else:
            per = " · ".join(f"{s}: {sum(1 for n in ms if site_of[n] == s)}" for s in sites)
            ttl = [ROW_TITLE[r], per]
            if r == 2:
                have = [ROLE_PLURAL[k] for k in BORDER_ORDER if any(dev[n].role == k for n in ms)]
                ttl += wrap(", ".join(have), D.GUTTER - 30, 10)
            asns = {v.asn.get(n) for n in ms}
            if len(asns) == 1 and len(ms) > 1 and None not in asns:
                ttl.append(f"AS {asns.pop()}")
        body += D.band(MARGIN, band_top[r], page_w - 2 * MARGIN, row_h[r] + note_h[r] + 2 * BAND_PAD + 16, ttl,
                       fill=D.band_fill(["host" if n in host_names else dev[n].role for n in ms]))
        ty0 = band_top[r] + (row_h[r] + note_h[r] + 2 * BAND_PAD + 16) / 2 - (len(ttl) - 1) * 7.5 - 8
        labels.append((f"band {ROW_TITLE[r]}", (MARGIN + 12, ty0, MARGIN + 16 + max(D.text_w(t, 11.5) for t in ttl),
                                                ty0 + 15 * len(ttl) + 6)))
    # pod panels over spines, leaves and hosts
    pods: dict[str, list[str]] = {}
    for n in names + host_names:
        if row[n] in (4, 5, 6):
            pods.setdefault(dev[n].pod if n in dev and n in names else
                            next(h["pod"] for h in lab.hosts if h["name"] == n), []).append(n)
    pod_rects = {}
    for pod, ms in sorted(pods.items()):
        x0 = min(boxes[m].x for m in ms) - 22
        x1 = max(boxes[m].x + boxes[m].w for m in ms) + 22
        top = min(boxes[m].y for m in ms) - 36
        bot = (ys[HOST_ROW] if HOST_ROW in ys else max(boxes[m].y for m in ms)) + row_h.get(HOST_ROW, 0) + 46
        n_sp = sum(1 for m in ms if m in dev and dev[m].role == "pod_spine")
        n_lf = sum(1 for m in ms if m in dev and dev[m].role == "leaf")
        sub = ", ".join(x for x in (f"{n_sp} pod spine{'s' if n_sp != 1 else ''}" if n_sp else "",
                                    f"{n_lf} leaf" if n_lf == 1 else f"{n_lf} leaves" if n_lf else "") if x)
        body += D.panel(x0, top, x1 - x0, bot - top, pod, D.GROUP, sub=sub)
        pod_rects[pod] = (x0, top, x1, bot)
        lw = max(D.text_w(pod, 11), D.text_w(sub, 9.5))
        labels.append((f"pod {pod}", (x0 + 10, bot - 36, x0 + 14 + lw, bot - 3)))
    # leaf pairs and other pairs drawn dashed
    pair_drawn = False
    for pname, mem in sorted(v.pairs.items()):
        if all(m in boxes for m in mem) and len({row[m] for m in mem}) == 1 and len(mem) > 1:
            ms = sorted(mem, key=lambda m: boxes[m].x)
            lo, hi = boxes[ms[0]], boxes[ms[-1]]
            if any(lo.x < boxes[o].x < hi.x for o in boxes if o not in ms and row[o] == row[ms[0]]):
                continue
            x0 = lo.x - 10 - (34 if ms[0] not in cabled else 0)
            x1 = hi.x + hi.w + 10 + (34 if ms[-1] not in cabled else 0)
            y0 = lo.y - D.TILE_H / 2 - 8
            y1 = lo.y + lo.h + D.TILE_H / 2 + 8 + (note_h[row[ms[0]]] if any(m not in cabled for m in ms) else 0)
            body.append(f'<rect x="{x0:.1f}" y="{y0:.1f}" width="{x1 - x0:.1f}" height="{y1 - y0:.1f}" rx="6" '
                        f'fill="none" stroke="{D.PAIR}" stroke-width="1.6" stroke-dasharray="6 4"/>')
            pair_drawn = True
    # cables
    page_lines = {}
    cable_rows = []
    for a, ai, b, bi, c, g in ends:
        pa, pb = boxes[a].port(ai), boxes[b].port(bi)
        cid = cable_id(a, ai, b, bi)
        page_lines[cid] = (pa[0], pa[1], pb[0], pb[1])
        w = D.speed_width(g)
        vis = D.cable(pa, pb, colour=D.cable_colour(D.cable_role(c.a.role, c.b.role) if c else "host"),
                      width=w).replace("<line ", '<line class="vis" ', 1)
        hit = D.cable(pa, pb, colour="#000000", width=max(14, w + 10)).replace(
            "<line ", '<line class="hit" stroke-opacity="0" ', 1)
        body.append(f'<g class="cable" data-cable="{D.esc(cid)}">{vis}{hit}</g>')
        role = c.a.role if c else "lab host"
        cable_rows.append((cid, a, ai, b, bi, g, role))
    # DCI labels
    for a, b in cross:
        ba, bb = boxes[a], boxes[b]
        ys_ = [ba.port(p)[1] for p in ba.right]
        xm = (ba.x + ba.w + D.TILE_W / 2 + bb.x - D.TILE_W / 2) / 2
        g = next(e[5] for e in ends if e[0] == a and e[2] == b)
        t = f"DCI circuits · {len(ba.right)}" + (f" × {g}G" if g else "")
        ty = min(ys_) - 10
        body.append(f'<text x="{xm:.1f}" y="{ty:.1f}" font-size="9.5" fill="{D.MUTED}" text-anchor="middle">'
                    f'{D.esc(t)}</text>')
        w_ = D.text_w(t, 9.5)
        labels.append((t, (xm - w_ / 2, ty - 10, xm + w_ / 2, ty + 3)))
    away: dict[str, str] = {}
    for n in sorted(boxes, key=natural):
        body += boxes[n].svg()

    # legend: only the kinds drawn
    sp_rows, sp_note = speed_legend(v, fabric, cables, names)
    have = {r[0] for r in sp_rows}
    for e in ends:
        if e[4] is None and e[5] is not None and f"speed:{e[5]}" not in have:
            sp_rows.append((f"speed:{e[5]}", f"{e[5]}G cable"))
            have.add(f"speed:{e[5]}")
    sp_rows.sort(key=lambda r: (not r[0].split(":")[1], -int(r[0].split(":")[1] or 0)))
    roles_drawn = {dev[n].role for n in names} | ({"host"} if host_names else set())
    cab_roles = {D.cable_role(e[4].a.role, e[4].b.role) if e[4] else "host" for e in ends}
    items = D.role_items(roles_drawn, labels={"isp_router": "ISP router (FRR in the lab)",
                                              "host": "lab test host (not in Infrahub)"})
    items += [("port", "port (Ethernet prefix dropped)"), *sp_rows, *D.cable_items(cab_roles)]
    if pair_drawn:
        items.append(("pair", "switch pair (shared Ethernet segment)"))
    if pods:
        items.append(("panel", "pod"))
    y_key = bottom + 40
    key, key_h = D.key_strip(MARGIN, y_key, page_w - 2 * MARGIN, items, note=sp_note)
    body += key
    page_h = y_key + key_h + 60
    n_cab = len(ends)
    sub = (f"{len(switches)} switch{'es' if len(switches) != 1 else ''}"
           + (f", {len(isp)} ISP router{'s' if len(isp) != 1 else ''}" if isp else "")
           + f", {len(host_names)} test host{'s' if len(host_names) != 1 else ''}, {n_cab} cable"
           + ("s" if n_cab != 1 else "") + "; line weight shows the port speed")
    svg = D.page(page_w, page_h, f"Lab · {lab.title}", sub, body,
                 "Generated from Infrahub: devices, cables, autonomous systems and IP addresses as stored there; "
                 "the test hosts and their cables come from the lab option, the ISP routers are FRR containers."
                 + ("" if lab.key == "full" else " Only cables between the devices shown are drawn."))

    # facts per device for the clickable page
    info: dict[str, dict] = {}
    for n in names + host_names:
        is_host = n in host_names
        kind = "host" if is_host else "isp" if dev[n].role == "isp_router" else "switch"
        strip = lambda a: a[:-3] if a.endswith("/32") else a  # noqa: E731
        info[n] = {
            "name": n, "kind": kind,
            "role": "lab test host" if is_host else _role_text(fabric, n),
            "site": site_of[n], "pod": (dev[n].pod if not is_host else next(h["pod"] for h in lab.hosts if h["name"] == n)),
            "asn": None if is_host else v.asn.get(n),
            "lo0": [] if is_host else [strip(a) for a in v.addr(n, LOOPBACK0)],
            "vtep": [] if is_host else [strip(a) for a in v.addr(n, VTEP_LOOPBACK)],
            "mgmt": [] if is_host else list(v.addr(n, "Management1")),
            "away": away.get(n, ""),
            "cables": [{"id": cid, "local": ai if n == a else bi, "peer": b if n == a else a,
                        "peer_port": bi if n == a else ai, "gbps": g, "role": r}
                       for cid, a, ai, b, bi, g, r in cable_rows if n in (a, b)],
        }
    return LabPage(lab, svg, switches, isp, host_names, [(cid, a, ai, b, bi, g, r) for cid, a, ai, b, bi, g, r in cable_rows],
                   info, boxes, labels, page_lines)
