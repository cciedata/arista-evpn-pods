"""python -m diagrams --design NAME --out DIR [--view VIEW] [--pod NAME] [--branch B] [--no-svg]

Reads the fabric from Infrahub (INFRAHUB_ADDRESS, INFRAHUB_API_TOKEN) and writes, under DIR (--view, default all):
  physical/pods/<pod>.dot + .svg     cabling of each pod: racks, devices, every cable with both interface names
  physical/halls/<hall>.dot + .svg   each hall: its pods and the cables to the super-spines
  physical/cables/<pod>.csv          the cable schedule of each pod
  underlay/<pod>.dot, <hall>.dot     eBGP underlay: ASN and Loopback0 per device, one session per fabric cable
  overlay/<pod>.dot, <hall>.dot      EVPN sessions between Loopback0s, route servers, VTEP loopbacks, DCI gateways
  tenancy/<pod>.dot                  each pod with segments: VRFs, segments (VLAN, VNIs, prefix, gateway, RT), pairs
  services/<DC>-edge.dot             ISP, edge and border leaf links with interfaces and addresses
  services/<DC>-dci.dot              DCI circuits with addresses and the EVPN gateway sessions to the other DC
  services/<DC>-firewalls.dot        firewall links, VRF attachments, L2-only VLANs, the DC's VRFs
  management/<DC>.dot                management addresses, subnets, VRF, servers and monitoring targets
and, for every view above plus servers (server connectivity of each pod) and walks (three packet walks), the same
views drawn as SVG pages with no Graphviz, under DIR/pages/<view>/<unit>.svg:
  underlay, overlay   each pod and each hall      tenancy, servers   each pod
  services            <DC>-edge, -dci, -firewalls   management      each DC      walks   a-same-vlan, b-two-pods, e-bum
Each SVG page is checked against the reply (every device, cable and session once, its facts present, no overlap).
--save-reply FILE also writes the Infrahub reply the diagrams read; --from-reply FILE builds every view from such a
file with no Infrahub read, so a code change can be checked against a full-fabric reply offline.
With --pod, only the pages of that pod and of its hall and DC. Each page is checked against the reply (its devices,
sessions and labels exactly once). A full run also checks the whole reply against the pages: every device on a
topology page, every cable, VRF, segment, attachment, VLAN and management address where it belongs, and a
Loopback0 and ASN on every fabric switch. Any finding stops the run with exit code 1 and nothing written.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path

from diagrams import build, fetch, model, svgviews, views

PAGE_VIEWS = (*views.VIEWS, "servers", "walks")      # views drawn as SVG pages (diagrams.svgviews)
VIEW_CHOICES = ("physical", *views.VIEWS, "servers", "walks", "all")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="diagrams", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--design", required=True, help="FabricDesign name (page size)")
    ap.add_argument("--out", required=True, help="output directory")
    ap.add_argument("--view", choices=VIEW_CHOICES, default="all", help="which view to draw (default all)")
    ap.add_argument("--pod", help="only this pod (and its hall and DC)")
    ap.add_argument("--branch", help="Infrahub branch (default: the SDK default branch)")
    ap.add_argument("--save-reply", metavar="FILE", help="also write the Infrahub reply the diagrams read (JSON)")
    ap.add_argument("--from-reply", metavar="FILE", help="build from a reply saved by --save-reply; no Infrahub read")
    ap.add_argument("--no-svg", action="store_true", help="write the DOT source only, no Graphviz render")
    ap.add_argument("--no-pages", action="store_true", help="do not draw the SVG pages (DIR/pages)")
    ap.add_argument("--dot", default="dot", help="Graphviz dot executable")
    ap.add_argument("--render-timeout", type=float, default=120.0, help="seconds per SVG render")
    a = ap.parse_args(argv)
    try:
        chosen = VIEW_CHOICES[:-1] if a.view == "all" else (a.view,)
        logical = [v for v in chosen if v in views.VIEWS]
        page_views = [v for v in chosen if v in PAGE_VIEWS]
        if not a.no_svg and (logical or "physical" in chosen):
            print(f"renderer: {fetch.dot_version(a.dot)}")
        start = time.perf_counter()
        if a.from_reply:
            edges, extra, design = load_reply(Path(a.from_reply))
        elif logical or page_views or a.save_reply:
            edges, extra, design = fetch.fetch_views(fetch.sdk_client(), a.branch, a.design)
        else:
            edges = fetch.fetch_all(fetch.sdk_client(), a.branch, a.design)
        if a.save_reply:
            Path(a.save_reply).write_text(json.dumps({"devices": edges[0], "cables": edges[1], "pods": edges[2],
                                                      "extra": extra, "design": design}, sort_keys=True),
                                          encoding="utf-8")
            print(f"reply saved: {a.save_reply}")
        print(f"read: {len(edges[0])} devices, {len(edges[1])} cables, {len(edges[2])} pods"
              + (f", {', '.join(f'{len(e)} {k}' for k, e in extra.items())}" if logical or page_views else "")
              + f" ({time.perf_counter() - start:.1f} s)")
        fabric = model.parse(*edges)
        files = {}
        if "physical" in chosen:
            files.update({f"physical/{k}": t for k, t in build.build_all(fabric, a.pod).items()})
        if logical:
            files.update(views.build_views(fabric, views.parse_views(edges[0], extra, design), logical, a.pod))
        pages = {}
        if page_views and not a.no_pages:
            pages = {f"pages/{k}": t for k, t in svgviews.build_pages(
                fabric, views.parse_views(edges[0], extra, design), a.pod, set(page_views)).items()}
            files.update(pages)
        out = Path(a.out)
        for rel, text in sorted(files.items()):
            path = out / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            if path.suffix == ".dot" and not a.no_svg:
                fetch.render_svg(a.dot, path, a.render_timeout)
        kinds = Counter("/".join(r.split("/")[:-1]) for r in files)
        print(f"written: {', '.join(f'{n} {k}' for k, n in sorted(kinds.items()))} -> {out} "
              f"({'DOT only' if a.no_svg else 'DOT + SVG'}{', SVG pages' if pages else ''}); checks: 0 findings "
              f"({time.perf_counter() - start:.1f} s)")
    except (fetch.FetchError, model.ModelError, ValueError) as ex:
        print(f"ERROR: {ex}", file=sys.stderr)
        return 1
    return 0


def load_reply(path: Path) -> tuple[tuple[list, list, list], dict, dict]:
    """The reply written by --save-reply: (devices, cables, pods), {kind: edges}, design node."""
    try:
        r = json.loads(path.read_text(encoding="utf-8"))
        return (r["devices"], r["cables"], r["pods"]), r["extra"], r["design"]
    except (OSError, ValueError, KeyError) as ex:
        raise ValueError(f"cannot read the saved reply {path}: {ex}") from ex


if __name__ == "__main__":
    sys.exit(main())
