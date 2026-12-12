"""Nightly drift report.

  python3 -m lab.day2.drift run   --address URL --token-env NAME --branch B --design NAME --site SITE --out-dir DIR
                                  [--vault-addr ... --vault-token-env ... --vault-mount ... --vault-prefix ...]
  python3 -m lab.day2.drift units --address URL --token-env NAME --branch B --design NAME --site SITE
                                  --report-dir DIR --workdir REPO --env-file FILE --python PY --unit-dir DIR

run: every monitored device of the site (monitoring.targets.monitored_devices over the Infrahub device list) is
rendered live from Infrahub (`infrahubctl render <transform> device=<name>`; the transform is the one of the artifact
definition whose target group holds the device, .infrahub.yml) and dry-run against its running config through the
OPS-4 code path: lab/day2/nornir_run.make_push_one -> lab/day2/push.py push_config(dry_run=True), i.e. a configure
session with `rollback clean-config` + the intended config, its diff read, the session aborted. Read only: the
transport is wrapped in ReadOnly, which refuses any commit, commit timer, write or copy before it reaches the switch.

Per switch: no_change (empty session diff), drift (the diff lines, (section, sign, line)) or unknown (anything else:
render failure, unreachable switch, refused config, vault failure, abort failure). Fail closed: only an empty session
diff is no_change. Output: <out-dir>/drift-report.json and drift-summary.txt; the counts per status are pushed to the
site's Pushgateway (monitoring_oob_slots slot `pushgateway`), scraped by Prometheus, where the config_drift and
drift_report_stale alerts read them (monitoring/rules.py).

units: the systemd service + timer of the nightly run from FabricDesign.drift_report (schedule, randomized delay, run
timeout, unit name). The env file (operator-managed, mode 600, outside the repo) holds the Infrahub token, EOS_USERNAME
/ EOS_PASSWORD (eAPI login that may open and abort configure sessions) and, with --vault-addr, the vault token.
Every value comes from FabricDesign (monitoring_design query); session prefix and commit timer from
day2_session_prefix / day2_commit_timer (the commit timer is only validated, never used: nothing
is committed).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lab.day2.nornir_run import make_push_one  # noqa: E402
from lab.day2.push import PushResult  # noqa: E402
from lab.eos_transport import TransportError  # noqa: E402

STATUSES = ("no_change", "drift", "unknown")
REPORT_FILE, SUMMARY_FILE = "drift-report.json", "drift-summary.txt"
INFRAHUB_CONFIG = ROOT / ".infrahub.yml"
DEVICES_QUERY_FILE = ROOT / "queries" / "drift_devices.gql"
KNOBS = ("day2_session_prefix", "day2_commit_timer")
_REFUSE = re.compile(r"^\s*(commit\b|write\b|copy\b|configure session \S+ commit\b|configure replace\b)", re.I)
_SECRET = re.compile(r"\b((?:secret|key|password)(?: sha512| [0-9])?) \S+")
_UNIT_ARG = re.compile(r"^[A-Za-z0-9_@+=:,./-]+$")  # no white space, quote, % specifier, backslash or newline


class DriftError(Exception):
    pass


class ReadOnly:
    """A transport that passes show commands and configure sessions that are aborted; any commit, commit timer, write or
    copy raises TransportError before it reaches the switch."""

    def __init__(self, inner):
        self.inner = inner

    def _check(self, cmds) -> None:
        for c in cmds:
            text = c if isinstance(c, str) else c.get("cmd", "")
            if _REFUSE.match(text):
                raise TransportError(f"read-only drift run refuses {text.strip()!r}")

    def run(self, node: str, cmds: list, fmt: str = "json") -> list:
        self._check(cmds)
        return self.inner.run(node, cmds, fmt)

    def eos_text(self, node: str, cmd: str):
        self._check([cmd])
        return self.inner.eos_text(node, cmd)


def redact(line: str) -> str:
    return _SECRET.sub(r"\1 <redacted>", line)


def classify(r: PushResult) -> dict:
    """One report row from a dry-run push result. Only no-change is clean; dry-run with a diff is drift; everything
    else (and a dry-run without a diff) is unknown. Both need the abort of the session confirmed (push_config's
    message `session <name> aborted`): a session left open is unknown, its diff lines still listed (fail closed)."""
    from lab.fullab.ops import diff_changes
    row = {"device": r.node, "push_status": r.status, "detail": redact(r.message or "")[:300], "changes": []}
    if r.status == "dry-run" and r.diff.strip():
        row["changes"] = [{"section": s, "sign": sg, "line": redact(b)} for s, sg, b in diff_changes(r.diff)]
    aborted = bool(r.session) and (r.message or "").strip() == f"session {r.session} aborted"
    if r.status == "no-change" and aborted:
        row["status"] = "no_change"
    elif r.status == "dry-run" and r.diff.strip() and aborted:
        row["status"] = "drift"
    else:
        row["status"] = "unknown"
    return row


def drift_run(nodes: list[str], render, transport, *, session_prefix: str, commit_timer: str, workers: int,
              intended_dir: Path, substitute=None, secrets=None) -> list[dict]:
    """Rows sorted by device. render(node) -> config text (raises on failure). Every node is tried; one failure never
    stops the others (no wave stop, unlike lab.day2.waves)."""
    intended_dir = Path(intended_dir)
    intended_dir.mkdir(parents=True, exist_ok=True)
    push_one = make_push_one(ReadOnly(transport), intended_dir, session_prefix=session_prefix,
                             commit_timer=commit_timer, dry_run=True, substitute=substitute, secrets=secrets)

    def one(n: str) -> dict:
        try:
            text = render(n)
            if not isinstance(text, str) or not text.strip():
                raise DriftError("empty render")
        except Exception as e:  # any render failure is unknown, never no_change
            return {"device": n, "status": "unknown", "push_status": "not-run", "changes": [],
                    "detail": redact(f"render failed: {type(e).__name__}: {e}")[:300]}
        (intended_dir / f"{n}.cfg").write_text(text, encoding="utf-8")
        try:
            return classify(push_one(n))
        except Exception as e:  # noqa: BLE001 - fail closed
            return {"device": n, "status": "unknown", "push_status": "error", "changes": [],
                    "detail": redact(f"{type(e).__name__}: {e}")[:300]}

    if workers < 1:
        raise DriftError("max_workers must be >= 1")
    with ThreadPoolExecutor(max_workers=workers) as pool:
        rows = list(pool.map(one, sorted(set(nodes))))
    return rows


def report(rows: list[dict], site: str, now=None) -> dict:
    counts = {s: sum(1 for r in rows if r["status"] == s) for s in STATUSES}
    t = (now or (lambda: datetime.now(UTC)))()
    return {"site": site, "generated": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "counts": counts,
            "devices": sorted(rows, key=lambda r: r["device"])}


def summary_text(rep: dict) -> str:
    c = rep["counts"]
    lines = [f"drift report {rep['site']} {rep['generated']}: " + ", ".join(f"{s} {c[s]}" for s in STATUSES)]
    for r in rep["devices"]:
        if r["status"] == "drift":
            lines.append(f"DRIFT {r['device']}: {len(r['changes'])} line(s)")
            lines += [f"  {x['section'] or '-'}: {x['sign']} {x['line']}" for x in r["changes"][:20]]
        elif r["status"] == "unknown":
            lines.append(f"UNKNOWN {r['device']}: {r.get('push_status')}: {r.get('detail', '')[:160]}")
    return "\n".join(lines) + "\n"


def exposition(rep: dict, d: dict) -> str:
    """Prometheus text format: one gauge per status (zero included), FabricDesign.drift_report metric and label."""
    e = d["drift_report"]
    out = [f"# HELP {e['metric']} Devices per drift status in the last nightly drift report",
           f"# TYPE {e['metric']} gauge"]
    out += [f'{e["metric"]}{{{e["status_label"]}="{s}"}} {rep["counts"][s]}' for s in STATUSES]
    return "\n".join(out) + "\n"


def push_url(d: dict, site: str) -> str:
    from monitoring.design import PUSHGATEWAY_SLOT, monitoring_addresses
    from monitoring.targets import hostport
    e = d["drift_report"]
    addr = monitoring_addresses(d, site)
    if PUSHGATEWAY_SLOT not in addr:
        raise DriftError(f"monitoring_oob_slots has no slot for {PUSHGATEWAY_SLOT!r}")
    return f"http://{hostport(addr[PUSHGATEWAY_SLOT], e['listen_port'])}/metrics/job/{e['job_name']}"


def push_metrics(url: str, body: str, timeout: str, opener=None) -> None:
    """PUT (replace the job's group) to the Pushgateway; any failure is DriftError."""
    from monitoring.design import seconds
    o = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, data=body.encode(), method="PUT",
                                 headers={"Content-Type": "text/plain; version=0.0.4"})
    try:
        with o.open(req, timeout=seconds(timeout)) as r:
            if getattr(r, "status", 200) // 100 != 2:
                raise DriftError(f"push to {url}: HTTP {r.status}")
    except (urllib.error.URLError, OSError) as e:
        raise DriftError(f"push to {url} failed: {e}") from None


