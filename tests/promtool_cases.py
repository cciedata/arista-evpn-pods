"""Write the alert rule file and its promtool unit tests rendered from objects/07-design.yml.

    python3 tests/promtool_cases.py --out <dir> [--broken]

--broken gives every healthy series the bad values, so `promtool test rules` on that copy must fail (negative
control). Run from the repository root (the lab runner runs it inside the git archive of the commit under test).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from monitoring import rules  # noqa: E402
from monitoring.design import parse_design  # noqa: E402

TESTS_FILE = "prometheus-rules.test.yml"


def real_design() -> dict:
    for doc in yaml.safe_load_all((ROOT / "objects" / "07-design.yml").read_text()):
        for row in (doc or {}).get("spec", {}).get("data", []):
            if row.get("name") == "global":
                reply = {"FabricDesign": {"edges": [{"node": {k: {"value": v} for k, v in row.items()}}]},
                         "LocationSite": {"edges": []}}
                return parse_design(reply)
    raise SystemExit("no global FabricDesign row in objects/07-design.yml")


def dump(doc: dict) -> str:
    return yaml.safe_dump(doc, sort_keys=False, default_flow_style=False, width=float("inf"))


def files(d: dict, broken: bool = False) -> dict[str, str]:
    return {rules.RULES_FILE: dump(rules.rules(d)), TESTS_FILE: dump(rules.promtool_tests(d, broken=broken))}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--out", required=True)
    ap.add_argument("--broken", action="store_true")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    for name, text in files(real_design(), a.broken).items():
        (out / name).write_text(text, encoding="utf-8")
        print(f"written: {out / name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
