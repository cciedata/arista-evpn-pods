"""Fixed-grid SVG drawing in the style of a vendor design guide: devices as solid blocks with their ports as tiles on
the block edge, tiers as horizontal bands, groups as tinted panels, every cable a straight line from port to port,
and the addressing beside the drawing as a table.

Pure: page functions take the parsed fabric (diagrams.model) and views (diagrams.views) and return SVG text. No
auto-layout: every position is computed on a fixed grid from the order of the data, so the same reply always gives
the same page.
"""
from __future__ import annotations

import html
from dataclasses import dataclass, field

FONT = "Inter, Lato, 'Liberation Sans', Arial, sans-serif"
CHAR_W = 0.58                      # average glyph width as a share of the font size (layout estimate)

# Palette: one colour per kind of thing, used the same way on every page.
INK = "#1f2933"                    # titles and table text
MUTED = "#5f6b7a"                  # secondary text
LINE = "#5e5e5e"                   # cables
SWITCH = "#315796"                 # Arista switch in the unit drawn
SWITCH_OTHER = "#7d93b8"           # Arista switch owned by another pod, drawn for its links only
FIREWALL = "#a23b2a"               # firewall (stand-in in the lab)
HOST = "#2f7d32"

# Role palette: block fill by device role, band tints from the same colours, cable colour by interface role.
# White text sits on every ROLE_FILL colour at contrast >= 4.5:1 (tests/test_lab_pages.py checks it).
ROLE_FILL = {
    "super_spine": "#1f3a68",        # navy
    "pod_spine": "#315796",          # Arista blue
    "leaf": "#0f7c8c",               # teal
    "border_leaf": "#5b3fa0",        # purple
    "service_leaf": "#7b4fb8",       # violet
    "dci": "#6d4c41",                # brown
    "edge": "#b4561a",               # burnt orange
    "dmz": "#8a6d1d",                # olive gold
    "firewall": "#b3261e",           # red
    "isp_router": "#546170",         # slate
    "host": "#2e7d32",               # lab test host, green
}
FADED = 0.6                          # a device of another pod, drawn only for its links
ABSENT = 0.45                        # in the design, not in the lab
CABLE_FILL = {
    "fabric": "#5e5e5e",             # grey
    "dci_circuit": "#6d4c41",        # brown
    "upstream": "#b4561a",           # orange
    "peering": "#7b4fb8",            # violet
    "access": "#2e7d32",             # servers and lab hosts, green
    "host": "#2e7d32",
}
ROLE_LABEL = {"isp_router": "ISP router", "dmz": "DMZ switch", "dci": "DCI router", "host": "lab test host",
              "firewall": "firewall", "edge": "edge router"}
CABLE_LABEL = {"fabric": "fabric cable", "dci_circuit": "DCI circuit", "upstream": "upstream to ISP",
               "peering": "peering", "access": "server / host link", "host": "server / host link"}


def _rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _hex(c) -> str:
    return "#%02x%02x%02x" % tuple(max(0, min(255, round(x))) for x in c)


def tint(hexcol: str, white_share: float) -> str:
    """The colour mixed with white: white_share 0.9 is 90% white."""
    return _hex(255 * white_share + c * (1 - white_share) for c in _rgb(hexcol))


def role_fill(role: str | None, alpha: float = 1.0) -> str:
    """Block colour for a device role; alpha < 1 gives the same colour as it looks on a white page at that opacity."""
    base = ROLE_FILL.get(role or "", SWITCH)
    return base if alpha >= 1 else tint(base, 1 - alpha)


def band_fill(roles) -> str:
    """Tint of a tier band: the colour of the role most devices in the tier have."""
    roles = [r for r in roles if r in ROLE_FILL]
    if not roles:
        return GROUP
    return tint(ROLE_FILL[max(sorted(set(roles)), key=roles.count)], 0.9)


