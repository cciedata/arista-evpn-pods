"""Run card of a lab option: one SVG page that says how to bring the lab up, log in, test it and tear it down.

Drawn in the style of diagrams.draw as labelled cards and command blocks (no tables). Lab name, container prefix,
counts, devices and the walk steps come from the lab option (diagrams.labs) and the walks (diagrams.walks); the
procedure comes from lab/up.sh, lab/down.sh and docs/LAB.md. The memory figure is an estimate and is stated as one.
"""
from __future__ import annotations

from diagrams import draw as D
from diagrams.labs import Lab
from diagrams.pages import natural, wrap
from diagrams.walks import Walk

MONO = "'DejaVu Sans Mono', 'Liberation Mono', Menlo, monospace"
MONO_SIZE = 9.5
MONO_W = 0.6
GIB_LOW, GIB_HIGH, GIB_BASE = 1.6, 1.8, 1.0
COL_W = 600
GAP = 28
X0 = 32
Y0 = 104
TEXT_W = COL_W - 36


def memory_gib(n_switches: int) -> float:
    """Estimate: about 1.8 GiB per cEOS plus 1 GiB for the rest."""
    return round(n_switches * GIB_HIGH + GIB_BASE, 1)


def up_command(lab: Lab) -> str:
    return "lab/up.sh" if lab.key == "full" else f"lab/up.sh --option {lab.key}"


def down_command() -> str:
    return "lab/down.sh --lab-dir <lab dir>"


def stop_command(lab: Lab) -> str:
    return f'INFRAHUB_STOP="docker compose -p infrahub stop" {up_command(lab)}'


def login_command(lab: Lab, switch: str) -> str:
    return f"docker exec -it {lab.prefix}{switch} Cli"


def walk_checks(lab: Lab, walks: list[tuple[str, Walk]]) -> list[tuple[str, list[str]]]:
    """Per walk: the steps whose devices are all in this lab, as plain sentences (heading, lines)."""
    inlab = set(lab.ceos) | set(lab.standins) | {h["name"] for h in lab.hosts}
    out, seen = [], set()   # a cable shared by two walks is listed once, under the first
    for name, w in walks:
        lines = []
        for st in w.steps:
            hops = st.hop if isinstance(st.hop, list) else [st.hop] if st.hop else []
            for a, b in hops:
                if a not in inlab or b not in inlab or frozenset((a, b)) in seen:
                    continue
                seen.add(frozenset((a, b)))
                if a in w.hosts or b in w.hosts:
                    h, sw = (a, b) if a in w.hosts else (b, a)
                    lines.append(f"Step {st.n}: {h} pings its gateway on {sw}; replies come back.")
                elif a in lab.standins or b in lab.standins:
                    sw, isp = (b, a) if a in lab.standins else (a, b)
                    lines.append(f"Step {st.n}: on {sw}, the BGP session to {isp} is Established.")
                else:
                    lines.append(f"Step {st.n}: on {a}, the BGP session to {b} is Established.")
        if lines:
            out.append((name, lines))
    return out


class _Col:
    def __init__(self, x: float):
        self.x, self.y, self.parts = x, Y0, []

    def card(self, title: str, blocks: list[tuple[str, str]], accent: str) -> None:
        """blocks: (kind, text); kind text | muted | cmd | head."""
        x, w = self.x, COL_W
        body: list[str] = []
        cy = self.y + 34
        for kind, t in blocks:
            if kind == "cmd":
                lines = [t]
                if D.text_w(t, MONO_SIZE) / D.CHAR_W * MONO_W > TEXT_W - 20:
                    raise ValueError(f"command too wide for the card: {t}")
                h = 10 + 14 * len(lines)
                body.append(f'<rect x="{x + 18:.1f}" y="{cy:.1f}" width="{TEXT_W:.1f}" height="{h}" rx="4" '
                            f'fill="{D.GROUP}"/>')
                for i, ln in enumerate(lines):
                    body.append(f'<text x="{x + 28:.1f}" y="{cy + 17 + i * 14:.1f}" font-size="{MONO_SIZE}" '
                                f'font-family="{MONO}" fill="{D.INK}" xml:space="preserve">{D.esc(ln)}</text>')
                cy += h + 8
            elif kind == "head":
                body.append(f'<text x="{x + 18:.1f}" y="{cy + 12:.1f}" font-size="10.5" font-weight="700" '
                            f'fill="{D.INK}">{D.esc(t)}</text>')
                cy += 20
            else:
                col = D.MUTED if kind == "muted" else D.INK
                for ln in wrap(t, TEXT_W):
                    body.append(f'<text x="{x + 18:.1f}" y="{cy + 12:.1f}" font-size="10.5" fill="{col}">'
                                f'{D.esc(ln)}</text>')
                    cy += 15
                cy += 6
        h = cy - self.y + 8
        self.parts += [f'<rect x="{x:.1f}" y="{self.y:.1f}" width="{w}" height="{h:.1f}" rx="8" fill="{D.PANEL}" '
                       f'stroke="{D.RULE}"/>',
                       f'<rect x="{x:.1f}" y="{self.y:.1f}" width="6" height="{h:.1f}" rx="3" fill="{accent}"/>',
                       f'<text x="{x + 18:.1f}" y="{self.y + 24:.1f}" font-size="13" font-weight="700" '
                       f'fill="{D.INK}">{D.esc(title)}</text>'] + body
        self.y += h + 18


