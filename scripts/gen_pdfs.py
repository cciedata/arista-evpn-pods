#!/usr/bin/env python3
"""Write the PDFs of the docs under docs/pdf/, with docs/pdf/SOURCES.txt and docs/pdf/README.md. No Infrahub needed.

Built only from files in the repository:
  DESIGN.pdf          docs/DESIGN.md with its drawings
  LAB.pdf             docs/LAB.md with its drawings
  lab-<option>.pdf    one per lab option (full, one-switch, dc1-path, dc1-dc2-path): title page, topology, packet walks,
                      run card, from docs/LAB.md and docs/diagrams/lab/
  fabric-diagrams.pdf every page `python -m diagrams` draws for the lab set (objects/), one page per drawing, with a
                      contents page; the reply is planned offline from objects/ (tests/test_diagram_views.offline_reply)
docs/pdf/SOURCES.txt lists the sha256 of every file each PDF was built from; tests/test_pdfs.py recomputes them
without a browser and fails when a PDF is stale or missing. Hashes are taken after the strip rule of the export
(decision tags removed) and with LF line ends, so the private and the public copy of a file give the same hash.

Needs the python packages markdown and playwright with Chromium (only to build, not to run the test).

Usage: python3 scripts/gen_pdfs.py [--only NAME ...]      NAME = DESIGN, LAB, lab-full, ..., fabric-diagrams
"""
from __future__ import annotations

import argparse
import hashlib
import html
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
OUT = DOCS / "pdf"
GEN = "scripts/gen_pdfs.py"
STRIP = re.compile(r"\s*\[(?:decision):[^\]]*\]")        # same rule as the strip line of the export list
LAB_KEYS = ("full", "one-switch", "dc1-path", "dc1-dc2-path")
NAMES = ["DESIGN", "LAB", *[f"lab-{k}" for k in LAB_KEYS], "fabric-diagrams"]
WALK_ORDER = ("internet", "dc1-dc2")     # the order of docs/LAB.md
VIEW_ORDER = ("underlay", "overlay", "tenancy", "services", "management", "servers", "walks")
IMG = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)\)")

# page geometry (mm): margins, and the smallest sheet on which a drawing is at least MIN_SCALE mm per drawing pixel
M_SIDE, M_TOP, M_BOT, CAP_H = 12, 12, 16, 9
SHEETS = (("A4", 210, 297), ("A3", 297, 420), ("A2", 420, 594), ("A1", 594, 841))
MIN_SCALE = 0.1
WIDE = 1.4            # a drawing wider than this (width / height) in a document goes on its own landscape page


# ------------------------------------------------------------------ sources and hashes

def norm_bytes(rel: str) -> bytes:
    raw = (ROOT / rel).read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    return STRIP.sub("", text).replace("\r\n", "\n").encode("utf-8")


def sha(rel: str) -> str:
    return hashlib.sha256(norm_bytes(rel)).hexdigest()


def rel(p: Path) -> str:
    return p.relative_to(ROOT).as_posix()


def md_images(md_rel: str) -> list[str]:
    base = (ROOT / md_rel).parent
    text = (ROOT / md_rel).read_text(encoding="utf-8")
    return sorted({rel((base / m.group(2)).resolve()) for m in IMG.finditer(text) if not m.group(2).startswith("http")})


def source_files(name: str) -> list[str]:
    """Repo-relative paths the PDF `name` is built from, sorted."""
    if name in ("DESIGN", "LAB"):
        md = f"docs/{name}.md"
        files = [md, *md_images(md)]
    elif name.startswith("lab-"):
        key = name[4:]
        d = DOCS / "diagrams" / "lab"
        files = ["docs/LAB.md", rel(d / f"{key}.svg"), rel(d / f"runcard-{key}.svg"),
                 *[rel(p) for p in d.glob(f"walk-{key}-*.svg")]]
    elif name == "fabric-diagrams":
        files = [rel(p) for p in (ROOT / "objects").rglob("*") if p.is_file()]
        files += [rel(p) for p in (ROOT / "diagrams").rglob("*.py")]
        files += [rel(p) for p in (ROOT / "generators").glob("*.py")]
        files += ["scripts/scale_plan.py", "scripts/build_pod_fixture.py", "tests/test_diagram_views.py"]
    else:
        raise KeyError(name)
    files = sorted({*files, GEN})
    bad = [f for f in files if "CICD" in f or "/private/" in f]
    if bad:
        raise ValueError(f"{name}: private source in a shipped PDF: {bad}")
    return files


