#!/usr/bin/env python3
"""Boots one cEOS for a pull-request check on a lab host, then runs lab.fullab.ops preproof (the single-cEOS check).

  ci_preproof.py up      --name C --out DIR      boot one cEOS C (lab image), its data port network, wait for Cli
  ci_preproof.py render  --out DIR               the PR head's offline render of the first fixture device of
                                                 ops_lab.yml drift_role (no variant) -> DIR/<device>.cfg, DIR/device.txt
  ci_preproof.py down    --name C                remove the container and its network (always runs)

Then the workflow runs the existing code: python3 -m lab.fullab.ops preproof --container C --design design.json
--render DIR/<device>.cfg --out DIR (OPS-2 rollback and OPS-4 drift flows on the one cEOS, push/repush of the render).
Image: lab/fullab/bringup_lab.yml images.arista_ceos (loaded on the runner; not pullable on GitHub-hosted runners).
Readiness: bringup_lab.yml cli_up_timeout_s / cli_try_timeout_s, polled every ops_lab.yml verify_poll_s.
Data port: ops_lab.yml preproof.uplink, a docker network attached before the first start (cEOS maps eth1 ->
Ethernet1 at boot). No design value is set here: the session prefix and commit timer come from the FabricDesign JSON.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

NAME_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,62}")
CEOS_ENV = ["CEOS=1", "EOS_PLATFORM=ceoslab", "container=docker", "ETBA=1", "SKIP_ZEROTOUCH_BARRIER_IN_SYSDBINIT=1",
            "INTFTYPE=eth"]           # cEOS-lab container contract (Arista cEOS-lab documentation), not design values


def _check(name: str) -> str:
    if not NAME_RE.fullmatch(name or ""):
        raise ValueError(f"bad container name {name!r}")
    return name


def pick(fixtures, role: str) -> str:
    """First device (name order) of `role` among the config fixtures, render variants left out."""
    from build_config_fixtures import VARIANT_SUFFIXES
    names = []
    for f in fixtures:
        n = Path(f).stem[len("config_"):]
        node = json.loads(Path(f).read_text())["data"]["DcimDevice"]["edges"][0]["node"]
        if node["role"]["value"] == role and not n.endswith(VARIANT_SUFFIXES):
            names.append(n)
    if not names:
        raise ValueError(f"no fixture device with role {role!r}")
    return sorted(names)[0]


def boot_commands(name: str, bringup: dict, ops: dict) -> list[list[str]]:
    n = _check(name)
    env = [x for e in CEOS_ENV for x in ("-e", e)]
    return [["docker", "network", "create", f"{n}-data"],
            ["docker", "create", "--name", n, "--privileged", *env, bringup["images"]["arista_ceos"], "/sbin/init",
             *[f"systemd.setenv={e}" for e in CEOS_ENV]],
            ["docker", "network", "connect", f"{n}-data", n],
            ["docker", "start", n]]


def teardown_commands(name: str) -> list[list[str]]:
    n = _check(name)
    return [["docker", "rm", "-f", n], ["docker", "network", "rm", f"{n}-data"]]


def _run(cmd: list[str]) -> int:
    print("$ " + " ".join(cmd), flush=True)
    return subprocess.run(cmd).returncode


def run_all(cmds, runner=_run) -> int:
    for c in cmds:
        rc = runner(c)
        if rc != 0:
            return rc
    return 0


def wait(cli, bringup: dict, ops: dict, sleep=time.sleep, clock=time.monotonic) -> dict:
    from lab.checks.record import wait_cli
    return wait_cli(cli, {"cli_up_timeout_s": bringup["cli_up_timeout_s"], "poll_s": ops["verify_poll_s"]},
                    sleep=sleep, clock=clock)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=["up", "render", "down"])
    ap.add_argument("--name")
    ap.add_argument("--out", type=Path)
    a = ap.parse_args(argv)
    bringup = yaml.safe_load((REPO / "lab/fullab/bringup_lab.yml").read_text())
    ops = yaml.safe_load((REPO / "lab/fullab/ops_lab.yml").read_text())
    try:
        if a.action == "down":
            for c in teardown_commands(a.name):
                _run(c)                 # best effort: a missing container or network is not an error here
            return 0
        if a.action == "render":
            from ci_render_diff import render_all
            dev = pick(sorted((REPO / "tests" / "fixtures").glob("config_*.json")), ops["drift_role"])
            a.out.mkdir(parents=True, exist_ok=True)
            (a.out / f"{dev}.cfg").write_text(render_all(REPO)[dev])
            (a.out / "device.txt").write_text(dev + "\n")
            print(f"preproof render: {dev}")
            return 0
        if run_all(boot_commands(a.name, bringup, ops)) != 0:
            print("preproof up: FAIL: docker command failed")
            return 1
        from lab.checks.record import DockerCli
        res = wait(DockerCli(a.name, bringup["cli_try_timeout_s"]), bringup, ops)
        a.out.mkdir(parents=True, exist_ok=True)
        (a.out / "ready.json").write_text(json.dumps(res, indent=1))
        print(f"preproof up: {'PASS' if res['ready'] else 'FAIL'} {res}")
        return 0 if res["ready"] else 1
    except (ValueError, KeyError, OSError) as e:
        print(f"preproof {a.action}: FAIL: {type(e).__name__}: {e}"[:600])
        return 1


if __name__ == "__main__":
    sys.exit(main())
