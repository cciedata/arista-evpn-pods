#!/usr/bin/env python3
"""From-empty rebuild: schema, objects, generators, artifact render, then byte compare with baselines.

Everything is read from .infrahub.yml; steps whose entries do not exist yet (generator_definitions,
artifact_definitions) are simply absent from the plan.

  rebuild.py plan    [--repo DIR] [--reset]
  rebuild.py run     --address URL --token-env NAME --wait N --timeout S --out DIR
                     --baselines DIR --log-dir DIR [--reset] [--repo DIR]
  rebuild.py compare --rendered DIR --baselines DIR

The token is read from the named environment variable and passed to children only through the
environment (INFRAHUB_API_TOKEN); it never appears on a command line or in a log.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import yaml

# Repo convention (not a design value): the only compose project this tool may touch.
EXPECTED_PROJECT = "arista-pods"

# Command forms, verified with infrahubctl --help on the target host:
#   infrahubctl generator [name] [vars] --branch B --path P
#   infrahubctl render [transform] [vars] --branch B --out FILE
BRANCH = "main"


@dataclass
class Step:
    name: str
    cmd: list[str]
    group: str | None = None   # render steps: the artifact target group; expanded per member at run time

    def describe(self) -> str:
        return f"{self.name}: {' '.join(self.cmd)}"


class RebuildError(Exception):
    pass


def load_config(repo: Path) -> dict:
    return yaml.safe_load((repo / ".infrahub.yml").read_text()) or {}


def target_names(repo: Path, cfg: dict, group: str) -> list[str]:
    """Names of the objects in the object files of .infrahub.yml (file name order, row order) that are members of
    the group: the targets Infrahub runs a generator on."""
    names = []
    for entry in cfg.get("objects", []):
        p = repo / entry
        files = sorted(p.rglob("*.yml")) if p.is_dir() else [p]
        for f in files:
            for doc in yaml.safe_load_all(f.read_text()):
                for row in ((doc or {}).get("spec") or {}).get("data") or []:
                    if isinstance(row, dict) and group in (row.get("member_of_groups") or []):
                        names.append(str(row["name"]))
    return names


def generator_vars(repo: Path, cfg: dict, g: dict) -> list[list[str]]:
    """One argument list per generator run: none for a generator without parameters, else <param>=<name> for each
    object of its target group (parameters such as {pod: name__value}). No target object is an error."""
    params = g.get("parameters") or {}
    if not params:
        return [[]]
    names = target_names(repo, cfg, g.get("targets", ""))
    if not names:
        raise RebuildError(f"generator {g['name']}: no object in the object files is a member of {g.get('targets')!r}")
    if any(v != "name__value" for v in params.values()):
        raise RebuildError(f"generator {g['name']}: only name__value parameters are supported, got {params}")
    return [[f"{k}={n}" for k in params] for n in names]


def build_steps(repo: Path, wait: int | None = None, out: Path | None = None) -> list[Step]:
    cfg = load_config(repo)
    w = str(wait) if wait is not None else "<N>"
    o = out if out is not None else Path("<out>")
    steps = []
    schemas = list(cfg.get("schemas", []))
    if schemas:  # one call: schema files may reference each other
        steps.append(Step("schema load", ["infrahubctl", "schema", "load", *schemas, "--wait", w]))
    steps += [Step(f"objects {p}", ["infrahubctl", "object", "load", p]) for p in cfg.get("objects", [])]
    for g in cfg.get("generator_definitions") or []:
        for var in generator_vars(repo, cfg, g):
            steps.append(Step(" ".join(["generator", g["name"], *var]),
                              ["infrahubctl", "generator", g["name"], *var, "--branch", BRANCH, "--path", str(repo)]))
    for a in cfg.get("artifact_definitions") or []:
        transform = a.get("transformation", a["name"])
        group = a.get("targets")
        if group:   # the transform query takes $device: one render per member, known only after the generators ran
            steps.append(Step(f"render {a['name']}", ["infrahubctl", "render", transform,
                                                      f"device=<each member of {group}>", "--branch", BRANCH,
                                                      "--out", str(o / "<device>.cfg")], group))
        else:
            steps.append(Step(f"render {a['name']}", ["infrahubctl", "render", transform, "--branch", BRANCH,
                                                      "--out", str(o / f"{a['name']}.txt")]))
    return steps


def group_members(devices: list[dict], groups: list[str]) -> dict[str, list[str]]:
    """{group: sorted device names} from the devices' group lists (lab.fullab.bringup.fetch shape)."""
    return {g: sorted(d["name"] for d in devices if g in d.get("groups", [])) for g in groups}