def digest(name: str) -> dict[str, str]:
    return {f: sha(f) for f in source_files(name)}


def short(name: str) -> str:
    return hashlib.sha256("".join(f"{h} {f}\n" for f, h in digest(name).items()).encode()).hexdigest()[:12]


def sources_text() -> str:
    out = ["# Written by scripts/gen_pdfs.py. The sha256 of every file each PDF was built from (decision tags removed,",
           "# LF line ends). tests/test_pdfs.py recomputes these; a changed source makes its PDF stale.", ""]
    for n in NAMES:
        out.append(f"[{n}.pdf]")
        out += [f"{h}  {f}" for f, h in digest(n).items()]
        out.append("")
    return "\n".join(out)


def parse_sources(text: str) -> dict[str, dict[str, str]]:
    cur, out = None, {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.fullmatch(r"\[(.+)\.pdf\]", line)
        if m:
            cur = out.setdefault(m.group(1), {})
        elif cur is not None:
            h, _, f = line.partition("  ")
            cur[f] = h
    return out


# ------------------------------------------------------------------ page helpers

def svg_size(path: Path) -> tuple[float, float]:
    head = path.read_text(encoding="utf-8")[:600]
    m = re.search(r'viewBox="[-\d.]+ [-\d.]+ ([\d.]+) ([\d.]+)"', head)
    if not m:
        raise ValueError(f"{path}: no viewBox")
    return float(m.group(1)), float(m.group(2))


def pick(w: float, h: float, force_land: bool = False) -> tuple[str, float, float]:
    """(page class, page width mm, page height mm): landscape unless the drawing is tall; the smallest sheet on which
    it is drawn at MIN_SCALE mm per pixel or more, else A1."""
    land = force_land or w / h >= 0.8
    for i, (nm, a, b) in enumerate(SHEETS):
        pw, ph = (b, a) if land else (a, b)
        scale = min((pw - 2 * M_SIDE) / w, (ph - M_TOP - M_BOT - CAP_H) / h)
        if scale >= MIN_SCALE or i == len(SHEETS) - 1:
            return f"{nm}{'L' if land else 'P'}", pw, ph
    raise AssertionError


def fig_section(url: str, w: float, h: float, caption: str, reg: dict, anchor: str = "") -> str:
    cls, pw, ph = pick(w, h)
    reg[cls] = (pw, ph)
    aw, ah = pw - 2 * M_SIDE - 1, ph - M_TOP - M_BOT - CAP_H - 2
    ident = f' id="{anchor}"' if anchor else ""
    return (f'<section class="fig" style="page:{cls}"{ident}><div class="cap">{html.escape(caption)}</div>'
            f'<img src="{url}" style="width:{aw}mm;height:{ah}mm"></section>')


CSS = """
@page{size:210mm 297mm;margin:18mm 16mm 20mm 16mm}
%PAGES%
body{font-family:Inter,"Liberation Sans",Arial,sans-serif;font-size:10.5pt;line-height:1.5;color:#1b1f24}
h1{font-size:18pt;margin:0 0 12pt}
h2{font-size:16pt;break-after:avoid;margin:20pt 0 6pt;border-bottom:1px solid #c9d1d9;padding-bottom:4pt}
h3,h4{font-size:12.5pt;margin:16pt 0 4pt;break-after:avoid}
p:has(>img){break-inside:avoid;margin:0}
img{display:block;object-fit:contain;object-position:top center}
.doc img{max-width:100%;max-height:235mm;width:auto;height:auto;margin:8pt auto;break-inside:avoid}
pre{background:#f3f5f7;border:1px solid #d8dde2;border-radius:4px;padding:8pt;font-size:8.2pt;line-height:1.35;
white-space:pre-wrap;word-break:break-word;break-inside:avoid}
code{font-family:"DejaVu Sans Mono","Liberation Mono",monospace;font-size:9pt;background:#f3f5f7;padding:0 2pt}
pre code{background:none;padding:0;font-size:inherit}
table{border-collapse:collapse;width:100%;font-size:9pt;margin:8pt 0}
tr{break-inside:avoid}
thead{display:table-header-group}
th,td{border:1px solid #c9d1d9;padding:3pt 5pt;text-align:left;vertical-align:top}
th{background:#eef1f4}
a{color:#0b4f8a;text-decoration:none}
.title{height:240mm;display:flex;flex-direction:column;justify-content:center;break-after:page}
.title h1{font-size:32pt;border:0;margin-bottom:10pt}.title h2{font-size:22pt;border:0;margin:0 0 14pt}
.title p{font-size:13pt;color:#4a5560;margin:4pt 0}.title p.small{font-size:9pt;color:#6b7580;margin-top:24pt}
.fig{break-before:page;text-align:center}
.cap{height:%CAPH%mm;font-size:10pt;font-weight:600;text-align:left;color:#33404d;line-height:6mm}
.toc td,.toc th{font-size:8.5pt;padding:1pt 6pt;line-height:1.25}.toc td.n{text-align:right;width:14mm}
"""


def page_html(body: str, reg: dict, base: str = "") -> str:
    rules = "\n".join(f"@page {c}{{size:{w}mm {h}mm;margin:{M_TOP}mm {M_SIDE}mm {M_BOT}mm}}" for c, (w, h) in sorted(reg.items()))
    css = CSS.replace("%PAGES%", rules).replace("%CAPH%", str(CAP_H - 2))
    b = f'<base href="{base}">' if base else ""
    return f'<!doctype html><html><head><meta charset="utf-8">{b}<style>{css}</style></head><body>{body}</body></html>'


def title_page(h1: str, h2: str, lines: list[str], note: str) -> str:
    sub = f"<h2>{html.escape(h2)}</h2>" if h2 else ""
    ps = "".join(f"<p>{html.escape(x)}</p>" for x in lines)
    return f'<section class="title"><h1>{h1}</h1>{sub}{ps}<p class="small">{html.escape(note)}</p></section>'


def fix_links(body: str) -> str:
    """Links to other files and to anchors that do not exist become plain text; a PDF has no file tree."""
    ids = set(re.findall(r'\sid="([^"]+)"', body))

    def one(m: re.Match) -> str:
        href = m.group(1)
        keep = href.startswith(("http://", "https://")) or (href.startswith("#") and href[1:] in ids)
        return m.group(0) if keep else f"<span>{m.group(2)}</span>"
    return re.sub(r'<a href="([^"]*)">(.*?)</a>', one, body, flags=re.S)


# ------------------------------------------------------------------ documents

def doc_body(md_rel: str, reg: dict) -> str:
    import markdown
    text = (ROOT / md_rel).read_text(encoding="utf-8")
    text = STRIP.sub("", text)
    text = re.sub(r"\A#[^\n]*\n+", "", text)                      # the title page replaces the first H1
    body = markdown.markdown(text, extensions=["tables", "fenced_code", "toc", "sane_lists"])
    base = (ROOT / md_rel).parent

    def img(m: re.Match) -> str:
        alt, src = html.unescape(m.group(1)), m.group(2)
        w, h = svg_size(base / src)
        if w / h > WIDE:
            return fig_section(src, w, h, alt, reg)
        return m.group(0)
    body = re.sub(r'<p><img alt="([^"]*)" src="([^"]+)"\s*/?></p>', img, body)
    return fix_links(f'<div class="doc">{body}</div>')


def build_doc(name: str) -> tuple[str, dict]:
    reg: dict = {}
    md = f"docs/{name}.md"
    title = {"DESIGN": "Design", "LAB": "Lab"}[name]
    tp = title_page(f"Arista pod fabric &middot; {title}", "", [f"{md} with its drawings"],
                    f"Built by scripts/gen_pdfs.py from the committed sources, source hash {short(name)}")
    return page_html(tp + doc_body(md, reg), reg, f"file://{DOCS}/"), reg


def lab_info() -> dict[str, dict]:
    """{option: {name, line}}: the heading of each option and the one-line summary from the option table of docs/LAB.md."""
    text = (DOCS / "LAB.md").read_text(encoding="utf-8")
    heads = re.findall(r"^## ([^\n]+)\n\n### What it contains", text, flags=re.M)
    rows = re.findall(r"^\| \[([\w-]+)\]\(#[\w-]+\) \| (\d+) \| (\d+) \| (\d+) \| about ([\d.]+ GiB) \|", text, flags=re.M)
    if len(heads) != len(LAB_KEYS) or [r[0] for r in rows] != list(LAB_KEYS):
        raise ValueError(f"docs/LAB.md: expected the options {LAB_KEYS}; found {heads} and {[r[0] for r in rows]}")
    out = {}
    for head, (key, sw, isp, hosts, mem) in zip(heads, rows):
        out[key] = {"name": head, "line": f"{sw} cEOS switch{'es' if sw != '1' else ''}, {isp} ISP router{'s' if isp != '1' else ''} "
                                          f"(FRR), {hosts} test host{'s' if hosts != '1' else ''}; plan for about {mem} of memory."}
    return out


def build_lab(key: str) -> tuple[str, dict]:
    info = lab_info()[key]
    d = DOCS / "diagrams" / "lab"
    walks = sorted(d.glob(f"walk-{key}-*.svg"), key=lambda w: (WALK_ORDER.index(w.stem[len(f'walk-{key}-'):]) if w.stem[len(f'walk-{key}-'):] in WALK_ORDER else 99, w.name))
    pages = [("Topology", d / f"{key}.svg"), *[(walk_title(w, key), w) for w in walks], ("Run card", d / f"runcard-{key}.svg")]
    contents = ["Topology", *[t for t, _ in pages[1:-1]], "Run card"]
    reg: dict = {}
    tp = title_page("Arista pod fabric &middot; Lab", info["name"], [info["line"], "Pages: " + ", ".join(contents) + "."],
                    f"Built by scripts/gen_pdfs.py from docs/LAB.md and docs/diagrams/lab, source hash {short('lab-' + key)}")
    secs = []
    for cap, p in pages:
        w, h = svg_size(p)
        secs.append(fig_section(f"file://{p}", w, h, f"{info['name']}: {cap}", reg))
    return page_html(tp + "".join(secs), reg), reg


def walk_title(p: Path, key: str) -> str:
    kind = p.stem[len(f"walk-{key}-"):]
    return {"internet": "Packet walk, internet", "dc1-dc2": "Packet walk, DC1 to DC2"}.get(kind, f"Packet walk, {kind}")


def fabric_pages(tmp: Path) -> list[tuple[str, str, Path]]:
    """[(view, unit, svg)] of the lab set (objects/), drawn by `python -m diagrams --from-reply` with no Infrahub."""
    import json
    sys.path.insert(0, str(ROOT))
    from scripts import scale_plan
    from tests.test_diagram_views import offline_reply
    results = scale_plan.plan_all(ROOT / "objects", None)
    objects = scale_plan.load_objects(ROOT / "objects", None)
    (d, c, p), extra, design = offline_reply(results, objects)
    reply = tmp / "reply.json"
    reply.write_text(json.dumps({"devices": d, "cables": c, "pods": p, "extra": extra, "design": design}, sort_keys=True))
    out = tmp / "out"
    run = subprocess.run([sys.executable, "-m", "diagrams", "--design", "global", "--from-reply", str(reply), "--out", str(out),
                          "--no-svg"], cwd=ROOT, capture_output=True, text=True)
    if run.returncode:
        raise RuntimeError(f"python -m diagrams failed:\n{run.stdout}\n{run.stderr}")
    pages = [(f.parent.name, f.stem, f) for f in (out / "pages").glob("*/*.svg")]
    rank = {v: i for i, v in enumerate(VIEW_ORDER)}
    return sorted(pages, key=lambda t: (rank.get(t[0], 99), t[0], t[1]))


def build_fabric(tmp: Path) -> tuple[str, dict]:
    pages = fabric_pages(tmp)
    reg: dict = {"A4P": (210, 297)}
    rows, secs = [], []
    for i, (view, unit, f) in enumerate(pages):
        w, h = svg_size(f)
        secs.append(fig_section(f"file://{f}", w, h, f"{view}: {unit}", reg, f"p{i}"))
        rows.append(f'<tr><td>{view}</td><td>{unit}</td><td class="n"><a href="#p{i}">{i + 2}</a></td></tr>')
    toc = ('<section class="toc" style="page:A4P"><h1>Arista pod fabric &middot; Fabric diagrams</h1>'
           f"<p>The {len(pages)} drawings of the lab set (the pods of <code>objects/</code>: DC1-POD01, DC1-POD02, DC2-POD01, the border "
           "pods, halls and DCs), one per page, as <code>python -m diagrams</code> draws them from a reply planned offline. "
           f"Source hash {short('fabric-diagrams')}.</p><table class=\"toc\"><tr><th>View</th><th>Unit</th><th>Page</th></tr>"
           + "".join(rows) + "</table></section>")
    return page_html(toc + "".join(secs), reg), reg


# ------------------------------------------------------------------ rendering

FOOTER = ('<div style="font-size:8px;width:100%;text-align:center;font-family:Arial,sans-serif;color:#555">'
          '<span class="pageNumber"></span> / <span class="totalPages"></span></div>')


def render(browser, html_text: str, tmp: Path, pdf: Path) -> None:
    f = tmp / (pdf.stem + ".html")
    f.write_text(html_text, encoding="utf-8")
    pg = browser.new_page()
    pg.goto(f"file://{f}")
    pg.wait_for_timeout(1500)
    args = dict(path=str(pdf), prefer_css_page_size=True, print_background=True, display_header_footer=True,
                header_template="<span></span>", footer_template=FOOTER)
    try:
        pg.pdf(outline=True, tagged=True, **args)
    except TypeError:
        pg.pdf(**args)
    pg.close()


def readme() -> str:
    info = lab_info()
    lines = ["# PDF copies of the docs", "",
             "These PDFs are written by `python scripts/gen_pdfs.py`; do not edit them by hand. Each is built only from files in "
             "this repository, so you can read the design, the lab and the drawings without a browser or a clone.", "",
             "| PDF | What it is |", "| --- | --- |",
             "| `DESIGN.pdf` | `docs/DESIGN.md` with its drawings. Wide drawings are on their own landscape pages. |",
             "| `LAB.pdf` | `docs/LAB.md` with its drawings. |"]
    for k in LAB_KEYS:
        lines.append(f"| `lab-{k}.pdf` | The lab option `{k}` alone: a title page, the topology, the packet walks "
                     "that apply and the run card with the commands. |")
    lines += ["| `fabric-diagrams.pdf` | Every drawing of the 72-switch lab (the pods in `objects/`), one per page, with a contents page "
              "that lists the view, the unit and the page number. |", "",
              "`SOURCES.txt` lists the sha256 of every file each PDF was built from. `tests/test_pdfs.py` recomputes them and "
              "fails when a source changed and its PDF was not rebuilt, or when a PDF is missing.", "",
              "## Rebuild", "",
              "Install the packages `markdown` and `playwright`, then `playwright install chromium`, and run:", "",
              "```", "python scripts/gen_pdfs.py", "```", "",
              "To rebuild one PDF, name it: `python scripts/gen_pdfs.py --only lab-full`. Rebuild after you change a doc or a "
              "drawing (`python scripts/gen_doc_diagrams.py` first), then commit the PDFs and `SOURCES.txt` with the change. "
              "A rebuild gives the same pages; the bytes differ because a PDF stores its creation time.", ""]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", nargs="+", choices=NAMES, help="build only these PDFs")
    a = ap.parse_args(argv)
    names = a.only or NAMES
    from playwright.sync_api import sync_playwright
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as t, sync_playwright() as p:
        tmp = Path(t)
        browser = p.chromium.launch()
        for n in names:
            if n in ("DESIGN", "LAB"):
                text, _ = build_doc(n)
            elif n == "fabric-diagrams":
                text, _ = build_fabric(tmp)
            else:
                text, _ = build_lab(n[4:])
            render(browser, text, tmp, OUT / f"{n}.pdf")
            print(f"{n}.pdf  {(OUT / f'{n}.pdf').stat().st_size // 1024} KiB")
        browser.close()
    (OUT / "SOURCES.txt").write_text(sources_text(), encoding="utf-8")
    (OUT / "README.md").write_text(readme(), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
