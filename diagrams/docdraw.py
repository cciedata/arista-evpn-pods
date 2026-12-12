"""Drawings for the docs: block-and-arrow figures in the style of the generated pages (diagrams/draw.py).

Each figure sits on a fixed grid: blocks in the role colours, straight lines, notes beside the line they explain, no
tables. Every figure is checked as it is built: no text over text, over a line or outside the block that holds it, no
line through a block, no overlapping blocks. A finding stops the build.
"""
from __future__ import annotations

import math

from diagrams import draw as D

MARGIN = 40
TOP = 104
LH = 15            # line height of a block's lines
NOTE = 11.5        # size of text beside a line
GAP = 46           # room between two rows: where the lines and their notes run


class Blk:
    def __init__(self, x, y, w, h, name):
        self.x, self.y, self.w, self.h, self.name = x, y, w, h, name

    def top(self, f=0.5): return (self.x + self.w * f, self.y)
    def bottom(self, f=0.5): return (self.x + self.w * f, self.y + self.h)
    def left(self, f=0.5): return (self.x, self.y + self.h * f)
    def right(self, f=0.5): return (self.x + self.w, self.y + self.h * f)
    @property
    def cx(self): return self.x + self.w / 2
    @property
    def cy(self): return self.y + self.h / 2


def wrap(text: str, width: float, size: float) -> list[str]:
    out, cur = [], ""
    for word in text.split():
        t = f"{cur} {word}".strip()
        if cur and D.text_w(t, size) > width:
            out.append(cur)
            cur = word
        else:
            cur = t
    return out + [cur] if cur else out


def _seg_hits(p, q, r, eps=1.5) -> bool:
    """Does the segment p-q pass through the interior of rectangle r = (x0, y0, x1, y1), shrunk by eps?"""
    x0, y0, x1, y1 = r[0] + eps, r[1] + eps, r[2] - eps, r[3] - eps
    if x0 >= x1 or y0 >= y1:
        return False
    t0, t1 = 0.0, 1.0
    dx, dy = q[0] - p[0], q[1] - p[1]
    for pp, qq in ((-dx, p[0] - x0), (dx, x1 - p[0]), (-dy, p[1] - y0), (dy, y1 - p[1])):
        if pp == 0:
            if qq < 0:
                return False
        else:
            t = qq / pp
            if pp < 0:
                t0 = max(t0, t)
            else:
                t1 = min(t1, t)
            if t0 > t1:
                return False
    return True


def _overlap(a, b, eps=0.5) -> bool:
    return a[0] < b[2] - eps and b[0] < a[2] - eps and a[1] < b[3] - eps and b[1] < a[3] - eps