def expand_renders(steps: list[Step], members: dict[str, list[str]], out: Path) -> list[Step]:
    """Each grouped render step as one step per member: device=<name>, --out <out>/<name>.cfg. An empty group is an
    error (the generators wrote no device of that role, or config_targets did not run)."""
    res = []
    for s in steps:
        if s.group is None:
            res.append(s)
            continue
        names = members.get(s.group) or []
        if not names:
            raise RebuildError(f"{s.name}: no device in {s.group}")
        transform = s.cmd[2]
        res += [Step(f"{s.name} {n}", ["infrahubctl", "render", transform, f"device={n}", "--branch", BRANCH,
                                       "--out", str(out / f"{n}.cfg")]) for n in sorted(names)]
    return res


def fetch_members(address: str, token: str, groups: list[str]) -> dict[str, list[str]]:
    """Members of the config groups as Infrahub holds them now (needs infrahub-sdk)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from lab.fullab import bringup
    inv = bringup.fetch(address, token, BRANCH, bringup.load_lab())
    return group_members(inv["devices"], groups)


def compose_cmd(repo: Path, *args: str) -> list[str]:
    return ["docker", "compose", "-f", str(repo / "docker-compose.yml"), "-p", EXPECTED_PROJECT, *args]


def compose_project(repo: Path) -> str | None:
    f = repo / "docker-compose.yml"
    if not f.is_file():
        return None
    return (yaml.safe_load(f.read_text()) or {}).get("name")


def check_reset_allowed(repo: Path) -> None:
    got = compose_project(repo)
    if got != EXPECTED_PROJECT:
        raise RebuildError(f"refusing --reset: docker-compose.yml project is {got!r}, expected {EXPECTED_PROJECT!r}")


class Runner:
    def __init__(self, log_dir: Path, timeout: int, token: str | None = None, env: dict | None = None):
        self.log_dir, self.timeout, self.token, self.env = log_dir, timeout, token, env
        log_dir.mkdir(parents=True, exist_ok=True)
        self.n = 0

    def run(self, name: str, cmd: list[str], cwd: Path | None = None) -> None:
        if self.token and any(self.token in part for part in cmd):
            raise RebuildError(f"{name}: token would appear on a command line; refusing to run or log it")
        self.n += 1
        log = self.log_dir / f"{self.n:02d}-{name.replace(' ', '_').replace('/', '_')}.log"
        try:
            r = subprocess.run(cmd, cwd=cwd, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, timeout=self.timeout)
        except subprocess.TimeoutExpired as e:
            raise RebuildError(f"step '{name}' timed out after {self.timeout}s") from e
        except OSError as e:
            raise RebuildError(f"step '{name}' could not start: {e}") from e
        text = r.stdout.replace(self.token, "[REDACTED]") if self.token else r.stdout
        log.write_text("$ " + " ".join(cmd) + "\n" + text + f"\nexit {r.returncode}\n")
        if r.returncode != 0:
            raise RebuildError(f"step '{name}' failed with exit {r.returncode}; see {log}")


def wait_ready(address: str, timeout: int) -> None:
    deadline = time.time() + timeout
    url = address.rstrip("/") + "/api/config"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as r:  # noqa: S310
                if r.status == 200:
                    return
        except OSError:
            pass
        time.sleep(5)
    raise RebuildError(f"{url} not ready after {timeout}s")


def compare_dirs(rendered: Path, baselines: Path) -> dict[str, list[str]]:
    for d in (rendered, baselines):
        if not d.is_dir():
            raise RebuildError(f"directory missing: {d}")
    def files(d: Path) -> set[str]:
        return {str(p.relative_to(d)) for p in d.rglob("*") if p.is_file()}

    r, b = files(rendered), files(baselines)
    if not b:
        raise RebuildError(f"baselines directory is empty: {baselines}")
    return {
        "added": sorted(r - b),
        "missing": sorted(b - r),
        "changed": sorted(f for f in r & b if (rendered / f).read_bytes() != (baselines / f).read_bytes()),
    }


def cmd_plan(a) -> int:
    pre = []
    if a.reset:
        repo = Path(a.repo)
        pre = ["check docker-compose project == arista-pods", " ".join(compose_cmd(repo, "down", "-v")),
               " ".join(compose_cmd(repo, "up", "-d")), "wait for /api/config"]
    steps = pre + [s.describe() for s in build_steps(Path(a.repo))] + ["compare <out> with <baselines>"]
    for i, s in enumerate(steps, 1):
        print(f"{i}. {s}")
    return 0


def do_compare(rendered: Path, baselines: Path) -> int:
    try:
        d = compare_dirs(rendered, baselines)
    except RebuildError as e:
        print(f"FAIL: {e}", file=sys.stderr)
        return 1
    for k in ("added", "missing", "changed"):
        for f in d[k]:
            print(f"{k}: {f}")
    if any(d.values()):
        return 1
    print("identical")
    return 0


def cmd_run(a) -> int:
    repo = Path(a.repo).resolve()
    out = Path(a.out)
    token = os.environ.get(a.token_env)
    if not token:
        print(f"environment variable {a.token_env} is empty or unset", file=sys.stderr)
        return 2
    if out.exists() and any(out.iterdir()):
        print(f"FAIL: output directory is not empty: {out}", file=sys.stderr)
        return 1
    env = {k: v for k, v in os.environ.items() if not k.startswith("COMPOSE_")}
    env.update({"INFRAHUB_ADDRESS": a.address, "INFRAHUB_API_TOKEN": token})
    runner = Runner(Path(a.log_dir), a.timeout, token=token, env=env)
    try:
        if a.reset:
            check_reset_allowed(repo)
            runner.run("compose down", compose_cmd(repo, "down", "-v"), cwd=repo)
            runner.run("compose up", compose_cmd(repo, "up", "-d"), cwd=repo)
            wait_ready(a.address, a.wait)
        out.mkdir(parents=True, exist_ok=True)
        steps = build_steps(repo, a.wait, out.resolve())
        for s in [s for s in steps if s.group is None and not s.name.startswith("render ")]:
            runner.run(s.name, s.cmd, cwd=repo)
        renders = [s for s in steps if s.name.startswith("render ")]
        groups = sorted({s.group for s in renders if s.group})
        members = fetch_members(a.address, token, groups) if groups else {}
        for s in expand_renders(renders, members, out.resolve()):
            runner.run(s.name, s.cmd, cwd=repo)
    except RebuildError as e:
        print(f"FAIL: {e}", file=sys.stderr)
        return 1
    return do_compare(out, Path(a.baselines))


def cmd_compare(a) -> int:
    return do_compare(Path(a.rendered), Path(a.baselines))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("plan")
    pl.add_argument("--repo", default=".")
    pl.add_argument("--reset", action="store_true")
    ru = sub.add_parser("run")
    ru.add_argument("--repo", default=".")
    ru.add_argument("--address", required=True)
    ru.add_argument("--token-env", required=True)
    ru.add_argument("--wait", type=int, required=True)
    ru.add_argument("--out", required=True)
    ru.add_argument("--log-dir", required=True)
    ru.add_argument("--timeout", type=int, required=True, help="seconds allowed per subprocess")
    ru.add_argument("--baselines", required=True)
    ru.add_argument("--reset", action="store_true")
    co = sub.add_parser("compare")
    co.add_argument("--rendered", required=True)
    co.add_argument("--baselines", required=True)
    a = p.parse_args(argv)
    return {"plan": cmd_plan, "run": cmd_run, "compare": cmd_compare}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
