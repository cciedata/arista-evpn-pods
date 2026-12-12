"""python3 -m monitoring targets|render|env  (all values from Infrahub; see monitoring/design.py).

  targets  gNMIc targets file for every device (or one site); --probe-out also the blackbox probe targets, with the
           EVPN count mark on the devices whose rendered config (--configs-dir, <device>.cfg) runs a BGP EVPN overlay
  render   gnmic.yaml, prometheus.yml, prometheus.args, blackbox.yml, alert rules and the Grafana files for one site
  env      collector login env file from the vault (mode 600; refuses a path in the repo that is not git-ignored)
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

from lab.day2.vault import VaultClient, VaultError
from monitoring import env, evpn, probes, render, targets
from monitoring.design import DesignError, parse_design


def _infrahub(p: argparse.ArgumentParser) -> None:
    p.add_argument("--address", required=True, help="Infrahub URL")
    p.add_argument("--token-env", required=True, help="environment variable that holds the Infrahub API token")
    p.add_argument("--branch", required=True)
    p.add_argument("--design", required=True, help="name of the FabricDesign object")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="monitoring", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("targets")
    _infrahub(t)
    t.add_argument("--site", help="only devices of this site")
    t.add_argument("--lab-topology", help="only the cEOS of this lab topology input, at its lab management addresses")
    t.add_argument("--out", required=True)
    t.add_argument("--probe-out", help="also write the blackbox probe targets (Prometheus file_sd) here")
    t.add_argument("--configs-dir", help="rendered configs (<device>.cfg); required with --probe-out (EVPN count targets)")
    r = sub.add_parser("render")
    _infrahub(r)
    r.add_argument("--site", required=True)
    r.add_argument("--out-dir", required=True)
    e = sub.add_parser("env")
    _infrahub(e)
    e.add_argument("--site", required=True)
    e.add_argument("--out-dir", required=True)
    e.add_argument("--vault-addr", required=True)
    e.add_argument("--vault-token-env", required=True)
    e.add_argument("--vault-mount", required=True)
    e.add_argument("--vault-prefix", required=True)
    e.add_argument("--vault-insecure", action="store_true", help="plain http vault (explicit insecure flag)")
    e.add_argument("--timeout", required=True, type=float)
    a = ap.parse_args(argv)
    try:
        client = targets.sdk_client(a.address, a.token_env)
        design = parse_design(targets.fetch_design_reply(client, a.branch, a.design))
        if a.cmd == "targets":
            edges = targets.fetch_devices(client, a.branch)
            ds = None
            if a.lab_topology:
                import json
                ds = targets.lab_device_set(json.loads(Path(a.lab_topology).read_text(encoding="utf-8")))
            doc = targets.build_targets(edges, design, a.site, ds)
            Path(a.out).write_text(yaml.safe_dump(doc, sort_keys=False, width=float("inf")), encoding="utf-8")
            print(f"{len(doc)} targets -> {a.out}")
            if a.probe_out:  #
                if not a.configs_dir:
                    raise targets.TargetsError("--probe-out needs --configs-dir (the EVPN count targets come from the renders)")
                devs = targets.monitored_devices(edges, design, a.site, ds)
                configs = {p.stem: p.read_text(encoding="utf-8") for p in sorted(Path(a.configs_dir).glob("*.cfg"))}
                overlay = evpn.overlay_devices([n for n, _, _ in devs], configs)
                sd = evpn.mark_targets(probes.probe_targets(devs, design), design, overlay)
                Path(a.probe_out).write_text(yaml.safe_dump(sd, sort_keys=False, width=float("inf")), encoding="utf-8")
                print(f"{len(sd)} probe targets ({len(overlay)} EVPN count targets) -> {a.probe_out}")
        elif a.cmd == "render":
            out = Path(a.out_dir)
            out.mkdir(parents=True, exist_ok=True)
            for name, text in render.render_all(design, a.site).items():
                (out / name).write_text(text, encoding="utf-8")
                print(f"written: {out / name}")
        else:
            vc = VaultClient(a.vault_addr, a.vault_token_env, a.vault_mount, a.vault_prefix,
                             verify_tls=not a.vault_insecure, timeout=a.timeout)
            pw = env.read_password(vc, a.site, design["telemetry_secret"])
            print(f"written: {env.write_env(Path(a.out_dir), design['telemetry_user'], pw)} (mode 600)")
    except (DesignError, targets.TargetsError, render.RenderError, env.EnvError, VaultError) as ex:
        print(f"ERROR: {ex}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