class Canvas:
    def __init__(self, name: str, width: float, title: str, subtitle: str, footer: str):
        self.name, self.width, self.title, self.subtitle, self.footer = name, width, title, subtitle, footer
        self.parts: list[str] = []
        self.lines: list[tuple] = []
        self.texts: list[tuple] = []      # (bbox, owner block name or None, string)
        self.blocks: list[tuple] = []     # (rect, name)
        self.panels: list[tuple] = []
        self.bottom = TOP
        self.key: list[tuple[str, str]] = []

    # ---- text
    def text(self, x, y, s, size=NOTE, anchor="start", weight=400, fill=D.INK, owner=None):
        w = D.text_w(s, size)
        x0 = x if anchor == "start" else x - w / 2 if anchor == "middle" else x - w
        self.texts.append(((x0, y - size * 0.9, x0 + w, y + size * 0.25), owner, s))
        self.parts.append(f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" font-weight="{weight}" fill="{fill}" '
                          f'text-anchor="{anchor}">{D.esc(s)}</text>')
        self.bottom = max(self.bottom, y + 8)

    def notes(self, x, y_mid, lines, anchor="start", size=NOTE, fill=D.MUTED):
        """Lines of text centred on y_mid, left (start), right (end) or centre (middle) aligned at x."""
        y = y_mid - (len(lines) - 1) * 7 + 4
        for i, s in enumerate(lines):
            self.text(x, y + i * 14, s, size, anchor, 400, fill)

    # ---- shapes
    def block(self, x, y, w, lines: list[str], role: str, name: str | None = None, h: float | None = None,
              dashed=False, wrap_w: float | None = None) -> Blk:
        ls = []
        for i, t in enumerate(lines):
            ls += wrap(t, (wrap_w or w - 20), 13 if i == 0 else NOTE) if i == 0 or True else [t]
        h = h or max(D.BOX_H, 20 + LH * len(ls))
        fill = D.ROLE_FILL.get(role, role)
        st = f' stroke="{D.INK}" stroke-width="1.6" stroke-dasharray="6 4"' if dashed else ""
        b = Blk(x, y, w, h, name or " / ".join(lines))
        self.parts.append(f'<g class="block" data-name="{D.esc(b.name)}"><rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" '
                          f'height="{h:.1f}" rx="4" fill="{fill}"{st} filter="url(#lift)"/>')
        ink = D.text_on(fill)
        # the first source line is the title; wrapped lines of one source line keep its weight
        k = 0
        first = y + h / 2 - (len(ls) - 1) * LH / 2 + 4.5
        for i, t in enumerate(lines):
            for j, s in enumerate(wrap(t, (wrap_w or w - 20), 13 if i == 0 else NOTE)):
                size, weight = (13, 700) if i == 0 else (NOTE, 400)
                cy = first + k * LH
                self.texts.append(((x + w / 2 - D.text_w(s, size) / 2, cy - size * 0.9, x + w / 2 + D.text_w(s, size) / 2,
                                    cy + size * 0.25), b.name, s))
                self.parts.append(f'<text x="{x + w / 2:.1f}" y="{cy:.1f}" font-size="{size}" font-weight="{weight}" '
                                  f'fill="{ink}" text-anchor="middle">{D.esc(s)}</text>')
                k += 1
        self.parts.append("</g>")
        self.blocks.append(((x, y, x + w, y + h), b.name))
        self.bottom = max(self.bottom, y + h)
        return b

    def panel(self, x, y, w, h, label: str):
        self.parts += D.panel(x, y, w, h, label, label_at="top")
        self.panels.append((x, y, x + w, y + h))
        self.texts.append(((x + 12, y + 18 - 10, x + 12 + D.text_w(label, 11), y + 21), "panel", label))
        self.bottom = max(self.bottom, y + h)

    def line(self, p, q, dashed=False, colour=D.LINE, width=2.0, head: str = "", gap_start=0.0):
        """A straight line; head is "" (none), "end", "start" or "both"."""
        self.lines.append((p, q))
        a, b = p, q
        ang = math.atan2(q[1] - p[1], q[0] - p[0])
        hl = 9
        if head in ("end", "both"):
            b = (q[0] - hl * 0.8 * math.cos(ang), q[1] - hl * 0.8 * math.sin(ang))
        if head in ("start", "both"):
            a = (p[0] + hl * 0.8 * math.cos(ang), p[1] + hl * 0.8 * math.sin(ang))
        self.parts.append(D.cable(a, b, colour=colour, width=width, dashed=dashed))
        tips = []
        if head in ("end", "both"):
            tips.append((q, ang))
        if head in ("start", "both"):
            tips.append((p, ang + math.pi))
        for (tx, ty), an in tips:
            pts = [(tx, ty), (tx - hl * math.cos(an - 0.38), ty - hl * math.sin(an - 0.38)),
                   (tx - hl * math.cos(an + 0.38), ty - hl * math.sin(an + 0.38))]
            self.parts.append(f'<polygon points="{" ".join(f"{a_:.1f},{b_:.1f}" for a_, b_ in pts)}" fill="{colour}"/>')

    def arrow(self, p, q, label: list[str] | None = None, side="right", dashed=False, head="end", at=0.5,
              colour=D.LINE):
        """A straight arrow with its note beside it: side right/left of a vertical line, above/below a horizontal one."""
        self.line(p, q, dashed, colour, 2.0, head)
        if not label:
            return
        mx, my = p[0] + (q[0] - p[0]) * at, p[1] + (q[1] - p[1]) * at
        if side == "right":
            self.notes(mx + 9, my, label)
        elif side == "left":
            self.notes(mx - 9, my, label, anchor="end")
        elif side == "above":
            self.notes(mx, my - 8 - (len(label) - 1) * 14 / 2 - 4 + 4, label, anchor="middle")
        else:
            self.notes(mx, my + 8 + (len(label) - 1) * 14 / 2 + 11, label, anchor="middle")

    # ---- checks and output
    def problems(self) -> list[str]:
        out = []
        for bbox, owner, s in self.texts:
            if bbox[0] < 4 or bbox[2] > self.width - 4:
                out.append(f"{self.name}: text outside the page: {s!r}")
        for i, (b1, o1, s1) in enumerate(self.texts):
            for b2, o2, s2 in self.texts[i + 1:]:
                if _overlap(b1, b2):
                    out.append(f"{self.name}: text over text: {s1!r} / {s2!r}")
            for p, q in self.lines:
                if _seg_hits(p, q, b1, 0.5):
                    out.append(f"{self.name}: line through text {s1!r}")
            for r, name in self.blocks:
                if o1 != name and _overlap(b1, r):
                    out.append(f"{self.name}: text {s1!r} on block {name!r}")
                if o1 == name and not (r[0] <= b1[0] and b1[2] <= r[2] and r[1] <= b1[1] and b1[3] <= r[3]):
                    out.append(f"{self.name}: text {s1!r} runs out of block {name!r}")
        for i, (r1, n1) in enumerate(self.blocks):
            for r2, n2 in self.blocks[i + 1:]:
                if _overlap(r1, r2):
                    out.append(f"{self.name}: blocks {n1!r} and {n2!r} overlap")
            for p, q in self.lines:
                if _seg_hits(p, q, r1):
                    out.append(f"{self.name}: a line runs through block {n1!r}")
        return out

    def svg(self) -> str:
        bad = self.problems()
        if bad:
            raise ValueError("; ".join(bad[:8]))
        body = list(self.parts)
        y = self.bottom + 26
        if self.key:
            k, h = D.key_strip(MARGIN, y, self.width - 2 * MARGIN, self.key)
            body += k
            y += h
        return D.page(self.width, y + 52, self.title, self.subtitle, body, self.footer)


