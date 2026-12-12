"""Offline render of an Infrahub Jinja2 transform from a query-shaped fixture.

The environment mirrors infrahub_sdk file-based templates (trim_blocks, lstrip_blocks, the SDK's builtin filter
allow-list) with StrictUndefined, so a missing value fails the render.
No keep_trailing_newline: the server render has no final newline (live infrahubctl render check), and the
offline render must equal it byte for byte.
The templates use no netutils filter, so nothing is shimmed: the offline render is the Infrahub render.

Usage: python3 tests/render_harness.py <transform name> <fixture.json>
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import jinja2
import yaml

ROOT = Path(__file__).resolve().parent.parent

SDK_BUILTIN_FILTERS = {   # infrahub_sdk/template/filters.py BUILTIN_FILTERS (names only)
    "abs", "attr", "batch", "capitalize", "center", "count", "d", "default", "dictsort", "e", "escape",
    "filesizeformat", "first", "float", "forceescape", "format", "groupby", "indent", "int", "items", "join",
    "last", "length", "list", "lower", "map", "max", "min", "pprint", "random", "reject", "rejectattr", "replace",
    "reverse", "round", "safe", "select", "selectattr", "slice", "sort", "string", "striptags", "sum", "title",
    "tojson", "trim", "truncate", "unique", "upper", "urlencode", "urlize", "wordcount", "wordwrap", "xmlattr",
}


def environment() -> jinja2.Environment:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT)), trim_blocks=True, lstrip_blocks=True,
                             undefined=jinja2.StrictUndefined)
    for name in list(env.filters):
        if name not in SDK_BUILTIN_FILTERS:
            del env.filters[name]
    return env


def transforms() -> dict[str, dict]:
    """jinja2_transforms of .infrahub.yml by name."""
    cfg = yaml.safe_load((ROOT / ".infrahub.yml").read_text(encoding="utf-8"))
    return {t["name"]: t for t in cfg.get("jinja2_transforms") or []}


def render(transform: str, data: dict) -> str:
    """Render one transform with a query reply (the `data` part of a GraphQL response)."""
    t = transforms()[transform]
    return environment().get_template(t["template_path"]).render(data=data)


if __name__ == "__main__":
    fixture = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
    sys.stdout.write(render(sys.argv[1], fixture["data"]))