def render(lab: Lab, walks: list[tuple[str, Walk]], targets: list[dict] | None = None) -> str:
    """targets: per test host that has a gateway in the data: {host, leaf, gateway, vrf}."""
    targets = targets or []
    n_sw, n_isp, n_host = len(lab.ceos), len(lab.standins), len(lab.hosts)
    mem = memory_gib(n_sw)
    sw0 = next((s for s in sorted(lab.ceos, key=natural) if lab.hosts and s == lab.hosts[0]["leaf"]),
               sorted(lab.ceos, key=natural)[0])
    host0 = lab.hosts[0]["name"] if lab.hosts else None
    leaf0 = lab.hosts[0]["leaf"] if lab.hosts else sw0
    plural = lambda n, w: f"{n} {w}" + ("" if n == 1 else "es" if w.endswith("ch") else "s")  # noqa: E731
    left, right = _Col(X0), _Col(X0 + COL_W + GAP)

    what = [("text", f"Lab name {lab.lab_name}. Containers are named {lab.prefix}<device>."),
            ("text", f"{plural(n_sw, 'switch')} (Arista cEOS), {n_isp} ISP router{'' if n_isp == 1 else 's'} (FRR) "
                     f"and {n_host} test host{'' if n_host == 1 else 's'} (Linux).")]
    if n_sw <= 20:
        what.append(("muted", "Switches: " + ", ".join(sorted(lab.ceos, key=natural)) + "."))
    else:
        what.append(("muted", "Switches: every switch of the lab and border pods, " + str(n_sw) + " in all."))
    left.card("This lab", what, D.ROLE_FILL["leaf"])

    left.card("Memory and host", [
        *([("text", f"About {mem:g} GiB of memory: {n_sw} x {GIB_HIGH} GiB + {GIB_BASE:g} GiB. This is an estimate."),
           ("muted", f"One cEOS used {GIB_LOW} to {GIB_HIGH} GiB as measured on a lab host running one cEOS.")]
          if lab.key == "full" else
          [("text", f"Plan on about {GIB_HIGH} GiB per cEOS (an estimate)."),
           ("text", f"About {mem:g} GiB in all: {n_sw} x {GIB_HIGH} GiB + {GIB_BASE:g} GiB.")]),
        ("head", "The host"),
        ("text", "Ubuntu 24.04 with Docker, containerlab 0.79.0 and the lab images; ansible/lab-host.yml prepares "
                 "it. The cEOS image file comes from Arista and is imported as ceos:4.36.2F; the FRR image is "
                 "quay.io/frrouting/frr:10.2.1."),
        ("text", "The user that runs the lab is not root. Infrahub holds the objects and has run the three "
                 "generators; set INFRAHUB_ADDRESS and INFRAHUB_API_TOKEN."),
    ], D.ROLE_FILL["pod_spine"])

    left.card("Bring up and tear down", [
        ("head", "Bring up"),
        ("cmd", up_command(lab)),
        ("text", "The script writes a new lab directory (--lab-dir DIR to choose it) and prints its path."),
        ("head", "On a small host: stop Infrahub after the renders"),
        ("cmd", stop_command(lab)),
        ("head", "Tear down"),
        ("cmd", down_command()),
        ("text", "It destroys the lab, removes the lab network and the eAPI private keys, and prints "
                 "RESULT down: PASS when no container of the lab is left."),
    ], D.ROLE_FILL["edge"])

    right.card("Log in", [
        ("text", "The lab switch user and password are in <lab dir>/eos.env (EOS_USERNAME, EOS_PASSWORD)."),
        ("text", f"Open the switch CLI, for example on {sw0}:"),
        ("cmd", login_command(lab, sw0)),
        *[x for h in lab.hosts for x in (("text", f"The test host {h['name']} is a Linux container:"),
                                         ("cmd", f"docker exec -it {lab.prefix}{h['name']} sh"))],
    ], D.ROLE_FILL["dmz"])

    sessions = ("There is no peer in this lab, so the switch's fabric sessions stay down." if n_sw == 1 else
                "Every fabric BGP session with a lab peer is Established.")
    right.card("After bring-up: what a pass looks like", [
        ("text", "lab/up.sh checks these itself and ends with a line starting lab up:"),
        ("text", "Every switch answers."),
        ("text", "Each switch's booted config equals its Infrahub render."),
        ("text", sessions),
        ("text", "eAPI is reported for every switch against the lab CA."),
        *([("text", "The FRR ISP containers then bring up their BGP sessions to the edge switches.")]
          if n_isp else []),
    ], D.ROLE_FILL["service_leaf"])

    tests: list[tuple[str, str]] = []
    checks = walk_checks(lab, walks)
    if not walks:
        for t in targets:
            tests += [("text", f"{t['host']} pings its gateway on {t['leaf']}; replies come back."),
                      ("cmd", f"docker exec {lab.prefix}{t['host']} ping -c 3 {t['gateway']}")]
    for name, lines in checks:
        tests.append(("head", name))
        tests += [("text", ln) for ln in lines]
    if walks:
        tests.append(("muted", "Step numbers are those on the walk drawing; steps without a switch in this lab "
                               "are left out."))
        tests.append(("head", "Commands"))
        for t in targets:
            tests.append(("cmd", f"docker exec {lab.prefix}{t['host']} ping -c 3 {t['gateway']}"))
    if targets:
        t = targets[0]
        tests.append(("cmd", f'docker exec -it {lab.prefix}{t["leaf"]} Cli -c "ping vrf {t["vrf"]} {t["gateway"]}"'))
    sc = "<switch container>"
    tests.append(("cmd", f'docker exec -it {lab.prefix}{leaf0} Cli -c "show bgp evpn summary"'))
    if walks:
        tests.append(("cmd", f'docker exec -it {sc} Cli -c "show ip bgp summary"'))
        tests.append(("muted", f"{sc} is {lab.prefix}<switch>, the switch a step names."))
    if tests:
        right.card("What to test after bring-up", tests, D.ROLE_FILL["border_leaf"])

    width = X0 * 2 + 2 * COL_W + GAP
    height = max(left.y, right.y) + 50
    return D.page(width, height, f"Lab run card · {lab.title}",
                  f"How to bring up, log in to, test and tear down the {lab.lab_name} lab",
                  left.parts + right.parts,
                  "Generated from the lab option, lab/up.sh, lab/down.sh and docs/LAB.md; memory is an estimate.")