KEY_STEP = [("role:isp_router", "setup"), ("role:pod_spine", "data"), ("role:leaf", "generator"),
            ("role:border_leaf", "render"), ("role:edge", "check")]


def build_order() -> str:
    c = Canvas("build-order", 720, "Build order", "From a clean machine to rendered startup-configs",
               "Dashed arrow: the checks run on a proposed change and are not a build step.")
    w, x, y = 440, MARGIN, TOP
    rows = [("1-4. Python, .env, Infrahub stack", "isp_router"), ("5. Schema", "isp_router"),
            ("6. Objects: objects/ then objects-scale/ (optional)", "pod_spine"),
            ("7. Generator pod_central (border pods, super-spines)", "leaf"),
            ("Generator pod_site (server and lab pods)", "leaf"), ("Generator config_targets (config groups)", "leaf"),
            ("9. Render startup-configs", "border_leaf")]
    prev = None
    for t, role in rows:
        b = c.block(x, y, w, [t], role, h=50)
        if prev:
            c.arrow(prev.bottom(), b.top())
        if t.startswith("6."):
            chk = c.block(x + w + 50, y - 5, 160, ["8. Checks on a proposed change"], "edge", h=60)
            c.arrow(b.right(), chk.left(), dashed=True)
        prev, y = b, y + 50 + 34
    c.key = KEY_STEP
    return c.svg()


def build_ci() -> str:
    c = Canvas("build-ci", 720, "Pull request to build artifact", "What runs on a pull request and after the merge",
               "Three checks run in parallel; the merge needs all three.")
    pr = c.block(MARGIN, TOP, 640, ["Pull request to main"], "pod_spine", h=44)
    xs = [MARGIN + i * 220 for i in range(3)]
    kids = [c.block(x, TOP + 44 + GAP, 200, t, "leaf", h=62) for x, t in zip(xs, (
        ["tests", "offline"], ["pr-checks", "branch-current"], ["pr-checks", "render-diff"]))]
    for k in kids:
        c.arrow((k.cx, pr.y + pr.h), k.top())
    m = c.block(MARGIN, kids[0].y + 62 + GAP, 640, ["Merge to main"], "border_leaf", h=44)
    for k in kids:
        c.arrow(k.bottom(), (k.cx, m.y))
    b = c.block(MARGIN + 150, m.y + 44 + GAP, 340, ["build: render"], "leaf", h=44)
    c.arrow((b.cx, m.y + 44), b.top())
    a = c.block(MARGIN + 100, b.y + 44 + GAP, 440, ["Artifact", "rendered-configs-<sha>"], "isp_router", h=58)
    c.arrow(b.bottom(), a.top())
    c.key = [("role:pod_spine", "pull request"), ("role:leaf", "check or build job"), ("role:border_leaf", "merge"),
             ("role:isp_router", "output")]
    return c.svg()


