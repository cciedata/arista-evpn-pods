#!/usr/bin/env python3
"""Main-branch build: the rendered configs (generator artifacts) as one directory for a workflow artifact.

  ci_render_all.py offline  --out DIR                         every fixture device, offline harness (GitHub-hosted)
  ci_render_all.py infrahub --address URL --token-env VAR --branch main --out DIR   (self-hosted, reaches Infrahub)

offline: tests/fixtures/config_<device>.json rendered with its transform (scripts/ci_render_diff.render_all rules),
one <device>.cfg each. infrahub: every DcimDevice in exactly one config artifact target group of .infrahub.yml
(lab.fullab.bringup.render_targets rule) rendered by `infrahubctl render <transform> device=<name> --branch B`
(lab.fullab.ops_infrahub._render); a device in two config groups, or a failed render, fails the build. Devices in no
config group are listed (skipped.txt), not rendered. The token is read from the named variable only.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))


def targets(devices: list[dict], infrahub_yml: dict) -> tuple[dict[str, str], list[str]]:
    """({device: transform}, [devices in no config group]); a device in two config groups raises."""
    by_group = {a["targets"]: a.get("transformation", a["name"]) for a in infrahub_yml.get("artifact_definitions") or []
                if a.get("artifact_name") == "startup-config"}
    out, skipped, bad = {}, [], []
    for d in devices:
        hits = sorted({by_group[g] for g in d["groups"] if g in by_group})
        if len(hits) > 1:
            bad.append(f"{d['name']}: {hits}")
        elif hits:
            out[d["name"]] = hits[0]
        else:
            skipped.append(d["name"])
    if bad:
        raise ValueError(f"devices in more than one config artifact target group: {bad[:10]}")
    if not out:
        raise ValueError("no device is in a config artifact target group")
    return dict(sorted(out.items())), sorted(skipped)


def offline(root: Path, out: Path) -> int:
    from ci_render_diff import render_all
    out.mkdir(parents=True, exist_ok=True)
    r = render_all(root)
    for n, text in r.items():
        (out / f"{n}.cfg").write_text(text)
    return len(r)


def infrahub(devices: list[dict], infrahub_yml: dict, branch: str, out: Path, render=None) -> tuple[int, list[str]]:
    if render is None:
        if shutil.which("infrahubctl") is None:
            raise ValueError("infrahubctl is not on PATH (install infrahub-sdk[all] and put its bin directory on PATH)")
        from lab.fullab import ops_infrahub
        render = ops_infrahub._render
    t, skipped = targets(devices, infrahub_yml)
    out.mkdir(parents=True, exist_ok=True)
    logs = out.parent / f"{out.name}-logs"      # outside the config dir: the Day-2 gate hashes that dir
    logs.mkdir(parents=True, exist_ok=True)
    bad = render(t, branch, out, logs, REPO)
    if bad:
        raise ValueError(f"render failed for {len(bad)} device(s): {bad[:10]}")
    (out / "skipped.txt").write_text("".join(f"{n}\n" for n in skipped))
    return len(t), skipped


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="mode", required=True)
    o = sub.add_parser("offline")
    o.add_argument("--out", type=Path, required=True)
    i = sub.add_parser("infrahub")
    for opt in ("address", "token-env", "branch"):
        i.add_argument(f"--{opt}", required=True)
    i.add_argument("--out", type=Path, required=True)
    a = ap.parse_args(argv)
    try:
        if a.mode == "offline":
            print(f"render-all offline: {offline(REPO, a.out)} config(s) in {a.out}")
            return 0
        from lab.fullab import bringup as U
        token = os.environ.get(a.token_env)
        if not token:
            raise ValueError(f"environment variable {a.token_env} is not set")
        inv = U.fetch(a.address, token, a.branch, U.load_lab())
        n, skipped = infrahub(inv["devices"], yaml.safe_load((REPO / ".infrahub.yml").read_text()), a.branch, a.out)
        print(f"render-all infrahub: {n} config(s) in {a.out}; {len(skipped)} device(s) in no config group")
        return 0
    except Exception as e:  # noqa: BLE001 - one line, non-zero exit
        print(f"render-all: FAIL: {type(e).__name__}: {e}"[:600])
        return 1


if __name__ == "__main__":
    sys.exit(main())
