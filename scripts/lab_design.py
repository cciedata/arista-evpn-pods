#!/usr/bin/env python3
"""Write the lab design file: every FabricDesign attribute as stored in Infrahub, as one JSON object.

  lab_design.py --address URL --token-env VAR --branch main --design global --out design.json

The lab test tools (lab/fullab/*.py) read their limits, timers and monitoring values from this file (--design). It holds
every attribute of the FabricDesign schema, so a key a tool needs is never missing because the file was cut to one
tool's set. The token is read from the named environment variable only.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
KIND = "FabricDesign"


class LabDesignError(Exception):
    pass


def schema_attributes(schema_file: Path) -> list[str]:
    """Attribute names of FabricDesign in a schema file (offline)."""
    doc = yaml.safe_load(schema_file.read_text())
    for n in doc.get("nodes") or []:
        if n.get("namespace", "") + n.get("name", "") == KIND:
            return [a["name"] for a in n.get("attributes") or []]
    raise LabDesignError(f"no {KIND} node in {schema_file}")


def design_dict(names, node) -> dict:
    """{attribute: value} for every name, sorted by name; an attribute the node lacks is an error."""
    missing = [a for a in names if not hasattr(node, a)]
    if missing:
        raise LabDesignError(f"{KIND} object lacks attributes {missing}")
    return {a: getattr(node, a).value for a in sorted(names)}


def unset_keys(d: dict) -> list[str]:
    """Attributes with no value (None or empty string)."""
    return sorted(k for k, v in d.items() if v is None or v == "")


def write(d: dict, out: Path) -> None:
    out.write_text(json.dumps(d, indent=1, sort_keys=True, default=str) + "\n")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--address", required=True)
    ap.add_argument("--token-env", required=True)
    ap.add_argument("--branch", required=True)
    ap.add_argument("--design", required=True, help="name of the FabricDesign object")
    ap.add_argument("--out", required=True, type=Path)
    a = ap.parse_args(argv)
    from monitoring import targets
    try:
        c = targets.sdk_client(a.address, a.token_env)
        names = c.schema.get(kind=KIND, branch=a.branch, refresh=True).attribute_names
        d = design_dict(names, c.get(kind=KIND, name__value=a.design, branch=a.branch))
    except Exception as e:  # noqa: BLE001 - one line, then exit 1
        print(f"lab_design: FAIL {type(e).__name__}: {e}"[:400], file=sys.stderr)
        return 1
    write(d, a.out)
    print(f"lab_design: {len(d)} attributes of {KIND} {a.design} written to {a.out}")
    unset = unset_keys(d)
    if unset:   # a lab tool that reads one of these stops with a missing-value error
        print(f"lab_design: WARNING: {len(unset)} attribute(s) not set in Infrahub: {unset}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