def cicd_flow() -> str:
    W = 800
    c = Canvas("cicd-flow", W, "Path of one change", "From a pull request to a push on the switches",
               "Olive blocks are decisions. Red: where a failed or refused step ends. Dashed: only with a label.")
    mx, mw = 70, 400
    rx, rw = 590, 180
    loop_x = 40
    y = TOP
    a = c.block(mx, y, mw + 190 + 0, ["Push a branch, open a PR to main"], "pod_spine", h=44)
    y += 44 + GAP
    kw = 116
    kids = []
    for i, t in enumerate((["tests", "offline test suite"],
                           ["pr-checks", "is the branch up to date with main?"],
                           ["pr-checks", "rendered diff of the 32 fixtures"])):
        kids.append(c.block(mx + i * (kw + 26), y, kw, t, "leaf", h=90))
        c.arrow((kids[-1].cx, a.y + a.h), kids[-1].top())
    e = c.block(rx, y, rw, ["lab check", "one cEOS, push, rollback and drift checks"], "edge", h=90, dashed=True)
    c.arrow((e.cx, a.y + a.h), e.top(), ["label", "lab check"], side="left", dashed=True)
    y += 90 + GAP
    f = c.block(mx, y, mw, ["All required checks green and PR reviewed?"], "dmz", h=48)
    for k in kids:
        c.arrow(k.bottom(), (k.cx, f.y))
    # no: back to the start, by the lane left of the blocks
    c.line(f.left(), (loop_x, f.cy))
    c.line((loop_x, f.cy), (loop_x, a.cy))
    c.line((loop_x, a.cy), a.left(), head="end")
    c.text(loop_x + 6, f.cy - 8, "no", NOTE, "start", 400, D.MUTED)
    y += 48 + GAP
    g = c.block(mx, y, mw, ["Merge to main"], "border_leaf", h=44)
    c.arrow(f.bottom(), g.top(), ["yes"])
    bd = c.block(rx, y - 8, rw, ["build", "offline rendered configs as an artifact"], "leaf", h=60)
    c.arrow(g.right(), bd.left())
    y += 44 + GAP
    s = c.block(mx, y, mw, ["By hand: load objects into Infrahub main, run the generators"], "pod_spine", h=48)
    c.arrow(g.bottom(), s.top())
    y += 48 + GAP
    i = c.block(mx, y, mw, ["Start the Day-2 workflow by hand", "approve_plan empty"], "leaf", h=62)
    c.arrow(s.bottom(), i.top())
    y += 62 + GAP
    i2 = c.block(mx, y, mw, ["plan job", "design values, host waves, every switch config, SHA-256"], "leaf", h=62)
    c.arrow(i.bottom(), i2.top())
    k_top = y
    y += 62 + GAP
    j = c.block(mx, y, mw, ["Approver reviews the plan and copies the SHA-256"], "border_leaf", h=48)
    c.arrow(i2.bottom(), j.top())
    y += 48 + GAP
    q = c.block(mx, y, mw, ["Approver starts the Day-2 workflow again on the same commit", "approve_plan = SHA-256"],
                "border_leaf", h=62)
    c.arrow(j.bottom(), q.top(), ["approves"])
    y += 62 + GAP
    r = c.block(mx, y, mw, ["plan job builds the plan again"], "leaf", h=48)
    c.arrow(q.bottom(), r.top())
    y += 48 + GAP
    l = c.block(mx, y, mw, ["Gate: main, manual start, approver, SHA-256 matches?"], "dmz", h=62)
    c.arrow(r.bottom(), l.top())
    y += 62 + GAP
    n = c.block(mx, y, mw, ["Dry run of every site"], "leaf", h=48)
    c.arrow(l.bottom(), n.top(), ["yes"])
    y += 48 + GAP
    o = c.block(mx, y, mw, ["Push site by site, wave by wave, canary first"], "pod_spine", h=48)
    c.arrow(n.bottom(), o.top(), ["all ok"])
    y += 48 + GAP
    p = c.block(mx, y, mw, ["No more pushes in that wave", "later waves and sites not started, run fails"],
                "isp_router", h=62)
    c.arrow(o.bottom(), p.top(), ["a switch fails"])
    kb = c.block(rx, k_top, rw, ["Nothing reaches a switch"], "firewall", h=n.y + 48 - k_top)
    c.arrow(i2.right(), (rx, i2.cy), ["plan step fails,", "or the runner", "hook refuses"], side="above")
    c.arrow(j.right(), (rx, j.cy), ["does not", "approve"], side="above")
    c.arrow(l.right(), (rx, l.cy), ["no"], side="above")
    c.arrow(n.right(), (rx, n.cy), ["any switch", "not ok"], side="above")
    c.key = [("role:pod_spine", "start or push"), ("role:leaf", "job"), ("role:border_leaf", "approver action"),
             ("role:dmz", "decision"), ("role:firewall", "stop")]
    return c.svg()


