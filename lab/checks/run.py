"""Fabric post-check over eAPI: expected state from the rendered configs, actual state from the switches.

  python3 -m lab.checks.run --configs-dir tests/expected-configs --targets DC1-POD01-L1=10.200.1.15 ... --out results.json
  python3 -m lab.checks.run --configs-dir DIR --inventory-url URL --branch B --token-env VAR --defaults-file F --group-file G ...

Credentials come from EOS_USERNAME / EOS_PASSWORD. Exit 0 only when at least one check ran and none is FAIL or ERROR; 2 on a usage or intent error, an empty
selection, or when no check ran.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from lab.checks.eos_checks import RESULTS, check_device
from lab.checks.intent import build_intent, expected_checks, pod_of


def load_configs(configs_dir: Path) -> dict[str, str]:
    files = sorted(configs_dir.glob("*.cfg"))
    if not files:
        raise ValueError(f"no *.cfg files in {configs_dir}")
    out, owner = {}, {}
    for f in files:
        text = f.read_text()
        m = re.search(r"^hostname (\S+)", text, re.M)
        host = m.group(1) if m else f.stem
        if host in owner:
            raise ValueError(f"{f.name} and {owner[host]} both configure hostname {host}: one config per device")
        owner[host] = f.name
        out[f.stem] = text
    return out


def parse_targets(items: list[str]) -> dict[str, str]:
    out = {}
    for it in items:
        name, sep, addr = it.partition("=")
        if not sep or not name or not addr:
            raise ValueError(f"--targets wants name=address, got {it!r}")
        out[name] = addr
    return out


def run_checks(transport, intent: dict, targets: set[str], workers: int = 8) -> list[dict]:
    """All results; devices are read in parallel; a device outside `targets` is SKIP."""
    by_dev = defaultdict(list)
    empty, problems = set(), {}
    for c in expected_checks(intent):
        by_dev[c["node"]].append(c)
    for d in sorted(targets & set(intent)):
        if d not in by_dev:  # a selected device with no expected checks must not vanish from the results
            why = "; ".join(intent[d]["problems"]) or "no expected checks could be derived from its config"
            by_dev[d] = []
            empty.add(d)
            problems[d] = why
    devs = sorted(by_dev)
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(devs) or 1))) as ex:
        parts = list(ex.map(lambda d: [no_checks_row(d, problems[d])] if d in empty
                            else check_device(transport, d, by_dev[d], intent[d], d in targets), devs))
    return [r for part in parts for r in part]


def no_checks_row(dev: str, why: str) -> dict:
    return {"id": f"{dev}:intent:no-checks", "node": dev, "type": "intent", "check": "device has expected checks",
            "result": "ERROR", "seen": f"no expected checks: {why}"}


def summary(results: list[dict]) -> dict:
    return {r: sum(1 for x in results if x["result"] == r) for r in RESULTS}


def pod_summary(results: list[dict]) -> str:
    """One header line per pod (counts), then one line per failing (FAIL or ERROR) check."""
    pods = defaultdict(list)
    for r in results:
        pods[pod_of(r["node"])].append(r)
    lines = []
    for pod in sorted(pods):
        rs = pods[pod]
        s = summary(rs)
        lines.append(f"{pod}: " + " ".join(f"{k}={v}" for k, v in s.items()) + f" ({len(rs)} checks)")
        for r in rs:
            if r["result"] in ("FAIL", "ERROR"):
                lines.append(f"  {r['result']} {r['node']} {r['check']} -> {r['seen']}")
    return "\n".join(lines)


def failed(results: list[dict]) -> bool:
    return any(r["result"] in ("FAIL", "ERROR") for r in results)


def run(a, *, loader=None, transport=None, out=None, links_loader=None) -> int:
    out = out or sys.stdout
    links_state, extra = "NOT RUN", None
    try:
        configs = load_configs(Path(a.configs_dir))
        if a.targets:
            hosts = parse_targets(a.targets)
        else:
            from lab.day2.inventory import load_inventory, plugin_options
            inv = (loader or load_inventory)(plugin_options(
                address=a.inventory_url, branch=a.branch, token_env=a.token_env,
                defaults_file=a.defaults_file, group_file=a.group_file))
            hosts = dict(inv.hosts)
            missing = sorted(set(hosts) - set(configs))
            if missing:
                raise ValueError(f"inventory devices without a rendered config in {a.configs_dir}: {', '.join(missing)}")
            from lab.checks.infrahub_links import fetch_cable_links
            extra = (links_loader or fetch_cable_links)(a, set(hosts))
            links_state = "RUN"
        intent = build_intent(configs, extra)
        if a.only:
            hosts = {n: h for n, h in hosts.items() if n in set(a.only)}
        if not hosts:
            raise ValueError("no device selected (empty targets / inventory / --only filter)")
        unknown = sorted(set(hosts) - set(intent))
        if unknown:
            raise ValueError(f"targets without a rendered config: {', '.join(unknown)}")
    except Exception as e:  # noqa: BLE001 - one line, exit 2
        print(f"ERROR {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    if transport is None:
        from lab.eos_transport import CliTransport, EapiTransport
        if getattr(a, "transport", "eapi") == "docker":   # lab: docker exec Cli into <container_prefix><device>
            if not a.container_prefix:
                print("ERROR --transport docker needs --container-prefix", file=sys.stderr)
                return 2
            transport = CliTransport(a.container_prefix, hosts, timeout=a.timeout)
        else:
            transport = EapiTransport(hosts, os.environ["EOS_USERNAME"], os.environ["EOS_PASSWORD"],
                                      verify_tls=not a.insecure, timeout=a.timeout, scheme=a.scheme)
    results = run_checks(transport, intent, set(hosts), a.max_workers)
    if not any(r["result"] != "SKIP" for r in results):
        print("ERROR no check ran (every check is SKIP)", file=sys.stderr)
        return 2
    print(pod_summary(results), file=out)
    print(f"SUMMARY link cross-check (Infrahub cabling): {links_state}"
          + ("" if links_state == "RUN" else " (--targets mode has no Infrahub data; a missing neighbor line is not detected)"), file=out)
    if a.out:
        Path(a.out).write_text(json.dumps({"time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                           "link_cross_check": links_state, "summary": summary(results),
                                           "results": results}, indent=2) + "\n")
    return 1 if failed(results) else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--configs-dir", required=True, help="folder of rendered <device>.cfg files (the intent)")
    ap.add_argument("--targets", nargs="+", metavar="name=addr", help="devices to read; instead of the inventory")
    ap.add_argument("--only", nargs="+", help="restrict to these device names")
    ap.add_argument("--inventory-url")
    ap.add_argument("--branch")
    ap.add_argument("--token-env")
    ap.add_argument("--defaults-file")
    ap.add_argument("--group-file")
    ap.add_argument("--scheme", choices=["https", "http"], required=True)
    ap.add_argument("--timeout", type=float, required=True)
    ap.add_argument("--max-workers", type=int, required=True)
    ap.add_argument("--insecure", action="store_true", help="do not verify switch certificates")
    ap.add_argument("--transport", choices=["eapi", "docker"], default="eapi", help="docker: docker exec Cli (lab)")
    ap.add_argument("--container-prefix", help="with --transport docker: container name = prefix + device")
    ap.add_argument("--out", help="JSON results file")
    a = ap.parse_args(argv)
    if not a.targets and not all((a.inventory_url, a.branch, a.token_env, a.defaults_file, a.group_file)):
        ap.error("give --targets, or all of --inventory-url --branch --token-env --defaults-file --group-file")
    return run(a)


if __name__ == "__main__":
    sys.exit(main())
