#!/usr/bin/env python3
"""Helper for the Day-2 push workflow (not included here; it needs a self-hosted runner):
the wave plan from FabricDesign, and the approval gate.

  ci_day2_plan.py fetch --address URL --token-env VAR --branch main --design NAME --out design.json
  ci_day2_plan.py plan  --design design.json --out DIR      -> DIR/waves.yml, DIR/waves-<site>.yml (lab.day2.nornir_run
                                                               --waves, one vault site per run), DIR/sites.txt, DIR/plan.env
  ci_day2_plan.py resolve --plan-dir DIR --address URL --token-env VAR --branch main --defaults-file F --group-file F
                                                            -> waves-<site>.yml as host waves, canary wave 0 per site
  ci_day2_plan.py push -- <lab.day2.nornir_run arguments>   (the runner, with one host__<name> group per host)
  ci_day2_plan.py digest --dir day2-plan --dir intended --out FILE   SHA-256 of the plan (what the approver approves)
  ci_day2_plan.py gate  --dir day2-plan --dir intended      -> exit 0 only for an approved dispatch of that exact plan

Every value comes from the FabricDesign object (DESIGN_KEYS); there are no defaults here and a missing or bad key
fails the plan (exit 1, nothing written). day2_waves is a list of waves, each a list of nornir-infrahub group
expressions ('a&b' = intersection, as lab.day2.inventory.expand_waves); day2_max_workers and day2_eapi_timeout_s
are positive integers (schemas/design.yml, objects/07-design.yml).

Gate (no paid GitHub feature; required reviewers are not available to private repos on Free, Pro or Team): the
push runs only on workflow_dispatch from main, by a login in the repository variable DAY2_APPROVERS (GITHUB_ACTOR
and GITHUB_TRIGGERING_ACTOR), with the dispatch input approve_plan equal to the SHA-256 (plan_digest) of the commit
(GITHUB_SHA) and the plan artifacts the job downloaded: the day2-plan directory and the intended configs. A plan job on push publishes the
digest; the approver reviews that plan and dispatches with its digest. A missing variable, input, plan or any
mismatch fails before any switch is touched. The GitHub Environment day2-push stays as an extra layer where the plan
offers it (secrets scoped to it; reviewers on plans that have them).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from lab.day2.push import SESSION_RE, TIMER_RE  # noqa: E402

DESIGN_KEYS = ("day2_session_prefix", "day2_commit_timer", "eapi_protocol", "day2_waves", "day2_max_workers",
               "day2_eapi_timeout_s", "day2_canary_count", "eapi_certificate_min_valid_days")
HOST_GROUP = "host__"          # one-host group per inventory host (canary waves name hosts; expand_waves takes groups)
SCHEMES = ("https", "http")
GROUP_EXPR = re.compile(r"[A-Za-z0-9_.-]+(\s*&\s*[A-Za-z0-9_.-]+)*")
GATE_REF = "refs/heads/main"
GATE_EVENT = "workflow_dispatch"
SHA256_RE = re.compile(r"[0-9a-f]{64}")


class PlanError(Exception):
    pass


def _pos_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def plan(design: dict) -> dict:
    """The deploy plan from FabricDesign values; raises PlanError naming every missing or bad key."""
    missing = [k for k in DESIGN_KEYS if design.get(k) is None or design.get(k) in ("", [])]
    if missing:
        raise PlanError(f"FabricDesign keys missing: {missing}")
    bad = []
    pre, timer, scheme = design["day2_session_prefix"], design["day2_commit_timer"], design["eapi_protocol"]
    if not isinstance(pre, str) or not SESSION_RE.fullmatch(pre):
        bad.append(f"day2_session_prefix {pre!r}")
    if not isinstance(timer, str) or not TIMER_RE.fullmatch(timer) or not any(int(p) for p in timer.split(":")):
        bad.append(f"day2_commit_timer {timer!r} (want hh:mm:ss, not zero)")
    if scheme not in SCHEMES:
        bad.append(f"eapi_protocol {scheme!r}")
    waves = design["day2_waves"]
    if not isinstance(waves, list) or not all(
            isinstance(w, list) and w and all(isinstance(e, str) and GROUP_EXPR.fullmatch(e) for e in w) for w in waves):
        bad.append("day2_waves (want a list of non-empty lists of group expressions)")
    for k in ("day2_max_workers", "day2_eapi_timeout_s"):
        if not _pos_int(design[k]):
            bad.append(f"{k} {design[k]!r} (want a positive integer)")
    cc = design["day2_canary_count"]
    if not isinstance(cc, int) or isinstance(cc, bool) or cc < 0:
        bad.append(f"day2_canary_count {cc!r} (want an integer >= 0)")
    days = design["eapi_certificate_min_valid_days"]
    if not _pos_int(days):
        bad.append(f"eapi_certificate_min_valid_days {days!r} (want a positive integer)")
    if bad:
        raise PlanError(f"FabricDesign values bad: {bad}")
    return {"session_prefix": pre, "commit_timer": timer, "scheme": scheme, "waves": waves,
            "max_workers": design["day2_max_workers"], "timeout": design["day2_eapi_timeout_s"], "canary_count": cc,
            "tls_min_valid_days": design["eapi_certificate_min_valid_days"]}


def canary_waves(waves: list[list[str]], count: int) -> list[list[str]]:
    """The OPS-1 rule (lab/fullab/ops.py plan_waves, lines 116-117): the first `count` hosts (name order) of the first wave
    alone as wave 0, removed from that wave; a first wave of `count` hosts or fewer stays as it is."""
    if not waves or count < 1 or len(waves[0]) <= count:
        return [sorted(w) for w in waves]
    first = sorted(waves[0])
    return [first[:count], first[count:], *[sorted(w) for w in waves[1:]]]


def with_host_groups(inv):
    """The inventory plus one group host__<name> per host, so a wave file can name single hosts."""
    for n in inv.hosts:
        inv.groups[f"{HOST_GROUP}{n}"] = [n]
    return inv


def resolve(waves: list[list[str]], inv, count: int) -> list[list[str]]:
    """Group-expression waves -> host waves (lab.day2.inventory.expand_waves) -> canary split -> host__ expressions."""
    from lab.day2.inventory import expand_waves
    return [[f"{HOST_GROUP}{n}" for n in w] for w in canary_waves(expand_waves(waves, inv), count)]


def site_waves(waves: list[list[str]], site: str) -> list[list[str]]:
    """The waves restricted to one site (one vault site per nornir_run): each expression '& site__<site lower>'."""
    return [[f"{e}&site__{site.lower()}" for e in w] for w in waves]


def write_plan(p: dict, out: Path, sites: list[str] | None = None) -> None:
    """waves.yml (all sites) and, per site, waves-<site>.yml (one vault site per nornir_run); sites.txt lists them."""
    out.mkdir(parents=True, exist_ok=True)
    (out / "waves.yml").write_text(yaml.safe_dump({"waves": p["waves"]}, sort_keys=False))
    for s in sites or []:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", s):
            raise PlanError(f"bad site name {s!r}")
        (out / f"waves-{s}.yml").write_text(yaml.safe_dump({"waves": site_waves(p["waves"], s)}, sort_keys=False))
    (out / "sites.txt").write_text("".join(f"{s}\n" for s in sites or []))
    (out / "plan.env").write_text("".join(f"{k}={p[k]}\n" for k in
                                          ("session_prefix", "commit_timer", "scheme", "max_workers", "timeout",
                                           "tls_min_valid_days")))
    (out / "plan.json").write_text(json.dumps(p, indent=1))


def design_from_node(node) -> dict:
    """{key: value} of DESIGN_KEYS from an infrahub-sdk FabricDesign node; an attribute the schema lacks -> None."""
    return {k: getattr(getattr(node, k, None), "value", None) for k in DESIGN_KEYS}


def design_from_objects(path: Path) -> dict:
    """{key: value} of DESIGN_KEYS from the FabricDesign object file (objects/07-design.yml, what a load puts into
    Infrahub); exactly one FabricDesign object. A missing attribute -> None (the plan then fails)."""
    data = [o for d in yaml.safe_load_all(Path(path).read_text()) if d
            if (d.get("spec") or {}).get("kind") == "FabricDesign" for o in d["spec"].get("data") or []]
    if len(data) != 1:
        raise PlanError(f"{path}: want exactly 1 FabricDesign object, got {len(data)}")
    return {k: data[0].get(k) for k in DESIGN_KEYS}


def resolve_dir(plan_dir: Path, inv) -> list[str]:
    """Rewrite every waves-<site>.yml of a plan directory to host waves with the canary (one canary per site run)."""
    p = json.loads((plan_dir / "plan.json").read_text())
    lines = []
    for site in (plan_dir / "sites.txt").read_text().split():
        f = plan_dir / f"waves-{site}.yml"
        w = resolve(yaml.safe_load(f.read_text())["waves"], inv, p["canary_count"])
        f.write_text(yaml.safe_dump({"waves": w}, sort_keys=False))
        lines.append(f"{site}: {len(w)} wave(s) of {[len(x) for x in w]} host(s)")
    return lines


def fetch(address: str, token_env: str, branch: str, name: str) -> dict:
    from infrahub_sdk import Config, InfrahubClientSync
    token = os.environ.get(token_env)
    if not token:
        raise PlanError(f"environment variable {token_env} is not set")
    c = InfrahubClientSync(address=address, config=Config(api_token=token, default_branch=branch))
    d = design_from_node(c.get(kind="FabricDesign", name__value=name, branch=branch))
    d["sites"] = sorted(n.name.value for n in c.all(kind="LocationSite", branch=branch))
    return d


COMMIT_RE = re.compile(r"[0-9a-f]{40}")


def plan_digest(dirs, commit) -> str:
    """SHA-256 over what the approver approves: the commit (40-hex GITHUB_SHA, so the push code is the reviewed
    commit's), then every file of `dirs` (in the order given), each as its path relative to its dir, a NUL, its byte
    length, a NUL and its bytes, files in sorted path order. A bad commit or a missing or empty dir raises, so an
    absent plan or commit never has a digest."""
    import hashlib
    if not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit):
        raise PlanError(f"commit {commit!r} is not a 40-hex commit SHA (GITHUB_SHA)")
    h = hashlib.sha256(f"commit\0{commit}\0".encode())
    for i, d in enumerate(Path(x) for x in dirs):
        if not d.is_dir():
            raise PlanError(f"plan directory {d} missing")
        files = sorted(p for p in d.rglob("*") if p.is_file())
        if not files:
            raise PlanError(f"plan directory {d} is empty")
        for f in files:
            data = f.read_bytes()
            h.update(f"{i}/{f.relative_to(d).as_posix()}\0{len(data)}\0".encode())
            h.update(data)
    return h.hexdigest()


def approvers(text) -> set[str]:
    """GitHub logins of the DAY2_APPROVERS repository variable (comma or whitespace separated, case kept)."""
    return {x for x in re.split(r"[\s,]+", text or "") if x}


def gate(env, digest) -> tuple[bool, str]:
    """(ok, reason). Every rule must hold, else the Day-2 push does not start (no paid GitHub feature needed):
    a workflow_dispatch on refs/heads/main; GITHUB_ACTOR and GITHUB_TRIGGERING_ACTOR both in DAY2_APPROVERS (exact
    login); APPROVE_PLAN (the dispatch input) equal to `digest`, the SHA-256 of the plan this job downloaded."""
    if env.get("GITHUB_EVENT_NAME") != GATE_EVENT:
        return False, f"event {env.get('GITHUB_EVENT_NAME')!r} is not {GATE_EVENT}"
    if env.get("GITHUB_REF") != GATE_REF:
        return False, f"ref {env.get('GITHUB_REF')!r} is not {GATE_REF}"
    allow = approvers(env.get("DAY2_APPROVERS"))
    if not allow:
        return False, "repository variable DAY2_APPROVERS is missing or empty"
    for k in ("GITHUB_ACTOR", "GITHUB_TRIGGERING_ACTOR"):
        if env.get(k) not in allow:
            return False, f"{k} {env.get(k)!r} is not in DAY2_APPROVERS"
    if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
        return False, "no plan digest computed"
    got = env.get("APPROVE_PLAN") or ""
    if not SHA256_RE.fullmatch(got):
        return False, "dispatch input approve_plan is missing or not a lower-case SHA-256"
    if got != digest:
        return False, f"approve_plan {got[:12]}... does not match the plan digest {digest[:12]}..."
    return True, f"{env['GITHUB_ACTOR']} approved plan {digest[:12]}... on {GATE_REF}"


def push(argv) -> int:
    """lab.day2.nornir_run.main with its inventory loader wrapped by with_host_groups (nothing else changes)."""
    from lab.day2 import inventory as I
    from lab.day2 import nornir_run as N
    run = N.run
    N.run = lambda a, **kw: run(a, loader=lambda o: with_host_groups(I.load_inventory(o)), **kw)
    try:
        return N.main(argv)
    finally:
        N.run = run


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    for opt in ("address", "token-env", "branch", "design"):
        f.add_argument(f"--{opt}", required=True)
    f.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("plan")
    p.add_argument("--design", type=Path, required=True, help="JSON or YAML {FabricDesign key: value}")
    p.add_argument("--out", type=Path, required=True)
    r = sub.add_parser("resolve", help="host waves with the canary, per site (needs the Infrahub inventory)")
    r.add_argument("--plan-dir", type=Path, required=True)
    for opt in ("address", "token-env", "branch", "defaults-file", "group-file"):
        r.add_argument(f"--{opt}", required=True)
    sub.add_parser("push", help="lab.day2.nornir_run with host__ groups; arguments after -- go to nornir_run")
    dg = sub.add_parser("digest", help="SHA-256 of the plan directories (what approve_plan must equal)")
    dg.add_argument("--dir", type=Path, action="append", required=True)
    dg.add_argument("--out", type=Path, required=True)
    g = sub.add_parser("gate", help="exit 0 only for an allowed dispatcher who gave the digest of these directories")
    g.add_argument("--dir", type=Path, action="append", required=True)
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["push"]:
        return push(argv[2:] if argv[1:2] == ["--"] else argv[1:])
    a = ap.parse_args(argv)
    try:
        if a.cmd == "resolve":
            from lab.day2.inventory import load_inventory, plugin_options
            inv = with_host_groups(load_inventory(plugin_options(
                address=a.address, branch=a.branch, token_env=a.token_env, defaults_file=a.defaults_file,
                group_file=a.group_file)))
            print("day2-resolve: " + "; ".join(resolve_dir(a.plan_dir, inv)))
            return 0
        if a.cmd == "digest":
            d = plan_digest(a.dir, os.environ.get("GITHUB_SHA"))
            a.out.write_text(d + "\n")
            print(f"day2-digest: {d} (commit {os.environ['GITHUB_SHA']})")
            return 0
        if a.cmd == "gate":
            try:
                d = plan_digest(a.dir, os.environ.get("GITHUB_SHA"))
            except PlanError as e:
                d, err = None, str(e)
            else:
                err = ""
            ok, why = gate(os.environ, d)
            why = why if ok or not err else f"{why} ({err})"
            print(f"day2-gate: {'PASS' if ok else 'FAIL'}: {why}")
            return 0 if ok else 1
        if a.cmd == "fetch":
            d = fetch(a.address, a.token_env, a.branch, a.design)
            a.out.parent.mkdir(parents=True, exist_ok=True)
            a.out.write_text(json.dumps(d, indent=1))
            print(f"day2-design: {sorted(k for k, v in d.items() if v is not None)} read; "
                  f"missing {sorted(k for k, v in d.items() if v is None)}")
            return 0
        doc = yaml.safe_load(a.design.read_text())
        pl = plan(doc)
        write_plan(pl, a.out, doc.get("sites"))
        print(f"day2-plan: {len(pl['waves'])} wave(s), workers {pl['max_workers']}, timer {pl['commit_timer']}")
        return 0
    except Exception as e:  # noqa: BLE001 - one line, non-zero exit (InventoryError included)
        print(f"day2-{a.cmd}: FAIL: {e}"[:600])
        return 1


if __name__ == "__main__":
    sys.exit(main())