def cicd_approval() -> str:
    W, CW = 860, 130
    c = Canvas("cicd-approval", W, "The approval", "Who talks to whom when an approver starts the Day-2 workflow twice",
               "Time runs downwards. Solid arrow: a request. Dashed arrow: an answer.")
    heads = [(["Approver"], "border_leaf"), (["GitHub Actions"], "pod_spine"), (["Runner hook", "management host"], "dmz"),
             (["plan job"], "leaf"), (["day2 job"], "leaf"), (["Switches"], "isp_router")]
    cx = [MARGIN + CW / 2 + i * CW for i in range(6)]
    for x, (t, role) in zip(cx, heads):
        c.block(x - 58, TOP, 116, t, role, h=66)
    y = TOP + 66 + 8
    rows: list[tuple] = []

    def lifelines(y0, y1, covered):
        for x in cx:
            if not any(lo <= x <= hi for lo, hi in covered):
                c.line((x, y0), (x, y1), dashed=True, colour=D.MUTED, width=1.2)

    def msg(a, b, text, dashed=False):
        nonlocal y
        span = abs(b - a)
        lines = wrap(text, span * CW - 18, NOTE)
        h = len(lines) * 14 + 24
        mid = (cx[a] + cx[b]) / 2
        half = max(D.text_w(s, NOTE) for s in lines) / 2 + 6
        lifelines(y, y + h, [(mid - half, mid + half)])
        ay = y + h - 9
        for k, s in enumerate(lines):
            c.text(mid, ay - 8 - (len(lines) - 1 - k) * 14, s, NOTE, "middle", 400, D.MUTED)
        c.line((cx[a], ay), (cx[b], ay), dashed=dashed, head="end")
        y += h

    def step(a, b, lines, role, dashed=False):
        """A block over the lifelines a..b (a step of one actor, or a note over several)."""
        nonlocal y
        x0, x1 = cx[a] - 58, cx[b] + 58
        h = max(36, 22 + LH * sum(len(wrap(t, x1 - x0 - 20, 13 if i == 0 else NOTE)) for i, t in enumerate(lines)))
        y += 8
        lifelines(y - 8, y + h + 8, [(x0 - 1, x1 + 1)])
        c.block(x0, y, x1 - x0, lines, role, h=h, dashed=dashed)
        y += h + 8

    def divider(text):
        step(0, 5, [text], "dmz")

    msg(0, 1, "Run workflow on main, approve_plan empty")
    msg(1, 2, "plan job start")
    msg(2, 1, "allowed (Day-2 workflow, main, manual start, this repo)", True)
    msg(1, 3, "build plan from Infrahub main")
    msg(3, 0, "job summary: commit and SHA-256, artifacts day2-plan and intended-configs", True)
    step(1, 4, ["day2 job skipped, because approve_plan is empty"], "isp_router", True)
    step(0, 0, ["Approver reviews", "plan, waves, configs, skipped list"], "border_leaf")
    msg(0, 1, "Run workflow on main again, approve_plan = SHA-256")
    msg(1, 2, "plan job start (checked again)")
    msg(2, 1, "allowed", True)
    msg(1, 3, "build plan again (same commit)")
    msg(3, 4, "artifacts of this run")
    msg(1, 2, "day2 job start (checked again)")
    msg(2, 1, "allowed", True)
    step(1, 4, ["day2 job: the gate", "manual start on main, both actors in DAY2_APPROVERS, "
                "SHA-256 of the downloaded plan = approve_plan"], "dmz")
    divider("If a gate rule fails")
    msg(4, 0, "day2-gate: FAIL, nothing pushed", True)
    divider("Otherwise the gate passes")
    msg(4, 5, "dry run of every site")
    divider("If any switch is not ok in the dry run")
    msg(4, 0, "run fails, nothing pushed", True)
    divider("Otherwise the dry run is ok")
    msg(4, 5, "push site by site, wave by wave, canary first")
    msg(4, 0, "one line per switch: wave, host, status, message", True)
    lifelines(y, y + 10, [])
    y += 10
    c.bottom = max(c.bottom, y)
    c.key = [("role:border_leaf", "approver"), ("role:pod_spine", "GitHub"), ("role:dmz", "check or branch"),
             ("role:leaf", "job"), ("role:isp_router", "switches or note")]
    return c.svg()