WALKS_OF = {"full": ("internet", "dc1-dc2"), "dc1-path": ("internet",), "dc1-dc2-path": ("internet", "dc1-dc2"),
            "one-switch": ()}


def lab_walks(fabric, v, lab: Lab, pod: str = "DC1-POD01", vlan: int = 1010, pod_b: str = "DC2-POD01",
              vlan_b: int = 1011, offset: int = 20) -> list[tuple[str, str, Walk]]:
    """The packet walks that apply to this lab: (file part, heading, walk). The lab's own switches are used; for the
    full lab the walks are drawn as for the whole design. The test host is the lab's first host."""
    from diagrams import walks as W
    h = lab.hosts[0]
    host = (h["name"], lab.host_iface, h["leaf"], h["leaf_iface"])
    only = None if lab.key == "full" else set(lab.ceos) | set(lab.standins)
    site = fabric.pods[pod].site
    out = []
    for kind in WALKS_OF[lab.key]:
        if kind == "internet":
            out.append((kind, "Internet walk", W.internet_walk(fabric, v, site, pod, vlan, offset, host, only)))
        else:
            out.append((kind, "DC1 to DC2 walk",
                        W.dci_walk(fabric, v, pod, vlan, pod_b, vlan_b, offset, host, only)))
    return out


HOST_VLAN = {"DC1-POD01": 1010, "DC2-POD01": 1011}


def lab_targets(v, lab: Lab) -> list[dict]:
    """Per test host in a pod with a known segment: the gateway and VRF, computed from the data."""
    from diagrams import walks as W
    out = []
    for h in lab.hosts:
        if h["pod"] in HOST_VLAN:
            seg = W._segment(v, h["pod"], HOST_VLAN[h["pod"]])
            out.append({"host": h["name"], "leaf": h["leaf"], "gateway": W._gateway(v, seg.prefix), "vrf": seg.vrf})
    return out


def lab_pages(fabric, v, lab: Lab) -> dict[str, str]:
    """SVG pages of one lab option, by file name: walk-<option>-<kind>.svg and runcard-<option>.svg."""
    from diagrams import walks as W
    ws = lab_walks(fabric, v, lab)
    out = {f"walk-{lab.key}-{kind}.svg": W.render(fabric, v, w) for kind, _h, w in ws}
    out[f"runcard-{lab.key}.svg"] = render(lab, [(h, w) for _k, h, w in ws], lab_targets(v, lab))
    return out