def artifact_definitions(path: Path = INFRAHUB_CONFIG) -> list[dict]:
    return list((yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}).get("artifact_definitions") or [])


def transform_for(name: str, groups: list[str], defs: list[dict]) -> str:
    """The transform of the one artifact definition whose target group holds the device."""
    hits = sorted({x.get("transformation", x.get("name")) for x in defs if x.get("targets") in set(groups)})
    if not hits:
        raise DriftError(f"{name}: no artifact definition targets its groups {sorted(groups)[:6]}")
    if len(hits) > 1:
        raise DriftError(f"{name}: more than one artifact definition targets it: {hits}")
    return hits[0]


def device_groups(edges: list[dict]) -> dict[str, list[str]]:
    out = {}
    for e in edges:
        n = e["node"]
        out[n["name"]["value"]] = [g["node"]["name"]["value"]
                                   for g in ((n.get("member_of_groups") or {}).get("edges") or [])]
    return out


def knobs(node: dict) -> tuple[str, str]:
    """(session prefix, commit timer) from the FabricDesign reply node; a missing value raises."""
    vals = {k: ((node.get(k) or {}).get("value") if isinstance(node.get(k), dict) else node.get(k)) for k in KNOBS}
    missing = [k for k, v in vals.items() if not v]
    if missing:
        raise DriftError(f"FabricDesign values not set: {missing}")
    return str(vals[KNOBS[0]]), str(vals[KNOBS[1]])