def design_fabric() -> str:
    W = 800
    c = Canvas("design-fabric", W, "Fabric layout", "How the pods, the border pod and the other DC reach the super-spines",
               "Lines are cables; each note names the speed and count per box.")
    ss = c.block(MARGIN, TOP, W - 2 * MARGIN, ["Super-spines: 4 planes x 2 boxes",
                                               "SS1A, SS1B · SS2A, SS2B · SS3A, SS3B · SS4A, SS4B"], "super_spine", h=66)
    y = TOP + 66 + 150
    p1 = c.block(MARGIN, y, 200, ["Server pod 1", "4 spines, 32 leaves"], "pod_spine", h=64)
    pn = c.block(MARGIN + 230, y, 200, ["Server pods 2 to 13", "same pattern"], "pod_spine", h=64)
    bp = c.block(MARGIN + 470, y, 250, ["Border pod", "BL, SL, DCI pairs"], "border_leaf", h=64)
    c.arrow(p1.top(), (p1.cx, ss.y + ss.h), ["spine N to plane N", "4 x 400G per box"], head="")
    c.line(pn.top(), (pn.cx, ss.y + ss.h))
    c.arrow(bp.top(0.3), (bp.x + bp.w * 0.3, ss.y + ss.h), ["1 x 400G to", "each of the 8 boxes"], head="")
    y2 = y + 64 + 90
    edge = c.block(bp.x, y2, 120, ["Edge pair"], "edge", h=44)
    dc2 = c.block(bp.x + 140, y2, 110, ["Other DC's DCI pair"], "dci", h=60)
    c.line(bp.bottom(60 / 250), edge.top(0.5))
    c.arrow(bp.bottom(195 / 250), dc2.top(), ["2 paths,", "4 links each"], side="left", head="")
    isp = c.block(bp.x, y2 + 44 + 70, 120, ["ISP1, ISP2"], "isp_router", h=44)
    c.line(edge.bottom(), isp.top())
    c.key = [("role:super_spine", "super-spine"), ("role:pod_spine", "server pod"), ("role:border_leaf", "border pod"),
             ("role:edge", "edge"), ("role:dci", "DCI"), ("role:isp_router", "ISP")]
    return c.svg()


def design_pod() -> str:
    W = 720
    c = Canvas("design-pod-cabling", W, "Pod cabling", "Servers to leaves, leaves to pod spines, spines to the super-spine plane",
               "Lines are cables.")
    ss = c.block(MARGIN, TOP, 640, ["Super-spine plane of each spine"], "super_spine", h=46)
    nr = c.block(MARGIN, TOP + 46 + 80, 640, ["Network rack", "pod spines S1 to S4"], "pod_spine", h=60)
    c.arrow(nr.top(), (nr.cx, ss.y + ss.h), ["8 x 400G per spine"], head="")
    y = nr.y + 60 + 100
    r1 = c.block(MARGIN, y, 190, ["Rack 1", "L1, L2"], "leaf", h=58)
    rx = c.block(MARGIN + 225, y, 190, ["Racks 2 to 15", "L3 to L30"], "leaf", h=58)
    r16 = c.block(MARGIN + 450, y, 190, ["Rack 16", "L31, L32"], "leaf", h=58)
    c.arrow(r1.top(), (r1.cx, nr.y + nr.h), ["each leaf: 1 x 100G", "to each pod spine"], head="")
    c.line(rx.top(), (rx.cx, nr.y + nr.h))
    c.line(r16.top(), (r16.cx, nr.y + nr.h))
    srv = c.block(MARGIN, y + 58 + 90, 640, ["Servers: 32 per rack", "2 x 25G LACP to the pair"], "host", h=58)
    for r in (r1, rx, r16):
        c.line(srv.top(((r.cx - MARGIN) / 640)), r.bottom())
    c.key = [("role:super_spine", "super-spine"), ("role:pod_spine", "pod spine"), ("role:leaf", "leaf"), ("role:host", "server")]
    return c.svg()


def design_routes() -> str:
    c = Canvas("design-route-types", 720, "EVPN route propagation", "Which route types pass between each pair of tiers",
               "Arrows run both ways: a route is passed on in either direction.")
    spec = [(["Leaves", "all route types of their own pod"], "leaf"), (["Pod spines"], "pod_spine"),
            (["Super-spines"], "super_spine"), (["Border, service and DCI switches"], "border_leaf"),
            (["The other DC's DCI switches"], "dci")]
    labels = [["all types"], ["type 5 + stretched RTs"], ["all except stretched RTs"],
              ["DCI only: type 5 only,", "DCI as next hop"]]
    y, prev = TOP, None
    for (t, role), lab in zip(spec, [None] + labels):
        b = c.block(MARGIN + 60, y, 380, t, role, h=56)
        if prev:
            c.arrow(prev.bottom(), b.top(), lab, head="both")
        prev, y = b, y + 56 + 56
    c.key = [("role:leaf", "leaf"), ("role:pod_spine", "pod spine"), ("role:super_spine", "super-spine"),
             ("role:border_leaf", "border pod"), ("role:dci", "other DC")]
    return c.svg()


