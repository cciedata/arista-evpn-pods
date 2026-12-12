#!/usr/bin/env python3
"""PR check: rendered-diff report of the affected switches, offline (no Infrahub on GitHub-hosted runners).

  ci_render_diff.py --base DIR --head DIR --out OUT

What it compares: every query-shaped config fixture (tests/fixtures/config_<device>.json, the reply of the device's
config query as scripts/build_config_fixtures.py builds it from objects/ and the generator plans) rendered with its
Jinja2 transform (.infrahub.yml jinja2_transforms -> templates/) in the BASE checkout and in the HEAD checkout. Both
sides use the offline harness rules of tests/render_harness.py (infrahub-sdk filter allow-list, StrictUndefined, no
final newline), so a render here equals the server render (tests/test_templates.py baselines).
A change to a template, a query, objects/ or a generator plan reaches the report through the fixtures (test_templates
fails the PR when a fixture is not rebuilt). It covers the fixture device set only (one pod, the super spines, switch 1
of each border role per DC), not the whole fabric; the full set is rendered by the main-branch artifact build.

Diffs: lab/fullab/cac.py diff_report (CAC-1 unified line diffs, 1 line of context). Report: OUT/render-diff.md (job
summary), OUT/render-diff.json, OUT/diffs/<device>.diff. Exit 0 = report written (a diff is information, not a
failure); 1 = fail closed: a render failed on either side, either side rendered 0 devices (nothing was compared), or
the device set differs between the sides (a fixture added or removed) without --allow-set-change.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import jinja2
import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from lab.fullab.cac import changed_lines, diff_report  # noqa: E402,F401  (changed_lines re-exported for the tests)
from render_harness import SDK_BUILTIN_FILTERS  # noqa: E402


class RenderError(Exception):
    pass


def _env(root: Path) -> jinja2.Environment:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(root)), trim_blocks=True, lstrip_blocks=True,
                             undefined=jinja2.StrictUndefined)
    for name in list(env.filters):
        if name not in SDK_BUILTIN_FILTERS:
            del env.filters[name]
    return env


def render_all(root: Path) -> dict[str, str]:
    """{device: render} of every config fixture of the checkout at root; any failure raises RenderError."""
    cfg = yaml.safe_load((root / ".infrahub.yml").read_text(encoding="utf-8"))
    tr = {t["name"]: t["template_path"] for t in cfg.get("jinja2_transforms") or []}
    env, out, bad = _env(root), {}, []
    for f in sorted((root / "tests" / "fixtures").glob("config_*.json")):
        name = f.stem[len("config_"):]
        try:
            fx = json.loads(f.read_text(encoding="utf-8"))
            out[name] = env.get_template(tr[fx["transform"]]).render(data=fx["data"])
        except (jinja2.TemplateError, KeyError, ValueError, TypeError) as e:
            bad.append(f"{name}: {type(e).__name__}: {e}"[:200])
    if bad:
        raise RenderError(f"{root}: {len(bad)} render(s) failed: {bad[:5]}")
    return out


def compare(base: Path, head: Path) -> dict:
    b, h = render_all(base), render_all(head)
    common = sorted(set(b) & set(h))
    return {"rendered": len(set(b) | set(h)), "base_count": len(b), "head_count": len(h), "added": sorted(set(h) - set(b)), "removed": sorted(set(b) - set(h)),
            "changed": diff_report({n: b[n] for n in common}, {n: h[n] for n in common})}


def verdict(rep: dict, allow_set_change: bool) -> list[str]:
    """Reasons the report cannot pass (empty = it can): 0 renders on a side, or an unexpected device-set change."""
    why = [f"{side} rendered 0 devices" for side in ("base", "head") if rep[f"{side}_count"] == 0]
    if (rep["added"] or rep["removed"]) and not allow_set_change:
        why.append(f"device set differs (added {rep['added'][:10]}, removed {rep['removed'][:10]}); "
                   "pass --allow-set-change when the PR adds or removes fixtures on purpose")
    return why


def markdown(rep: dict, base_label: str, head_label: str) -> str:
    ch = rep["changed"]
    lines = [f"## Rendered-diff report ({base_label} -> {head_label})", "",
             f"Offline render of {rep['rendered']} fixture device(s) on both sides (tests/fixtures, render_harness rules).",
             f"Changed: {len(ch)}; added: {len(rep['added'])}; removed: {len(rep['removed'])}.", ""]
    if not (ch or rep["added"] or rep["removed"]):
        lines.append("No rendered config differs.")
    lines += [f"- added: {', '.join(rep['added'])}" for _ in [0] if rep["added"]]
    lines += [f"- removed: {', '.join(rep['removed'])}" for _ in [0] if rep["removed"]]
    if ch:
        lines += ["", "| Device | - lines | + lines |", "| --- | --- | --- |"]
        lines += [f"| {n} | {len(changed_lines(d)[0])} | {len(changed_lines(d)[1])} |" for n, d in ch.items()]
        for n, d in ch.items():
            lines += ["", f"<details><summary>{n}</summary>", "", "```diff", *d, "```", "</details>"]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", type=Path, required=True)
    ap.add_argument("--head", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--base-label", default="base")
    ap.add_argument("--head-label", default="head")
    ap.add_argument("--allow-set-change", action="store_true", help="a changed fixture device set is expected")
    a = ap.parse_args(argv)
    a.out.mkdir(parents=True, exist_ok=True)
    try:
        rep = compare(a.base, a.head)
    except (RenderError, OSError, yaml.YAMLError) as e:
        print(f"render-diff: FAIL: {e}"[:800])
        (a.out / "render-diff.md").write_text(f"## Rendered-diff report\n\nFAIL: {e}"[:4000] + "\n")
        return 1
    (a.out / "diffs").mkdir(exist_ok=True)
    for n, d in rep["changed"].items():
        (a.out / "diffs" / f"{n}.diff").write_text("\n".join(d) + "\n")
    (a.out / "render-diff.json").write_text(json.dumps({**rep, "changed": sorted(rep["changed"])}, indent=1))
    (a.out / "render-diff.md").write_text(markdown(rep, a.base_label, a.head_label))
    why = verdict(rep, a.allow_set_change)
    if why:
        (a.out / "render-diff.md").write_text("## Rendered-diff report\n\nFAIL: " + "; ".join(why) + "\n\n"
                                              + markdown(rep, a.base_label, a.head_label))
        print("render-diff: FAIL: " + "; ".join(why))
        return 1
    print(f"render-diff: {len(rep['changed'])} changed, {len(rep['added'])} added, {len(rep['removed'])} removed "
          f"of {rep['rendered']} rendered")
    return 0


if __name__ == "__main__":
    sys.exit(main())