def infrahub_render(address: str, token_env: str, branch: str, timeout: str):
    from monitoring.design import seconds

    def render(name: str, transform: str) -> str:
        token = os.environ.get(token_env)
        if not token:
            raise DriftError(f"environment variable {token_env} is not set")
        env = dict(os.environ, INFRAHUB_ADDRESS=address, INFRAHUB_API_TOKEN=token, COLUMNS="100000")
        p = subprocess.run(["infrahubctl", "render", transform, f"device={name}", "--branch", branch],
                           capture_output=True, text=True, env=env, timeout=seconds(timeout), cwd=ROOT)
        if p.returncode != 0 or not p.stdout.strip():
            raise DriftError(f"render {transform} {name} rc {p.returncode}: {(p.stderr or p.stdout)[:200]}")
        return p.stdout
    return render


def run_site(d: dict, knob_values: dict, edges: list[dict], defs: list[dict], site: str, out_dir: Path, *, render,
             transport, opener=None, substitute=None, secrets=None) -> int:
    """One nightly run for one site: report files always written; exit 1 when the metrics push failed, else 0 (drift
    and unknown devices are reported and alerted, not an exit code)."""
    from monitoring.targets import monitored_devices
    e = d["drift_report"]
    prefix, timer = knobs(knob_values)
    names = [n for n, _, _ in monitored_devices(edges, d, site)]
    groups = device_groups(edges)

    def one(n: str) -> str:
        return render(n, transform_for(n, groups.get(n, []), defs))

    out = Path(out_dir)
    rows = drift_run(names, one, transport, session_prefix=prefix, commit_timer=timer, workers=e["max_workers"],
                     intended_dir=out / "intended", substitute=substitute, secrets=secrets)
    rep = report(rows, site)
    out.mkdir(parents=True, exist_ok=True)
    (out / REPORT_FILE).write_text(json.dumps(rep, indent=1) + "\n", encoding="utf-8")
    text = summary_text(rep)
    (out / SUMMARY_FILE).write_text(text, encoding="utf-8")
    print(text.splitlines()[0])
    try:
        push_metrics(push_url(d, site), exposition(rep, d), e["push_timeout"], opener)
    except DriftError as ex:
        print(f"ERROR {ex}", file=sys.stderr)
        return 1
    return 0


def systemd_units(d: dict, *, workdir: str, env_file: str, python: str, run_args: list[str]) -> dict[str, str]:
    """{file name: text} of the oneshot service and its timer (FabricDesign.drift_report)."""
    e = d["drift_report"]
    for v in (workdir, env_file, python, *run_args):
        if not _UNIT_ARG.match(str(v)):
            raise DriftError(f"unit argument {v!r} holds white space, a quote, % or a newline")
    unit = e["unit_name"]
    args = " ".join([python, "-m", "lab.day2.drift", "run", *run_args])
    service = "\n".join([
        "[Unit]", "Description=Fabric nightly drift report (read-only dry-run of every device)",
        "Wants=network-online.target", "After=network-online.target", "",
        "[Service]", "Type=oneshot", f"WorkingDirectory={workdir}", f"Environment=PYTHONPATH={workdir}",
        f"EnvironmentFile={env_file}", f"ExecStart={args}", f"TimeoutStartSec={e['run_timeout']}", "NoNewPrivileges=true",
        ""])
    timer = "\n".join([
        "[Unit]", f"Description=Schedule of {unit}.service", "",
        "[Timer]", f"OnCalendar={e['schedule']}", f"RandomizedDelaySec={e['randomized_delay']}", "Persistent=true",
        f"Unit={unit}.service", "", "[Install]", "WantedBy=timers.target", ""])
    return {f"{unit}.service": service, f"{unit}.timer": timer}