def design_stretched() -> str:
    W = 800
    c = Canvas("design-stretched-walk", W, "Stretched VLAN across two pods", "One frame from HS1 to HS2, in VLAN 3000",
               "Numbers give the order. The note shows what the fabric learned before the frame left the first leaf.")
    xs = [100 + 150 * i for i in range(5)]
    names = [(["HS1"], "host"), (["POD01-L1"], "leaf"), (["POD01 spine, super-spine, POD02 spine"], "pod_spine"),
             (["POD02-L1"], "leaf"), (["HS2"], "host")]
    top = TOP
    hs = [c.block(x - 65, top, 130, t, role, h=76) for x, (t, role) in zip(xs, names)]
    y_end = top + 76 + 420
    note = (top + 76 + 120, top + 76 + 180)
    gaps = {1: [note], 2: [note]}
    for i, x in enumerate(xs):
        segs, y0 = [], top + 76
        for g0, g1 in sorted(gaps.get(i, [])):
            segs.append((y0, g0))
            y0 = g1
        segs.append((y0, y_end))
        for a0, a1 in segs:
            c.line((x, a0), (x, a1), dashed=True, colour=D.MUTED, width=1.2)
    y1 = top + 76 + 70
    c.arrow((xs[0], y1), (xs[1], y1), ["1. to HS2's MAC", "VLAN 3000"], side="above")
    c.parts += D.panel(xs[1] - 65, note[0], xs[2] - xs[1] + 130, note[1] - note[0], "")
    c.notes((xs[1] + xs[2]) / 2, (note[0] + note[1]) / 2, ["type-2 from POD02,", "RT 3000:1903000"], "middle", NOTE, D.INK)
    y2 = note[1] + 66
    c.arrow((xs[1], y2), (xs[2], y2), ["2. VXLAN VNI 1903000", "10.64.127.5 to", "10.64.191.5"], side="above")
    y3 = y2 + 64
    c.arrow((xs[2], y3), (xs[3], y3), ["3. underlay only"], side="above")
    y4 = y3 + 56
    c.arrow((xs[3], y4), (xs[4], y4), ["4. decap, bridge"], side="above")
    c.bottom = y_end
    c.key = [("role:host", "server"), ("role:leaf", "leaf"), ("role:pod_spine", "spines")]
    return c.svg()


def design_bum() -> str:
    c = Canvas("design-bum", 720, "Broadcast inside a pod", "An ARP broadcast from H1 stays in the pod's VNI",
               "The copies are unicast, one per VTEP; nothing leaves the pod.")
    h1 = c.block(MARGIN + 180, TOP, 240, ["H1 sends ARP", "broadcast"], "host", h=56)
    l1 = c.block(MARGIN, TOP + 56 + GAP, 600, ["POD01-L1"], "leaf", h=44)
    c.arrow(h1.bottom(), (h1.cx, l1.y))
    y = l1.y + 44 + 100
    lx = c.block(MARGIN, y, 260, ["The other 7 leaves", "of the lab pod"], "leaf", h=58)
    out = c.block(MARGIN + 340, y, 260, ["Other pods, border pod,", "other DC"], "isp_router", h=58)
    c.arrow((lx.cx, l1.y + 44), lx.top(), ["unicast copy per VTEP", "VNI 1011010"])
    c.arrow((out.cx, l1.y + 44), out.top(), ["no copies"], dashed=True)
    c.key = [("role:host", "server"), ("role:leaf", "leaf"), ("role:isp_router", "no copy sent")]
    return c.svg()


def design_build_deploy() -> str:
    W = 800
    c = Canvas("design-build-deploy", W, "Build and deploy", "From objects in Infrahub to a push on the switches",
               "Olive: a person decides.")
    c.panel(MARGIN, TOP, W - 2 * MARGIN, 150, "Build in Infrahub")
    bw = 150
    xs = [MARGIN + 20 + i * (bw + 30) for i in range(4)]
    items = [(["Objects", "sites, pods, VRFs, FabricDesign"], "pod_spine"), (["Generators"], "leaf"),
             (["Proposed-change checks"], "edge"), (["8 role templates", "to artifacts"], "border_leaf")]
    bl = [c.block(x, TOP + 40, bw, t, role, h=84) for x, (t, role) in zip(xs, items)]
    for a, b in zip(bl, bl[1:]):
        c.arrow(a.right(), b.left())
    y2 = TOP + 150 + 70
    c.panel(MARGIN, y2, W - 2 * MARGIN, 150, "Deploy")
    items2 = [(["Day-2 plan", "waves, canary, SHA-256"], "leaf"), (["Approver starts with the SHA-256"], "dmz"),
              (["Push wave by wave"], "pod_spine")]
    xs2 = [MARGIN + 20 + i * (bw + 30) for i in range(3)]
    dl = [c.block(x, y2 + 40, bw, t, role, h=84) for x, (t, role) in zip(xs2, items2)]
    for a, b in zip(dl, dl[1:]):
        c.arrow(a.right(), b.left())
    c.arrow((bl[3].cx, TOP + 150), (bl[3].cx, y2), head="end")
    c.arrow((bl[3].cx, TOP + 150), (dl[0].cx, y2)) if False else None
    c.key = [("role:pod_spine", "data or push"), ("role:leaf", "generated"), ("role:edge", "check"),
             ("role:border_leaf", "artifact"), ("role:dmz", "decision")]
    return c.svg()


