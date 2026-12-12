#!/usr/bin/env python3
"""Print the plan table of one pod from a pod_site query result (offline, plan-only review).

Usage: pod_plan_table.py <query-result.json> --pod <name> [--json]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from generators import pod_plan  # noqa: E402

HEADER = ("device", "role", "model", "rack", "U", "ASN", "loopback0", "VTEP", "uplinks (local->peer:port)")
LINK_HEADER = ("A device", "A port", "A address", "B device", "B port", "B address", "role")
L2VLAN_HEADER = ("L2-only VLAN", "VLAN", "subnet", "gateway", "gateway units")
ATTACHMENT_HEADER = ("attachment", "VLAN", "VRF", "subnet", "cluster address", "cluster ASN")


def _print(rows) -> None:
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths, strict=False)).rstrip())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("result")
    ap.add_argument("--pod", required=True)
    ap.add_argument("--json", action="store_true", help="print the canonical plan JSON instead of the table")
    a = ap.parse_args()
    data = json.loads(Path(a.result).read_text(encoding="utf-8"))
    data = data.get("data", data)
    try:
        plan = pod_plan.build(pod_plan.parse(data, a.pod))
    except pod_plan.PlanError as exc:
        print(f"PLAN ERROR: {exc}", file=sys.stderr)
        return 1
    if a.json:
        print(pod_plan.to_json(plan), end="")
        return 0
    rows = [HEADER, *pod_plan.table(plan)]
    widths = [max(len(r[i]) for r in rows) for i in range(len(HEADER) - 1)]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths, strict=False)) + "  " + r[-1])
    for title, head, body in (("External and DCI links", LINK_HEADER, pod_plan.link_table(plan)),
                              ("Firewall attachments", ATTACHMENT_HEADER, pod_plan.attachment_table(plan)),
                              ("DMZ L2-only VLANs", L2VLAN_HEADER, pod_plan.l2vlan_table(plan))):
        if body:
            print(f"\n{title}")
            _print([head, *body])
    print(f"\n{plan.pod}: {len(plan.devices)} devices, {len(plan.links)} links, {len(plan.racks)} racks, "
          f"{len(plan.pairs)} ESI pairs, {len(plan.segments)} segments, block {plan.allocation_block}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