# ---------------------------------------------------------------- CLI
def _fetch(a):
    from monitoring import targets
    from monitoring.design import parse_design
    client = targets.sdk_client(a.address, a.token_env)
    reply = targets.fetch_design_reply(client, a.branch, a.design)
    return client, reply, parse_design(reply)


class _Secrets(dict):
    """{node: secret values}, filled while the run goes; truthy when empty, so make_push_one keeps this same dict."""

    def __bool__(self) -> bool:
        return True


def _vault(a, site: str):
    """Per-device lazy secrets hook: a vault failure makes that device unknown (make_push_one refuses it)."""
    if not a.vault_addr:
        return None, None
    from lab.day2.vault import VaultClient
    from lab.day2.vault import substitute as substitute_marker
    client = VaultClient(a.vault_addr, a.vault_token_env, a.vault_mount, a.vault_prefix, verify_tls=True,
                         timeout=a.vault_timeout)
    secrets = _Secrets()

    def hook(node: str, text: str) -> str:
        lines = client.aaa_lines(site, node)
        secrets[node] = [ln.split()[-1] for ln in lines]
        return substitute_marker(text, lines)
    return hook, secrets


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lab.day2.drift", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("run", "units"):
        p = sub.add_parser(name)
        for opt in ("address", "token-env", "branch", "design", "site"):
            p.add_argument(f"--{opt}", required=True)
        for opt in ("addr", "token-env", "mount", "prefix"):
            p.add_argument(f"--vault-{opt}")
    r = sub.choices["run"]
    r.add_argument("--out-dir", required=True)
    r.add_argument("--vault-timeout", type=float, help="seconds; required with --vault-addr")
    u = sub.choices["units"]
    for opt in ("report-dir", "workdir", "env-file", "python", "unit-dir"):
        u.add_argument(f"--{opt}", required=True)
    u.add_argument("--vault-timeout")
    a = ap.parse_args(argv)
    if a.vault_addr and not all((a.vault_token_env, a.vault_mount, a.vault_prefix, a.vault_timeout)):
        ap.error("--vault-addr needs --vault-token-env, --vault-mount, --vault-prefix and --vault-timeout")
    try:
        client, reply, d = _fetch(a)
        if a.cmd == "units":
            args = ["--address", a.address, "--token-env", a.token_env, "--branch", a.branch, "--design", a.design,
                    "--site", a.site, "--out-dir", a.report_dir]
            if a.vault_addr:
                args += ["--vault-addr", a.vault_addr, "--vault-token-env", a.vault_token_env, "--vault-mount",
                         a.vault_mount, "--vault-prefix", a.vault_prefix, "--vault-timeout", str(a.vault_timeout)]
            out = Path(a.unit_dir)
            out.mkdir(parents=True, exist_ok=True)
            for n, text in systemd_units(d, workdir=a.workdir, env_file=a.env_file, python=a.python,
                                         run_args=args).items():
                (out / n).write_text(text, encoding="utf-8")
                print(f"written: {out / n}")
            return 0
        from lab.eos_transport import EapiTransport
        from monitoring import targets
        from monitoring.design import seconds
        e = d["drift_report"]
        edges = targets.fetch_devices(client, a.branch, DEVICES_QUERY_FILE)
        devs = {n: addr for n, addr, _ in targets.monitored_devices(edges, d, a.site)}
        tr = EapiTransport(devs, os.environ["EOS_USERNAME"], os.environ["EOS_PASSWORD"], verify_tls=e["verify_tls"],
                           timeout=seconds(e["eapi_timeout"]), scheme=d["eapi_protocol"])
        hook, secrets = _vault(a, a.site)
        node = reply["FabricDesign"]["edges"][0]["node"]
        return run_site(d, node, edges, artifact_definitions(), a.site, Path(a.out_dir),
                        render=infrahub_render(a.address, a.token_env, a.branch, e["render_timeout"]), transport=tr,
                        substitute=hook, secrets=secrets)
    except Exception as ex:  # catch-all by design: one line, no traceback, non-zero exit (no report = stale alert)
        print(f"ERROR {type(ex).__name__}: {ex}"[:600], file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