def lab_layout() -> str:
    W = 800
    c = Canvas("lab-layout", W, "Full lab layout", "The pods of the full lab and the two ISP routers' links",
               "Lines are cables. Each pod's leaves and spines are cEOS; the ISP routers are FRR containers.")
    c.panel(MARGIN, TOP, 340, 270, "DC1")
    c.panel(460, TOP, 300, 270, "DC2")
    ss1 = c.block(MARGIN + 10, TOP + 34, 320, ["8 super-spines"], "super_spine", name="DC1 super-spines", h=44)
    ss2 = c.block(470, TOP + 34, 280, ["8 super-spines"], "super_spine", name="DC2 super-spines", h=44)
    y = TOP + 34 + 44 + 70
    p1 = c.block(MARGIN + 10, y, 100, ["DC1-POD01", "4 spines, 8 leaves"], "pod_spine", h=120)
    p2 = c.block(MARGIN + 120, y, 100, ["DC1-POD02", "4 spines, 8 leaves"], "pod_spine", h=120)
    b1 = c.block(MARGIN + 230, y, 100, ["DC1-BORDER", "border, service, DCI, edge, DMZ pairs"], "border_leaf", h=120)
    b2 = c.block(470, y, 130, ["DC2-BORDER", "border, service, DCI, edge, DMZ pairs"], "border_leaf", h=120)
    p3 = c.block(620, y, 130, ["DC2-POD01", "4 spines, 8 leaves"], "pod_spine", h=120)
    for b, ss in ((p1, ss1), (p2, ss1), (b1, ss1), (b2, ss2), (p3, ss2)):
        c.line(b.top(), (b.cx, ss.y + ss.h))
    c.arrow(b1.right(), b2.left(), ["DCI links"], side="above", head="both")
    i1 = c.block(b1.x - 10, y + 120 + 80, 120, ["FRR ISP routers"], "isp_router", name="DC1 ISP", h=44)
    i2 = c.block(b2.x, y + 120 + 80, 130, ["FRR ISP routers"], "isp_router", name="DC2 ISP", h=44)
    c.line(b1.bottom(), (b1.cx, i1.y))
    c.line(b2.bottom(), (b2.cx, i2.y))
    c.key = [("role:super_spine", "super-spines"), ("role:pod_spine", "pod"), ("role:border_leaf", "border pod"),
             ("role:isp_router", "ISP routers")]
    return c.svg()


def lab_bringup() -> str:
    c = Canvas("lab-bringup", 720, "What lab/up.sh does", "From Infrahub to a running lab, in order",
               "The two gates run the same five checks; the second runs after the full topology is deployed.")
    steps = [("fetch + targets", "the lab switches from Infrahub", "pod_spine"),
             ("infrahubctl render", "one config per switch", "leaf"),
             ("build, isp_edge plan, prep", "topology input, FRR files, lab startup-configs", "leaf"),
             ("tls", "lab CA and an eAPI certificate per switch", "leaf"),
             ("lab/clab_topology.py", "the containerlab topology", "leaf"),
             ("deploy wave 1", "border pods, first test pod, super-spines", "edge"),
             ("gate", "ready, flags, version, tls-state, fabric-wait", "border_leaf"),
             ("deploy wave 2", "the full topology", "edge"),
             ("gate", "ready, flags, version, tls-state, fabric-wait", "border_leaf"),
             ("eapi-tls", "eAPI on every switch against the lab CA (a report, or a gate with --require-eapi)", "border_leaf"),
             ("isp_edge setup", "FRR ISP sessions up", "isp_router")]
    y, prev = TOP, None
    for i, (a, b, role) in enumerate(steps):
        blk = c.block(MARGIN + 60, y, 520, [a, b], role, name=f"step {i}", h=54)
        if prev:
            c.arrow(prev.bottom(), blk.top())
        prev, y = blk, y + 54 + 28
    c.key = [("role:pod_spine", "read"), ("role:leaf", "write files"), ("role:edge", "deploy"),
             ("role:border_leaf", "check"), ("role:isp_router", "ISP")]
    return c.svg()


FIGURES = {
    "build-order": build_order, "build-ci": build_ci, "cicd-flow": cicd_flow, "cicd-approval": cicd_approval, "design-fabric": design_fabric,
    "design-pod-cabling": design_pod, "design-route-types": design_routes, "design-stretched-walk": design_stretched,
    "design-bum": design_bum, "lab-layout": lab_layout, "lab-bringup": lab_bringup, "design-build-deploy": design_build_deploy,
}


def build_all() -> dict[str, str]:
    return {f"{k}.svg": fn() for k, fn in FIGURES.items()}
