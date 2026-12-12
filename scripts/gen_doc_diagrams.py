#!/usr/bin/env python3
"""Write every drawing of the docs under docs/diagrams/, and its index docs/diagrams/README.md. No Infrahub needed.

The fabric is planned offline from objects/ and objects-scale/ (scripts/scale_plan.py) and turned into the reply the
diagram queries return, with the device types, port maps and server ports added. From that reply:
  docs/diagrams/<name>.svg           the block-and-arrow drawings of the docs (diagrams/docdraw.py)
  docs/diagrams/walks/<walk>.svg     the packet walks of the design (diagrams/walks.py)
  docs/diagrams/lab/<option>.svg, .html, walk-<option>-<kind>.svg, runcard-<option>.svg
                                     the topology page, clickable page, walks and run card of each lab option
Running it twice gives identical files.

Usage: python3 scripts/gen_doc_diagrams.py [--out docs/diagrams]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from diagrams import clickable, docdraw, labs, model, runcard, svgviews, views  # noqa: E402
from tests.test_diagram_views import offline_reply  # noqa: E402
from tests.test_lab_options import INV  # noqa: E402

PRIVATE = {"cicd-flow.svg", "cicd-approval.svg"}        # drawings of docs that are not published go under private/

DOC_FIGURES = {
    "build-order.svg": ("BUILD.md", "The build order from a clean machine to rendered startup-configs."),
    "build-ci.svg": ("BUILD.md", "The checks of a pull request, the merge and the build artifact."),
    "design-fabric.svg": ("DESIGN.md", "Pods, border pod, edge, ISPs and the other DC against the super-spines."),
    "design-pod-cabling.svg": ("DESIGN.md", "Servers to leaves, leaves to pod spines, spines to the super-spine plane."),
    "design-route-types.svg": ("DESIGN.md", "Which EVPN route types pass between each pair of tiers."),
    "design-stretched-walk.svg": ("DESIGN.md", "One frame of a stretched VLAN from a server in one pod to a server in the next."),
    "design-bum.svg": ("DESIGN.md", "An ARP broadcast inside a pod: one unicast copy per VTEP, none outside the pod."),
    "lab-layout.svg": ("LAB.md", "The pods of the full lab, the DCI links and the ISP routers."),
    "lab-bringup.svg": ("LAB.md", "What lab/up.sh does, in order."),
    "design-build-deploy.svg": ("DESIGN.md", "From objects in Infrahub to a push on the switches."),
}


def build_reply() -> tuple[tuple[list, list, list], dict, dict]:
    """The reply of the diagram queries for the full scale, planned offline (tests/test_diagram_views.offline_reply)."""
    return offline_reply()


def build_files() -> dict[str, str]:
    """{path under docs/diagrams: text}, everything except the index."""
    (d, c, p), extra, design = build_reply()
    fabric = model.parse(d, c, p)
    v = views.parse_views(d, extra, design)
    files: dict[str, str] = {}
    for name, svg in docdraw.build_all().items():
        files[("private/" if name in PRIVATE else "") + name] = svg
    files.update({f"walks/{k.split('/')[-1]}": s for k, s in svgviews.build_pages(fabric, v, None, {"walks"}).items()})
    for key in labs.OPTION_TITLES:
        lab = labs.lab_for(key, INV)
        page = labs.build(fabric, v, lab)
        found = labs.problems(page)
        if found:
            raise ValueError(f"lab page {key}: {found[:3]}")
        files[f"lab/{key}.svg"] = page.svg
        files[f"lab/{key}.html"] = clickable.render(page)
        files.update({f"lab/{k}": s for k, s in runcard.lab_pages(fabric, v, lab).items()})
    return files


def index(files: dict[str, str]) -> str:
    out = ["# Diagrams", "",
           "Every file here is written by `python3 scripts/gen_doc_diagrams.py`; do not edit them by hand.", "",
           "## Drawings used in the docs", ""]
    for name, (doc, what) in DOC_FIGURES.items():
        if name not in PRIVATE:
            out.append(f"- [{name}]({name}): {what} Used in `{doc}`.")
    out += ["", "## Packet walks of the design", ""]
    for k in sorted(f for f in files if f.startswith("walks/")):
        out.append(f"- [{k[6:]}]({k})")
    out += ["", "Used in `DESIGN.md`, together with the walks of the full lab below.", "", "## Lab options", "",
            "For each option: the topology page, the clickable page (click a switch for its commands), the packet "
            "walks and the run card. See [LAB.md](../LAB.md).", ""]
    for key, title in labs.OPTION_TITLES.items():
        out.append(f"- {title}: [topology](lab/{key}.svg), [clickable](lab/{key}.html), "
                   f"[run card](lab/runcard-{key}.svg)"
                   + "".join(f", [{k[len('walk-' + key + '-'):-4]} walk](lab/{k})" for k in sorted(
                       f[4:] for f in files if f.startswith(f"lab/walk-{key}-"))))
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(ROOT / "docs" / "diagrams"))
    a = ap.parse_args(argv)
    out = Path(a.out)
    files = build_files()
    files["README.md"] = index(files)
    for rel, text in sorted(files.items()):
        path = out / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    print(f"written {len(files)} files under {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
