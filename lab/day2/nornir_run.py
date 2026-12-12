"""Day-2 runner: inventory groups -> waves -> push_config over eAPI. Every value is an explicit argument or env.

First eAPI certificate delivery to switches that still serve the EOS self-signed certificate, from a host shell
(EOS_USERNAME, EOS_PASSWORD, INFRAHUB_API_TOKEN and VAULT_TOKEN in the environment):

  python3 -m lab.day2.nornir_run --bootstrap-tls DC1-POD01-L1 DC1-POD01-L2 \
      --intended-dir <rendered configs> --session-prefix day2 --commit-timer 00:05:00 \
      --infrahub-url https://<infrahub> --branch main --token-env INFRAHUB_API_TOKEN --scheme https --timeout 300 \
      --vault-addr https://<vault> --vault-token-env VAULT_TOKEN --vault-mount <mount> --vault-prefix <prefix> \
      --vault-site <site> --tls-min-valid-days <FabricDesign eapi_certificate_min_valid_days>
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

import yaml

from lab.day2.eapi_tls import (
    TlsCheckError,
    check_pair,
    files_on_switch,
    fingerprint,
    pem_certificates,
    public_key_matches,
)
from lab.day2.inventory import InventoryError, expand_waves, load_inventory, plugin_options
from lab.day2.push import PushResult, push_config
from lab.day2.vault import VaultClient, VaultError, eapi_tls_files, has_marker, tls_delivery_commands
from lab.day2.vault import substitute as substitute_marker
from lab.day2.waves import OK_STATUSES, run_waves
from lab.eos_transport import CommandError, EapiTransport, TransportError


def load_waves_file(path: Path) -> list[list[str]]:
    doc = yaml.safe_load(path.read_text())
    waves = doc.get("waves") if isinstance(doc, dict) else None
    if not isinstance(waves, list) or not waves or not all(
            isinstance(w, list) and w and all(isinstance(e, str) for e in w) for w in waves):
        raise InventoryError(f"{path}: want 'waves:' as a non-empty list of non-empty lists of group expressions")
    return waves


_B64_RUN = re.compile(r"[A-Za-z0-9+/=]+")


def _forms(v: str) -> list[str]:
    """v and the forms it takes when an error text quotes it: JSON-escaped, repr, CRLF line ends (also escaped)."""
    out = []
    for x in (v, v.replace("\n", "\r\n")):
        out += [x, json.dumps(x)[1:-1], repr(x)[1:-1]]
    return sorted({f for f in out if f}, key=len, reverse=True)


def _pem_fragments(text: str, v: str) -> str:
    """Hide what is left of a PEM secret's body: any run of 8 or more base64 characters found in the body (a part
    of a line, or a wrapped piece across lines), and any whole body line, however short (the last one)."""
    lines = [ln.strip() for ln in v.splitlines() if ln.strip() and not ln.startswith("-----")]
    body = "".join(lines)
    out, last = [], 0
    for m in _B64_RUN.finditer(text):
        a, run = m.start(), m[0]
        if a and text[a - 1] == "\\" and run[0] in "nr":   # after an escaped line end
            a, run = a + 1, run[1:]
        if (len(run) >= 8 and run in body) or (len(run) >= 2 and run in lines):
            out += [text[last:a], "***"]
            last = a + len(run)
    return "".join(out) + text[last:]


def redact(text: str, values) -> str:
    for v in values:
        if v:
            for f in _forms(v):
                text = text.replace(f, "***")
            if "-----BEGIN" in v:
                text = _pem_fragments(text, v)
    return text


def _mgmt_address(transport, node: str) -> str:
    """The address the transport dials for node, without a port ('' when the transport has no target list)."""
    a = (getattr(transport, "targets", None) or {}).get(node, "")
    if a.startswith("["):
        return a[1:].split("]", 1)[0]
    return a.rsplit(":", 1)[0] if a.count(":") == 1 else a


def _tls_refusal(node: str, message: str) -> str | None:
    """A refusal that names the first-delivery case when the first call failed on certificate verification."""
    if "nothing loaded" in message and re.search(r"CERTIFICATE_VERIFY_FAILED|certificate verify failed", message):
        return (f"{node} serves an eAPI certificate that does not verify, nothing loaded. This is the first-delivery "
                "case (the switch still has its self-signed certificate). Bootstrap it once with the same arguments "
                f"plus: --bootstrap-tls {node}")
    return None


CERT_READ_CMD = "more certificate:{}"   # text output holds the PEM of a file in certificate:


def switch_cert(transport, node: str, name: str) -> str:
    """PEM of the certificate file `name` on the switch; TlsCheckError when it cannot be read."""
    try:
        r = transport.run(node, [CERT_READ_CMD.format(name)], "text")[0]
    except TransportError as e:
        why = f"eAPI error {e.code}: {e.message}" if isinstance(e, CommandError) else str(e)
        raise TlsCheckError(f"cannot read certificate:{name} on the switch ({why})") from None
    pems = pem_certificates(r.get("output", "") if isinstance(r, dict) else str(r))
    if not pems:
        raise TlsCheckError(f"certificate:{name} on the switch holds no PEM certificate")
    return pems[0]


def copy_step(transport, node: str, names: tuple[str, str], pems: tuple[str, str], *, read_only: bool = False):
    """pre_load step for push_config, for the file names the config gives (Infrahub owns them):
    both files absent -> copy the (already checked) pair; both present -> the switch's certificate must be the
    vault's and its public key must be the vault key's, else refuse with nothing loaded. A live file is never
    overwritten: a rotation uses new names in Infrahub. Old files are never deleted either, since a commit timer
    rollback may go back to a profile using them. read_only (dry run): the same checks, never a copy.

    The key file on the switch itself is not read: the push never pulls a private key off a switch. A key file
    that does not match is caught after the load: the profile goes invalid, eAPI stops answering, the verify after
    the commit fails and the commit timer rolls back to the previous profile."""
    def step():
        try:
            have = [r.get("output", "") if isinstance(r, dict) else str(r)
                    for r in transport.run(node, ["dir certificate:", "dir sslkey:"], "text")]
            c_in, k_in = names[0] in files_on_switch(have[0]), names[1] in files_on_switch(have[1])
            if c_in and k_in:
                on_switch = switch_cert(transport, node, names[0])
                if fingerprint(on_switch) != fingerprint(pems[0]):
                    return "refused", (f"certificate:{names[0]} on the switch is not the vault's certificate; a live "
                                       "file is never overwritten, give the new pair new names in Infrahub; "
                                       "nothing loaded")
                if not public_key_matches(on_switch, pems[1]):
                    return "refused", (f"the vault key does not match certificate:{names[0]} on the switch; "
                                       "nothing loaded")
                return None
            if c_in or k_in:
                return "refused", (f"only one of certificate:{names[0]} and sslkey:{names[1]} is on the switch; "
                                   "check it by hand; nothing loaded")
            if not read_only:
                transport.run(node, tls_delivery_commands(*names, *pems), "json")
        except (VaultError, TlsCheckError) as e:
            return "refused", f"eAPI certificate: {e}; nothing loaded"
        except TransportError as e:  # str(e) of a command error repeats the command, whose input is the key
            why = f"eAPI error {e.code}: {e.message}" if isinstance(e, CommandError) else str(e)
            return "failed", f"eAPI certificate {'check' if read_only else 'copy'} failed, nothing loaded: {why}"
        return None
    return step


def prepare_tls(transport, node: str, text: str, pems, min_valid_days) -> tuple[str, str]:
    """The certificate and key file names the config gives, after the pair checks; TlsCheckError otherwise."""
    names = eapi_tls_files(text)
    if pems is None:
        raise TlsCheckError(f"config names eAPI certificate files {names[0]}, {names[1]} but no certificate was "
                            "read for this node")
    if min_valid_days is None:
        raise TlsCheckError("no minimum certificate validity given (--tls-min-valid-days)")
    bad = check_pair(*pems, names=[_mgmt_address(transport, node), node], min_valid_days=min_valid_days)
    if bad:
        raise TlsCheckError("; ".join(bad))
    return names


def make_push_one(transport, intended_dir: Path, *, session_prefix: str, commit_timer: str, dry_run: bool,
                  substitute=None, secrets=None, tls_files=None, tls_min_valid_days=None):
    """substitute: optional (node, config_text) -> config_text hook run before the push (vault secrets).
    secrets: optional {node: [secret values]}; every value is redacted from the result message and diff.
    tls_files: optional {node: (certificate PEM, key PEM)} for the eAPI SSL profile the config names.

    A config that still holds the secrets marker after the hook (or with no hook) is refused before any session opens.
    tls_min_valid_days: the certificate must stay valid at least this many days (design value).

    A config that names eAPI certificate files: the pair is checked (key match, validity, SAN); after push_config's
    own refusal checks, copy_step copies the files when the switch has neither, accepts them when the switch's
    certificate is the vault's, and refuses otherwise; then the session is loaded. Without a usable pair the node is
    refused with nothing changed. A dry run with a pair runs the same checks read-only and copies nothing.
    """
    def verify(node: str) -> bool:
        return transport.eos_text(node, "show version")[0] == 0  # liveness only: eAPI still answers after commit

    def push_one(node: str) -> PushResult:
        r = _push_one(node)
        if r.status != "refused" and (why := _tls_refusal(node, r.message)):
            r.status, r.message = "refused", why
        vals = (secrets or {}).get(node, [])
        r.message, r.diff = redact(r.message, vals), redact(r.diff, vals)
        return r

    def _push_one(node: str) -> PushResult:
        f = intended_dir / f"{node}.cfg"
        if not f.is_file():
            return PushResult(node, "refused", message=f"no intended config {f}")
        text = f.read_text()
        try:
            if substitute is not None and has_marker(text):
                text = substitute(node, text)
        except VaultError as e:
            return PushResult(node, "refused", message=f"secrets substitution failed: {e}")
        if has_marker(text):
            return PushResult(node, "refused", message="config still holds the vault secrets marker")
        pre_load = None
        try:
            if eapi_tls_files(text) is not None and (not dry_run or node in (tls_files or {})):
                names = prepare_tls(transport, node, text, (tls_files or {}).get(node), tls_min_valid_days)
                pre_load = copy_step(transport, node, names, tls_files[node], read_only=dry_run)
        except (VaultError, TlsCheckError) as e:
            return PushResult(node, "refused", message=f"eAPI certificate: {e}; nothing loaded")
        return push_config(transport, node, text, session_name=session_prefix, commit_timer=commit_timer,
                           verify=verify, dry_run=dry_run, pre_load=pre_load)
    return push_one


def vault_plan(a, nodes, client=None):
    """(hook, secrets) from the --vault-* arguments, or (None, {}) without --vault-addr. One site per run.

    Lines for EVERY node are read before anything is pushed, so a vault failure aborts before wave 1.
    secrets maps node -> the secret values to redact from output.
    """
    if not getattr(a, "vault_addr", None):
        return None, {}
    client = client or VaultClient(a.vault_addr, a.vault_token_env, a.vault_mount, a.vault_prefix,
                                   verify_tls=not a.vault_insecure, timeout=a.timeout)
    lines = {n: client.aaa_lines(a.vault_site, n) for n in nodes}
    secrets = {n: [ln.split()[-1] for ln in ls] for n, ls in lines.items()}
    return (lambda node, text: substitute_marker(text, lines[node])), secrets


def tls_plan(a, nodes, client=None):
    """({node: (certificate PEM, key PEM)}, {node: [key PEM]}) from the vault, or ({}, {}) without --vault-addr.
    Read for every node before anything is pushed, like the AAA secrets."""
    if not getattr(a, "vault_addr", None):
        return {}, {}
    client = client or VaultClient(a.vault_addr, a.vault_token_env, a.vault_mount, a.vault_prefix,
                                   verify_tls=not a.vault_insecure, timeout=a.timeout)
    files = {}
    for n in nodes:
        try:
            files[n] = client.eapi_tls(a.vault_site, n)
        except VaultError as e:
            raise VaultError(f"{n}: {e}") from None
    return files, {n: [k] for n, (_, k) in files.items()}


def tls_lines(text: str) -> list[str]:
    """The SSL profile block, then the eAPI protocol line of a config, as session commands (nothing else)."""
    sec, api, block = [], [], ""
    for ln in text.split("\n"):
        if ln and not ln.startswith(" ") and ln != "!":
            block = ln.strip()
            if block == "management security":
                sec.append(block)
        elif block == "management security" and ln.strip() not in ("", "!"):
            sec.append(ln.strip())
        elif block == "management api http-commands" and ln.strip().startswith("protocol ") and " ssl profile " in ln:
            api = ["management api http-commands", ln.strip()]
    if len(sec) < 3 or not api:
        raise TlsCheckError("intended config has no SSL profile block and eAPI protocol line")
    return sec + api


def bootstrap_tls(a, nodes, *, insecure, verified, files, out=sys.stdout, token=None, wait=5.0, tries=12) -> int:
    """First delivery for named switches that still serve the EOS self-signed certificate: check the pair, copy it
    (names from the config, so from Infrahub) over an UNVERIFIED connection (the password goes to an endpoint not
    yet proven; use on a trusted management network only), then load only the SSL profile lines in a configure
    session with the commit timer. The session is confirmed only after a VERIFIED eAPI call succeeds, else EOS rolls
    it back. No other config line is loaded."""
    import secrets as _s
    bad = 0
    for n in nodes:
        def say(status, msg, n=n):
            print(f"{n:<30} {status:<10} {redact(msg, [files.get(n, ('', ''))[1]])}", file=out)
        f = Path(a.intended_dir) / f"{n}.cfg"
        if not f.is_file():
            say("refused", f"no intended config {f}")
            bad += 1
            continue
        try:
            text = f.read_text()
            names = prepare_tls(insecure, n, text, files.get(n), a.tls_min_valid_days)
            lines = tls_lines(text)
        except (VaultError, TlsCheckError) as e:
            say("refused", f"eAPI certificate: {e}; nothing changed")
            bad += 1
            continue
        stop = copy_step(insecure, n, names, files[n])()
        if stop:
            say(*stop)
            bad += 1
            continue
        name = f"{a.session_prefix}-tls-{(token or (lambda: _s.token_hex(2)))()}"
        try:
            insecure.run(n, [f"configure session {name}", *lines, "end"], "json")
            insecure.run(n, [f"configure session {name}", f"commit timer {a.commit_timer}"], "json")
        except TransportError as e:
            why = f"eAPI error {e.code}: {e.message}" if isinstance(e, CommandError) else str(e)
            say("failed", f"profile session {name} failed: {why}; check the switch")
            bad += 1
            continue
        ok = False
        for _ in range(tries):
            try:
                verified.run(n, ["show version"], "json")
                ok = True
                break
            except TransportError:
                time.sleep(wait)
        if not ok:
            say("failed", f"files {names[0]}, {names[1]} copied; eAPI does not verify after the profile change, "
                f"session {name} not confirmed, EOS rolls it back after {a.commit_timer}")
            bad += 1
            continue
        try:
            verified.run(n, [f"configure session {name} commit", "copy running-config startup-config"], "json")
        except TransportError as e:
            say("failed", f"confirm or save of session {name} failed: {e}; check the switch")
            bad += 1
            continue
        say("delivered", f"files {names[0]}, {names[1]}; profile confirmed over a verified connection, saved")
    return 1 if bad else 0


def run(a, *, loader=load_inventory, transport=None, out=sys.stdout, vault=None) -> int:
    inv = loader(plugin_options(address=a.infrahub_url, branch=a.branch, token_env=a.token_env,
                                       defaults_file=a.defaults_file, group_file=a.group_file))
    if getattr(a, "bootstrap_tls", None):
        unknown = sorted(set(a.bootstrap_tls) - set(inv.hosts))
        if unknown:
            raise InventoryError(f"--bootstrap-tls names hosts not in the inventory: {unknown}")
        files, _ = tls_plan(a, a.bootstrap_tls, vault)
        hosts = {h: inv.hosts[h] for h in a.bootstrap_tls}
        def mk(v):
            return EapiTransport(hosts, os.environ["EOS_USERNAME"], os.environ["EOS_PASSWORD"], verify_tls=v,
                                 timeout=a.timeout, scheme=a.scheme)
        ins, ver = (transport, transport) if transport is not None else (mk(False), mk(True))
        return bootstrap_tls(a, a.bootstrap_tls, insecure=ins, verified=ver, files=files, out=out)
    waves = expand_waves(load_waves_file(Path(a.waves)), inv)
    if transport is None:
        transport = EapiTransport(dict(inv.hosts), os.environ["EOS_USERNAME"],
                                  os.environ["EOS_PASSWORD"], verify_tls=not a.insecure, timeout=a.timeout,
                                  scheme=a.scheme)
    hook, secrets = vault_plan(a, [n for w in waves for n in w], vault)
    if hook is not None and getattr(transport, "raw_dir", None):
        raise VaultError("raw output saving (raw_dir) is refused while the vault hook is on: it would write secrets")
    tls, tls_secrets = tls_plan(a, [n for w in waves for n in w], vault)
    secrets = {n: secrets.get(n, []) + tls_secrets.get(n, []) for n in set(secrets) | set(tls_secrets)}
    rep = run_waves(waves, make_push_one(transport, Path(a.intended_dir), session_prefix=a.session_prefix,
                                         commit_timer=a.commit_timer, dry_run=a.dry_run,
                                         substitute=hook, secrets=secrets, tls_files=tls,
                                         tls_min_valid_days=getattr(a, "tls_min_valid_days", None)), a.max_workers)
    every = [v for vs in secrets.values() for v in vs]
    print(f"{'wave':<5} {'host':<30} {'status':<22} message", file=out)
    for i, w in enumerate(waves):
        for n in w:
            r = rep.results.get(n)
            # the whole message: a refusal ends with what to do next (for example --bootstrap-tls <host>)
            print(f"{i:<5} {n:<30} {rep.node_status[n]:<22} {redact(r.message if r else '', every)}", file=out)
    bad = [n for n, s in rep.node_status.items() if s not in OK_STATUSES]
    return 1 if bad else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--waves", help="YAML: waves: [[group expr, ...], ...]; 'a&b' intersects (push only)")
    ap.add_argument("--intended-dir", required=True)
    ap.add_argument("--session-prefix", required=True)
    ap.add_argument("--commit-timer", required=True, help="hh:mm:ss")
    ap.add_argument("--max-workers", type=int, help="push only")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--infrahub-url", required=True)
    ap.add_argument("--branch", required=True)
    ap.add_argument("--token-env", required=True, help="name of the env var holding the Infrahub token")
    ap.add_argument("--defaults-file", help="Nornir defaults YAML (may be empty; optional with --bootstrap-tls)")
    ap.add_argument("--group-file", help="Nornir groups YAML (may be empty; optional with --bootstrap-tls)")
    ap.add_argument("--scheme", choices=["https", "http"], required=True)
    ap.add_argument("--timeout", type=float, required=True)
    ap.add_argument("--insecure", action="store_true", help="do not verify switch certificates")
    ap.add_argument("--vault-insecure", action="store_true",
                    help="vault only: allow http:// or skip certificate checks (--insecure is for switches only)")
    for opt, h in (("addr", "OpenBao address; enables the pre-push secrets substitution"),
                   ("token-env", "name of the env var holding the vault token"), ("mount", "KV v2 mount"),
                   ("prefix", "secret path prefix inside the mount"), ("site", "site name (one site per run)")):
        ap.add_argument(f"--vault-{opt}", help=h)
    ap.add_argument("--tls-min-valid-days", type=int,
                    help="design value: the eAPI certificate must stay valid this many days "
                         "(required with --vault-addr)")
    ap.add_argument("--bootstrap-tls", nargs="+", metavar="HOST",
                    help="first delivery only: copy the eAPI certificate to these hosts over an unverified connection "
                         "and switch their SSL profile; loads no other config (needs --vault-addr)")
    a = ap.parse_args(argv)
    if a.vault_addr and a.tls_min_valid_days is None:
        ap.error("--vault-addr needs --tls-min-valid-days (FabricDesign eapi_certificate_min_valid_days)")
    if a.bootstrap_tls and not a.vault_addr:
        ap.error("--bootstrap-tls needs --vault-addr")
    if a.bootstrap_tls and a.dry_run:
        ap.error("--bootstrap-tls cannot be combined with --dry-run: bootstrap copies files and changes the SSL "
                 "profile; check the pair with a push dry run instead")
    if not a.bootstrap_tls:
        missing = [f"--{k.replace('_', '-')}" for k in ("waves", "max_workers", "defaults_file", "group_file")
                   if getattr(a, k) is None]
        if missing:
            ap.error(f"a push needs {' '.join(missing)}")
    if a.vault_addr and not all((a.vault_token_env, a.vault_mount, a.vault_prefix, a.vault_site)):
        ap.error("--vault-addr needs --vault-token-env, --vault-mount, --vault-prefix and --vault-site")
    tmp = None
    if a.bootstrap_tls:
        import tempfile
        tmp = Path(tempfile.mkdtemp(prefix="bootstrap-tls-"))
        for k in ("defaults_file", "group_file"):
            if getattr(a, k) is None:
                (tmp / f"{k}.yml").write_text("")
                setattr(a, k, str(tmp / f"{k}.yml"))
    try:
        return run(a)
    except Exception as e:  # catch-all by design: one line, no traceback, non-zero exit
        print(f"ERROR {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    finally:
        if tmp is not None:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
