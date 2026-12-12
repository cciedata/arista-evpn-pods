#!/usr/bin/env python3
"""Plan every pod of the fabric offline (objects plus an overlay such as objects-scale) and print one row per pod
with its counts and plan time, then the totals per DC. No Infrahub needed.

Usage: scale_plan.py [--objects objects] [--overlay objects-scale] [--tables]
--tables also prints each pod's device table (scripts/pod_plan_table.py layout).
"""
from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from generators import pod_plan  # noqa: E402
from scripts.build_pod_fixture import build, load_objects  # noqa: E402

HEADER = ("pod", "site", "hall", "type", "devices", "switches", "links", "interfaces", "prefixes", "ms")
STANDINS = {pod_plan.ROLE_FIREWALL, pod_plan.ROLE_ISP}       # not switches


def run_order(objects: dict) -> list[str]:
    """Border pods first (their run writes the super-spines), then the rest by site and pod index."""
    types = {t["name"]: t for t in objects["FabricPodType"]}
    pods = objects["FabricPod"]
    return [p["name"] for p in sorted(pods, key=lambda p: (types[p["pod_type"]].get("pod_class") != "border",
                                                           p["site"], p["pod_index"]))]


def plan_all(objects_dir: Path = ROOT / "objects", overlay_dir: Path | None = None):
    """[(pod name, query result, plan, plan seconds)] in run order."""
    objects = load_objects(objects_dir, overlay_dir)
    out = []
    for name in run_order(objects):
        data = build(name, loaded=objects)
        start = time.perf_counter()
        plan = pod_plan.build(pod_plan.parse(data))
        out.append((name, data, plan, time.perf_counter() - start))
    return out


def rows(results) -> list[tuple[str, ...]]:
    out = []
    for name, data, plan, seconds in results:
        node = data["FabricPod"]["edges"][0]["node"]
        switches = sum(1 for dv in plan.devices if dv.role not in STANDINS)
        out.append((name, plan.site, node["hall"]["node"]["name"]["value"],
                    node["pod_type"]["node"]["name"]["value"], str(len(plan.devices)), str(switches),
                    str(len(plan.links)), str(len(plan.interfaces)), str(len(plan.prefixes)), f"{seconds * 1000:.0f}"))
    return out


def totals(table) -> dict[str, Counter]:
    by_site: dict[str, Counter] = {}
    for r in table:
        c = by_site.setdefault(r[1], Counter())
        for i, key in enumerate(HEADER[4:9], start=4):
            c[key] += int(r[i])
    by_site["total"] = sum(by_site.values(), Counter())
    return by_site


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--objects", default=str(ROOT / "objects"))
    ap.add_argument("--overlay")
    ap.add_argument("--tables", action="store_true")
    a = ap.parse_args()
    try:
        results = plan_all(Path(a.objects), Path(a.overlay) if a.overlay else None)
    except pod_plan.PlanError as exc:
        print(f"PLAN ERROR: {exc}", file=sys.stderr)
        return 1
    table = [HEADER, *rows(results)]
    widths = [max(len(r[i]) for r in table) for i in range(len(HEADER))]
    for r in table:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip())
    print()
    for site, c in totals(table[1:]).items():
        print(f"{site}: " + ", ".join(f"{c[k]} {k}" for k in HEADER[4:9]))
    if a.tables:
        for name, _data, plan, _s in results:
            print(f"\n{name}")
            for r in pod_plan.table(plan):
                print("  ".join(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