def cable_colour(role: str | None) -> str:
    return CABLE_FILL.get(role or "", LINE)


def cable_role(a_role: str | None, b_role: str | None) -> str:
    """The role a cable is drawn in: the end role that is not plain fabric wins (a DCI circuit, an upstream, ...)."""
    for r in (a_role, b_role):
        if r and r != "fabric" and r in CABLE_FILL:
            return r
    return "fabric"


def _lum(h: str) -> float:
    f = lambda c: c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4  # noqa: E731
    r, g, b = (f(x / 255) for x in _rgb(h))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
    la, lb = sorted((_lum(a), _lum(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


DARK_TEXT = "#0b0f14"


def text_on(fill: str, opacity: float = 1.0) -> str:
    """White text, unless the fill (as it looks on a white page) reads better with near-black."""
    seen = tint(fill, 1 - opacity) if opacity < 1 else fill
    return "#ffffff" if contrast("#ffffff", seen) >= contrast(DARK_TEXT, seen) else DARK_TEXT


def role_items(roles, labels: dict | None = None, faded=(), absent=(),
               absent_text: str = "not in the lab yet",
               faded_text: str = "of another pod, drawn for its links") -> list[tuple[str, str]]:
    """Legend rows (one per role present): roles in `faded` are drawn at 60% (another pod), in `absent` at 45%."""
    labels = {**ROLE_LABEL, **(labels or {})}
    order = list(ROLE_FILL)
    out = []
    for r in sorted(set(roles), key=lambda r: order.index(r) if r in order else 99):
        t = labels.get(r, (r or "-").replace("_", " "))
        out.append((f"role:{r}", t))
    for r in sorted(set(faded), key=lambda r: order.index(r) if r in order else 99):
        out.append((f"role:{r}:{FADED}", f"{labels.get(r, (r or '-').replace('_', ' '))} {faded_text}"))
    for r in sorted(set(absent), key=lambda r: order.index(r) if r in order else 99):
        out.append((f"role:{r}:{ABSENT}:absent", f"{labels.get(r, (r or '-').replace('_', ' '))}, in the design, "
                    f"{absent_text}"))
    return out


def cable_items(roles) -> list[tuple[str, str]]:
    """Legend rows for the cable colours present; none when the page has only plain fabric cables."""
    roles = {cable_role(r, None) if r != "lab host" else "host" for r in roles}
    if roles <= {"fabric"}:
        return []
    return [(f"cablerole:{r}", CABLE_LABEL[r]) for r in CABLE_FILL if r in roles and
            not (r == "host" and "access" in roles)]


PORT_FILL = "#ffffff"
PORT_EDGE = "#5e5e5e"
PAGE = "#ffffff"
PANEL = "#f2f3f5"                  # site / band
GROUP = "#dfe3e8"                  # pod, pair or tier group inside a band
PAIR = "#cc4e00"                   # dashed outline: a switch pair sharing an Ethernet segment (ESI) or a firewall pair
RULE = "#c9ced6"

TILE_W, TILE_H = 40, 16            # one port tile
BOX_H = 52                         # device block height
PAD = 12


def esc(t) -> str:
    return html.escape(str(t), quote=True)


def text_w(t: str, size: float) -> float:
    return len(t) * size * CHAR_W


def short_port(name: str) -> str:
    """Ethernet49/1 -> 49/1, Management1 -> Ma1; other names (eth1) unchanged."""
    if name.startswith("Ethernet"):
        return name[len("Ethernet"):]
    if name.startswith("Management"):
        return "Ma" + name[len("Management"):]
    return name


@dataclass
class Box:
    """A device block. Ports are placed on a side in the order given; their centres are known once placed."""
    name: str
    x: float
    y: float
    w: float
    fill: str
    lines: list[str] = field(default_factory=list)
    top: list[str] = field(default_factory=list)
    bottom: list[str] = field(default_factory=list)
    left: list[str] = field(default_factory=list)
    right: list[str] = field(default_factory=list)
    h: float = BOX_H
    opacity: float = 1.0           # 1 solid; less for a device of another pod or one not in the lab
    pitch: float = TILE_W          # distance between two tiles on the top or bottom edge (room for notes)
    notes: dict = field(default_factory=dict)   # port -> text lines set beside its tile, inside the block

    def _row(self, ports: list[str]) -> float:
        """Left x of the first tile of a row of ports on the top or bottom edge."""
        return self.x + (self.w - len(ports) * self.pitch) / 2 + (self.pitch - TILE_W) / 2

    def _note_lines(self, ports: list[str]) -> int:
        return max((len(self.notes.get(p, ())) for p in ports), default=0)

    @property
    def pad_top(self) -> float:
        n = self._note_lines(self.top)
        return TILE_H / 2 + 6 + 11 * n if n else 0

    @property
    def pad_bottom(self) -> float:
        n = self._note_lines(self.bottom)
        return TILE_H / 2 + 6 + 11 * n if n else 0

    def port(self, intf: str) -> tuple[float, float]:
        """Where a cable meets the tile of `intf` (the outer edge centre)."""
        for side, ports in (("top", self.top), ("bottom", self.bottom), ("left", self.left), ("right", self.right)):
            if intf in ports:
                i = ports.index(intf)
                if side in ("top", "bottom"):
                    cx = self._row(ports) + i * self.pitch + TILE_W / 2
                    return (cx, self.y - TILE_H / 2) if side == "top" else (cx, self.y + self.h + TILE_H / 2)
                y0 = self.y + (self.h - len(ports) * TILE_H) / 2
                cy = y0 + i * TILE_H + TILE_H / 2
                return (self.x - TILE_W / 2, cy) if side == "left" else (self.x + self.w + TILE_W / 2, cy)
        raise KeyError(f"{self.name}: no port {intf} placed")

    def svg(self) -> list[str]:
        op = f' fill-opacity="{self.opacity:g}"' if self.opacity < 1 else ""
        ink = text_on(self.fill, self.opacity)
        out = [f'<g class="device" data-name="{esc(self.name)}">',
               f'<rect x="{self.x:.1f}" y="{self.y:.1f}" width="{self.w:.1f}" height="{self.h:.1f}" rx="3" '
               f'fill="{self.fill}"{op} filter="url(#lift)"/>']
        n = len(self.lines)
        first = self.y + self.h / 2 + (self.pad_top - self.pad_bottom) / 2 - (n - 1) * 7 + 4
        cx = self.x + self.w / 2 + (TILE_W / 4 if self.left else 0) - (TILE_W / 4 if self.right else 0)
        for i, t in enumerate(self.lines):
            size, weight = (12, 700) if i == 0 else (9.5, 400)
            out.append(f'<text x="{cx:.1f}" y="{first + i * 14:.1f}" font-size="{size}" '
                       f'font-weight="{weight}" fill="{ink}" text-anchor="middle">{esc(t)}</text>')
        for side, ports in (("top", self.top), ("bottom", self.bottom)):
            x0 = self._row(ports)
            ty = self.y - TILE_H / 2 if side == "top" else self.y + self.h - TILE_H / 2
            for i, p in enumerate(ports):
                out += tile(x0 + i * self.pitch, ty, short_port(p))
                tx_c = x0 + i * self.pitch + TILE_W / 2
                ls = self.notes.get(p, ())
                for k, t in enumerate(ls):
                    ny = (self.y + TILE_H / 2 + 11 + k * 11) if side == "top" else \
                         (self.y + self.h - TILE_H / 2 - 6 - (len(ls) - 1 - k) * 11)
                    out.append(f'<text x="{tx_c:.1f}" y="{ny:.1f}" font-size="8.5" fill="{ink}" '
                               f'text-anchor="middle">{esc(t)}</text>')
        for side, ports in (("left", self.left), ("right", self.right)):
            y0 = self.y + (self.h - len(ports) * TILE_H) / 2
            tx = self.x - TILE_W / 2 if side == "left" else self.x + self.w - TILE_W / 2
            for i, p in enumerate(ports):
                out += tile(tx, y0 + i * TILE_H, short_port(p))
        out.append("</g>")
        return out


SPEED_WIDTH = ((400, 3.6), (100, 2.0), (25, 1.0))   # line weight by port speed, Gb/s


def speed_width(gbps: int | None) -> float:
    """Line weight for a cable of this speed; an unknown speed is the thinnest line."""
    if gbps is None:
        return 0.9
    for g, w in SPEED_WIDTH:
        if gbps >= g:
            return w
    return SPEED_WIDTH[-1][1]


def tile(x: float, y: float, label: str) -> list[str]:
    size = 8.5 if len(label) <= 5 else 7.5
    return [f'<rect x="{x:.1f}" y="{y:.1f}" width="{TILE_W}" height="{TILE_H}" fill="{PORT_FILL}" '
            f'stroke="{PORT_EDGE}" stroke-width="0.8"/>',
            f'<text x="{x + TILE_W / 2:.1f}" y="{y + 11.5:.1f}" font-size="{size}" fill="{INK}" '
            f'text-anchor="middle">{esc(label)}</text>']


def panel(x, y, w, h, label: str = "", fill: str = GROUP, dashed: bool = False, stroke: str | None = None,
          align: str = "left", sub: str = "", label_at: str = "bottom") -> list[str]:
    st = f' stroke="{stroke}" stroke-width="2" stroke-dasharray="7 5"' if dashed else ""
    out = [f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="8" fill="{fill}"{st}/>']
    if label:   # at the bottom by default: cables arrive from above and would cross a top label
        tx, anchor = (x + 12, "start") if align == "left" else (x + w / 2, "middle")
        ly = y + 18 if label_at == "top" else y + h - (22 if sub else 9)
        out.append(f'<text x="{tx:.1f}" y="{ly:.1f}" font-size="11" font-weight="700" fill="{MUTED}" '
                   f'text-anchor="{anchor}">{esc(label)}</text>')
        if sub:
            out.append(f'<text x="{tx:.1f}" y="{ly + 13:.1f}" font-size="9.5" fill="{MUTED}" '
                       f'text-anchor="{anchor}">{esc(sub)}</text>')
    return out


GUTTER = 190     # left column of each band: the band's title


def band(x: float, y: float, w: float, h: float, lines: list[str], dashed: bool = False,
         fill: str = PANEL) -> list[str]:
    """A full-width tier band; its title sits in the left gutter, where no cable runs."""
    st = f' stroke="{MUTED}" stroke-width="1.5" stroke-dasharray="7 5"' if dashed else ""
    out = [f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="8" fill="{fill}"{st}/>']
    ty = y + h / 2 - (len(lines) - 1) * 7.5 + 4
    for i, s in enumerate(lines):
        out.append(f'<text x="{x + 16:.1f}" y="{ty + i * 15:.1f}" font-size="{11.5 if i == 0 else 10}" '
                   f'font-weight="{700 if i == 0 else 400}" fill="{INK if i == 0 else MUTED}">{esc(s)}</text>')
    return out


SESSION = "#c2255c"                # EVPN session between two loopbacks (dashed)
SESSION_GW = "#1f2933"             # EVPN gateway session between the two DCs (dashed, heavier)


def cable_g(kind: str, ident: str, a, b, **kw) -> str:
    """A cable or session line wrapped so a page check can count it: kind cable|session|link."""
    return f'<g class="{kind}" data-{kind}="{esc(ident)}">{cable(a, b, **kw)}</g>'


def cable(a: tuple[float, float], b: tuple[float, float], colour: str = LINE, width: float = 1.4,
          dashed: bool = False) -> str:
    d = ' stroke-dasharray="5 4"' if dashed else ""
    return (f'<line x1="{a[0]:.1f}" y1="{a[1]:.1f}" x2="{b[0]:.1f}" y2="{b[1]:.1f}" stroke="{colour}" '
            f'stroke-width="{width}"{d} stroke-linecap="round"/>')


def table(x: float, y: float, head: list[str], rows: list[list[str]], title: str = "",
          size: float = 9.5) -> tuple[list[str], float, float]:
    """A plain ruled table; returns (svg, width, height). Column widths from the longest cell."""
    widths = [max(text_w(str(c), size) for c in [h] + [r[i] for r in rows]) + 16 for i, h in enumerate(head)]
    rh = size + 9
    out: list[str] = []
    cy = y
    if title:
        out.append(f'<text x="{x:.1f}" y="{cy + 12:.1f}" font-size="11" font-weight="700" fill="{INK}">'
                   f'{esc(title)}</text>')
        cy += 20
    w = sum(widths)
    out.append(f'<rect x="{x:.1f}" y="{cy:.1f}" width="{w:.1f}" height="{rh:.1f}" fill="{GROUP}"/>')
    for r_i, row in enumerate([head] + rows):
        cx = x
        ty = cy + r_i * rh + rh - 6
        for i, cell in enumerate(row):
            weight = 700 if r_i == 0 else 400
            out.append(f'<text x="{cx + 8:.1f}" y="{ty:.1f}" font-size="{size}" font-weight="{weight}" '
                       f'fill="{INK}">{esc(cell)}</text>')
            cx += widths[i]
        out.append(f'<line x1="{x:.1f}" y1="{cy + (r_i + 1) * rh:.1f}" x2="{x + w:.1f}" '
                   f'y2="{cy + (r_i + 1) * rh:.1f}" stroke="{RULE}" stroke-width="0.8"/>')
    h = cy - y + (len(rows) + 1) * rh
    return out, w, h


def box_h(n_lines: int) -> float:
    """Block height for a name plus n-1 detail lines, clear of the port tiles on both edges."""
    return max(BOX_H, 34 + 14 * n_lines)


def key_strip(x: float, y: float, w: float, items: list[tuple[str, str]], note: str = "") -> tuple[list[str], float]:
    """The legend as one ruled strip under the drawing, items left to right, wrapping at width w."""
    out: list[str] = [f'<line x1="{x:.1f}" y1="{y:.1f}" x2="{x + w:.1f}" y2="{y:.1f}" stroke="{RULE}"/>']
    cx, cy = x, y + 16
    for kind, t in items:
        iw = 40 + text_w(t, 9.5) + 34
        if cx + iw > x + w and cx > x:
            cx, cy = x, cy + 24
        sub, _h = legend(cx, cy - 22, [(kind, t)], title=False)
        out += sub
        cx += iw
    cy += 24
    if note:
        out.append(f'<text x="{x:.1f}" y="{cy + 8:.1f}" font-size="9.5" fill="{MUTED}">{esc(note)}</text>')
        cy += 18
    return out, cy - y


def legend(x: float, y: float, items: list[tuple[str, str]], title: bool = True) -> tuple[list[str], float]:
    """items: (kind, text); kind in switch, other, firewall, cable, pair, panel."""
    out = [f'<text x="{x:.1f}" y="{y + 12:.1f}" font-size="11" font-weight="700" fill="{INK}">Legend</text>'] if title else []
    cy = y + 22
    for kind, t in items:
        if kind.startswith("role:"):
            _r, role, *rest = kind.split(":")
            alpha = float(rest[0]) if rest else 1.0
            st = f' stroke="{INK}" stroke-width="1" stroke-dasharray="4 3"' if "absent" in rest else ""
            out.append(f'<rect x="{x:.1f}" y="{cy:.1f}" width="26" height="14" rx="2" fill="{role_fill(role, alpha)}"{st}/>')
        elif kind.startswith("cablerole:"):
            out.append(cable((x, cy + 7), (x + 26, cy + 7), colour=cable_colour(kind.split(":", 1)[1]), width=2.4))
        elif kind in ("switch", "other", "firewall", "host"):
            fill = {"switch": SWITCH, "other": SWITCH_OTHER, "firewall": FIREWALL, "host": HOST}[kind]
            out.append(f'<rect x="{x:.1f}" y="{cy:.1f}" width="26" height="14" rx="2" fill="{fill}"/>')
        elif kind.startswith("port"):
            out += tile(x - 7, cy - 1, kind.split(":", 1)[1] if ":" in kind else "49/1")
        elif kind == "cable":
            out.append(cable((x, cy + 7), (x + 26, cy + 7)))
        elif kind.startswith("speed:"):
            g, *rest = kind.split(":", 2)[1:]       # speed:<G>[:<cable role>]
            out.append(cable((x, cy + 7), (x + 26, cy + 7), colour=cable_colour(rest[0]) if rest else LINE,
                             width=speed_width(int(g) if g and g != "None" else None), dashed=not g or g == "None"))
        elif kind in ("session", "sessiongw"):
            out.append(cable((x, cy + 7), (x + 26, cy + 7), colour=SESSION if kind == "session" else SESSION_GW,
                             width=1.8 if kind == "session" else 2.6, dashed=True))
        elif kind == "pair":
            out.append(f'<rect x="{x:.1f}" y="{cy:.1f}" width="26" height="14" rx="3" fill="none" stroke="{PAIR}" '
                       f'stroke-width="2" stroke-dasharray="5 3"/>')
        elif kind == "panel":
            out.append(f'<rect x="{x:.1f}" y="{cy:.1f}" width="26" height="14" rx="3" fill="{GROUP}"/>')
        elif kind == "pairpanel":
            out.append(f'<rect x="{x:.1f}" y="{cy:.1f}" width="26" height="14" rx="3" fill="{PANEL}" '
                       f'stroke="{RULE}"/>')
        elif kind == "dashed":
            out.append(f'<rect x="{x:.1f}" y="{cy:.1f}" width="26" height="14" rx="3" fill="{PANEL}" '
                       f'stroke="{MUTED}" stroke-width="1.5" stroke-dasharray="4 3"/>')
        out.append(f'<text x="{x + 40:.1f}" y="{cy + 11:.1f}" font-size="9.5" fill="{INK}">{esc(t)}</text>')
        cy += 22
    return out, cy - y


def page(width: float, height: float, title: str, subtitle: str, body: list[str], footer: str) -> str:
    head = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.0f}" height="{height:.0f}" '
            f'viewBox="0 0 {width:.0f} {height:.0f}" font-family="{FONT}">',
            '<defs><filter id="lift" x="-5%" y="-5%" width="110%" height="125%">'
            '<feDropShadow dx="0" dy="1.5" stdDeviation="1.2" flood-color="#000" flood-opacity="0.22"/></filter></defs>',
            f'<rect width="100%" height="100%" fill="{PAGE}"/>',
            f'<text x="32" y="44" font-size="22" font-weight="700" fill="{INK}">{esc(title)}</text>',
            f'<text x="32" y="66" font-size="12" fill="{MUTED}">{esc(subtitle)}</text>',
            f'<line x1="32" y1="80" x2="{width - 32:.0f}" y2="80" stroke="{RULE}" stroke-width="1"/>']
    foot = [f'<line x1="32" y1="{height - 36:.0f}" x2="{width - 32:.0f}" y2="{height - 36:.0f}" stroke="{RULE}"/>',
            f'<text x="32" y="{height - 16:.0f}" font-size="9.5" fill="{MUTED}">{esc(footer)}</text>']
    return "\n".join(head + body + foot + ["</svg>"]) + "\n"
