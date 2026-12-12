"""eAPI TLS profile: rendered configs and the delivery of the certificate files.

The Day-2 push and the drain/upgrade tooling verify the switch's eAPI certificate. A config that sets only
`protocol https` leaves the switch on its self-signed certificate, so every verified call fails, and a full-replace
push removes any profile added by hand. Every rendered config therefore carries the SSL profile, with its name and
file names from the design data, and the push copies the certificate and key from the vault onto the switch before
it loads a config that names them.
"""
from __future__ import annotations

import copy
import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jinja2
import pytest
import yaml

from lab.day2.eapi_tls import check_pair
from lab.day2.nornir_run import bootstrap_tls, make_push_one, redact, tls_lines, tls_plan
from lab.day2.vault import VaultError, eapi_tls_files, tls_delivery_commands
from lab.eos_transport import CommandError, TransportError
from lab.security.eapi_tls import make_ca, node_pair, write_lab

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
import render_harness as H  # noqa: E402

BASELINES = sorted((ROOT / "tests" / "expected-configs").glob("*.cfg"))
FIXTURES = sorted((ROOT / "tests" / "fixtures").glob("config_*.json"))
KEYS = ("eapi_ssl_profile", "eapi_certificate", "eapi_certificate_key")
CERT = "-----BEGIN CERTIFICATE-----\nMIIBfake\n-----END CERTIFICATE-----\n"
KEY = "-----BEGIN PRIVATE KEY-----\nMIIEfakekey\n-----END PRIVATE KEY-----\n"
MAINT_ACTIVE = {"units": {"System": {"state": "active"}}}


def design() -> dict:
    doc = yaml.safe_load((ROOT / "objects" / "07-design.yml").read_text())
    return doc["spec"]["data"][0]


def tls_block(text: str) -> tuple[str, str, str, str] | None:
    """(profile, certificate, key, profile used by eAPI) or None."""
    m = re.search(r"^management security\n   ssl profile (\S+)\n      certificate (\S+) key (\S+)\n!$", text, re.M)
    p = re.search(r"^management api http-commands\n   protocol https ssl profile (\S+)$", text, re.M)
    return (m[1], m[2], m[3], p[1]) if m and p else None


@pytest.mark.parametrize("path", BASELINES, ids=lambda p: p.stem)
def test_every_baseline_carries_the_profile_from_the_design(path):
    d = design()
    assert tls_block(path.read_text()) == (d["eapi_ssl_profile"], d["eapi_certificate"],
                                           d["eapi_certificate_key"], d["eapi_ssl_profile"])


def test_profile_check_negative_control():
    good = BASELINES[0].read_text()
    assert tls_block(good) is not None
    assert tls_block(good.replace(" ssl profile ", " ssl-profile ")) is None
    assert tls_block(re.sub(r"(protocol https) ssl profile \S+", r"\1", good)) is None


@pytest.mark.parametrize("path", [f for f in FIXTURES if json.loads(f.read_text())["transform"] in
                                  ("leaf_config", "super_spine_config", "border_leaf_config")], ids=lambda p: p.stem)
@pytest.mark.parametrize("key", KEYS)
def test_render_fails_without_a_value(path, key):
    fx = json.loads(path.read_text())
    H.render(fx["transform"], fx["data"])
    data = copy.deepcopy(fx["data"])
    found = 0
    for edge in data["FabricDesign"]["edges"]:
        if key in edge["node"]:
            edge["node"][key]["value"] = None
            found += 1
    assert found == 1, f"{key} not in the fixture"
    with pytest.raises(jinja2.exceptions.UndefinedError):
        H.render(fx["transform"], data)


def test_schema_and_queries_carry_the_keys():
    schema = (ROOT / "schemas" / "design.yml").read_text()
    for k in KEYS:
        assert f"- name: {k}\n" in schema
        for q in ("leaf_config", "pod_spine_config", "super_spine_config", "border_pod_config"):
            assert f"{k} {{ value }}" in (ROOT / "queries" / f"{q}.gql").read_text(), (k, q)


# ---------------------------------------------------------------- delivery
def test_files_named_by_the_config():
    text = BASELINES[0].read_text()
    d = design()
    assert eapi_tls_files(text) == (d["eapi_certificate"], d["eapi_certificate_key"])
    assert eapi_tls_files("management api http-commands\n   protocol https\n") is None
    with pytest.raises(VaultError):
        eapi_tls_files(text.replace(f"key {d['eapi_certificate_key']}", "key ../x"))


def test_delivery_commands():
    cmds = tls_delivery_commands("eapi.crt", "eapi.key", CERT, KEY)
    assert cmds == [{"cmd": "copy terminal: certificate:eapi.crt", "input": CERT},
                    {"cmd": "copy terminal: sslkey:eapi.key", "input": KEY}]
    for bad in (("x y", "k", CERT, KEY), ("c", "k", KEY, KEY), ("c", "k", CERT, CERT), ("c", "k", CERT, "")):
        with pytest.raises(VaultError):
            tls_delivery_commands(*bad)


CA, CA_KEY = make_ca(30)
GOOD = node_pair(CA, CA_KEY, "L1", "192.0.2.1", 30)
OTHER = node_pair(CA, CA_KEY, "L1", "192.0.2.1", 30)
DAYS = design()["eapi_certificate_min_valid_days"]


def dict_cmds(calls):
    return [c for c in calls if isinstance(c[0], dict)]


class Rec:
    def __init__(self, have="", table=None, maint=None, served=None):
        self.calls, self.have, self.served = [], have, served
        self.table, self.maint = table or {"sessions": {}}, maint or MAINT_ACTIVE

    def run(self, node, cmds, fmt="json"):
        self.calls.append(cmds)
        if isinstance(cmds[0], str) and cmds[0].startswith("configure session") and len(cmds) > 2:
            raise RuntimeError("stop")  # reached the load
        if cmds == ["show maintenance"]:
            return [self.maint]
        if cmds[0] == "dir certificate:":
            return [{"output": self.have}, {"output": self.have}]
        if isinstance(cmds[0], str) and cmds[0].startswith("more certificate:"):
            return [{"output": self.served or ""}]
        return [{}] * len(cmds) if isinstance(cmds[0], dict) else [self.table]

    def eos_text(self, node, cmd):
        return 0, ""


def intended(tmp_path) -> Path:
    (tmp_path / "L1.cfg").write_text(BASELINES[0].read_text().replace("__VAULT_INCLUDE_AAA_SECRETS__\n", ""))
    return tmp_path


def push(tmp_path, t, *, dry_run=False, files=None, days=DAYS, **kw):
    return make_push_one(t, intended(tmp_path), session_prefix="t", commit_timer="00:05:00", dry_run=dry_run,
                         tls_files={"L1": GOOD} if files is None else files, tls_min_valid_days=days, **kw)


def names():
    return design()["eapi_certificate"], design()["eapi_certificate_key"]


def listing(*files):
    return "Directory of x:/\n" + "".join(f"  -rw-  1200  Nov 2 10:00  {f}\n" for f in files) + "\n1000 bytes total\n"


def test_absent_files_copied_under_the_infrahub_names_after_the_checks_and_before_the_load(tmp_path):
    t = Rec()
    with pytest.raises(RuntimeError):
        push(tmp_path, t)("L1")
    c, k = names()
    first = [x[0] for x in t.calls]
    i_maint = first.index("show maintenance")
    i_copy = next(i for i, x in enumerate(t.calls) if isinstance(x[0], dict))
    i_load = len(t.calls) - 1
    assert i_maint < i_copy < i_load
    assert [x["cmd"] for x in t.calls[i_copy]] == [f"copy terminal: certificate:{c}", f"copy terminal: sslkey:{k}"]
    loaded = [x.strip() for x in t.calls[i_load] if isinstance(x, str)]
    assert f"certificate {c} key {k}" in loaded          # the render's own names: drift and Ansible see the same


def test_present_same_certificate_is_a_no_op(tmp_path):
    c, k = names()
    t = Rec(have=listing(c, k), served=GOOD[0])
    with pytest.raises(RuntimeError):
        push(tmp_path, t)("L1")
    assert dict_cmds(t.calls) == [] and [f"more certificate:{c}"] in t.calls


@pytest.mark.parametrize("have,served,why", [
    ("both", OTHER[0], "not the vault's certificate"),
    ("both", "no pem here", "holds no PEM"),
    ("cert", None, "only one of"),
], ids=["different", "unreadable", "partial"])
def test_present_different_or_partial_is_refused_and_nothing_written(tmp_path, have, served, why):
    c, k = names()
    t = Rec(have=listing(c, k) if have == "both" else listing(c), served=served)
    r = push(tmp_path, t)("L1")
    assert r.status == "refused" and why in r.message and "nothing loaded" in r.message
    assert dict_cmds(t.calls) == [] and not any(x[0].startswith("configure session") for x in t.calls)


@pytest.mark.parametrize("state", ["timer", "maintenance"])
def test_refused_push_copies_nothing(tmp_path, state):
    t = Rec(table={"sessions": {}, "commitTimerSessionName": "other"}) if state == "timer" else \
        Rec(maint={"units": {"System": {"state": "underMaintenance"}}})
    r = push(tmp_path, t)("L1")
    assert r.status == "refused" and dict_cmds(t.calls) == []


@pytest.mark.parametrize("files,days,why", [
    ({"L1": (GOOD[0], OTHER[1])}, DAYS, "does not match"),
    ({"L1": node_pair(CA, CA_KEY, "L1", "192.0.2.1", DAYS - 1)}, DAYS, "expires"),
    ({"L1": node_pair(CA, CA_KEY, "L9", "192.0.2.9", 30)}, DAYS, "cover none"),
    ({}, DAYS, "no certificate was read"),
    ({"L1": GOOD}, None, "minimum certificate validity"),
])
def test_unusable_pair_refused_with_nothing_sent(tmp_path, files, days, why):
    t = Rec()
    r = push(tmp_path, t, files=files, days=days)("L1")
    assert r.status == "refused" and why in r.message and t.calls == []


def test_check_pair_validity_window_and_san():
    now = datetime.now(UTC)
    assert check_pair(*GOOD, names=["192.0.2.1"], min_valid_days=DAYS) == []
    assert check_pair(*GOOD, names=["", "l1"], min_valid_days=DAYS) == []
    assert check_pair(*GOOD, names=["192.0.2.1"], min_valid_days=DAYS, now=now - timedelta(days=1))  # not yet valid
    assert check_pair(*GOOD, names=["192.0.2.1"], min_valid_days=31)


def test_dry_run_copies_nothing(tmp_path):
    t = Rec()
    with pytest.raises(RuntimeError):
        push(tmp_path, t, dry_run=True)("L1")
    assert dict_cmds(t.calls) == [] and ["dir certificate:", "dir sslkey:"] in t.calls
    assert f"certificate {names()[0]} key {names()[1]}" in [x.strip() for x in t.calls[-1]]


def test_copy_failure_fails_before_the_load(tmp_path):
    class Fail(Rec):
        def run(self, node, cmds, fmt="json"):
            if isinstance(cmds[0], dict):
                raise CommandError(1002, "invalid input", 0, cmds[1])  # its str() holds the key, escaped
            return super().run(node, cmds, fmt)
    t = Fail()
    r = push(tmp_path, t, secrets={"L1": [GOOD[1]]})("L1")
    assert r.status == "failed" and "nothing loaded" in r.message and "1002" in r.message
    assert all(ln.strip() not in r.message for ln in GOOD[1].splitlines()[1:-1])
    assert not any(isinstance(c[0], str) and "rollback clean-config" in c for c in t.calls)


def test_untrusted_certificate_is_a_clear_bootstrap_refusal(tmp_path):
    class SelfSigned(Rec):
        def run(self, node, cmds, fmt="json"):
            raise TransportError(f"{node}: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed")
    r = push(tmp_path, SelfSigned())("L1")
    assert r.status == "refused" and "first-delivery" in r.message and "--bootstrap-tls L1" in r.message
    r = push(tmp_path, type("Down", (Rec,), {"run": lambda s, n, c, f="json": (_ for _ in ()).throw(
        TransportError(f"{n}: connection refused"))})())("L1")
    assert r.status == "failed" and "bootstrap" not in r.message   # negative control: other errors stay as they are


@pytest.mark.parametrize("form", [
    lambda k: k, lambda k: json.dumps(k)[1:-1], lambda k: repr(k)[1:-1], lambda k: k.replace("\n", "\r\n"),
    lambda k: json.dumps(k.replace("\n", "\r\n"))[1:-1],                    # escaped CRLF
    lambda k: k.splitlines()[1], lambda k: str(CommandError(1, "x", 0, {"cmd": "c", "input": k})),
    lambda k: k.splitlines()[2][10:40],                                       # part of a line
    lambda k: k.splitlines()[2][40:] + "\n" + k.splitlines()[3][:30],          # a line wrapped differently
    lambda k: k.splitlines()[-2],                                             # the short last body line
], ids=["raw", "json", "repr", "crlf", "json-crlf", "line", "commanderror", "part", "wrapped", "last"])
def test_redact_catches_every_form_of_the_key(form):
    key = GOOD[1]
    body = [ln for ln in key.splitlines() if not ln.startswith("-----")]
    leaked = f"error near {form(key)} end 1002"
    out = redact(leaked, [key])
    left = "".join(re.findall(r"[A-Za-z0-9+/=]{8,}", out))
    assert not any(ln in out for ln in body) and not any(run in "".join(body) for run in re.findall(
        r"[A-Za-z0-9+/=]{8,}", out)), out
    assert "error near" in out and "end 1002" in out and left == ""


def test_redact_negative_control():   # the old exact-match redact misses these forms
    key = GOOD[1]
    part = key.splitlines()[2][10:40]
    assert f"x {part} y".replace(key, "***") == f"x {part} y"
    assert redact(f"x {part} y", ["tacacs-FAKE-key-1"]) == f"x {part} y"   # non-PEM secrets: exact forms only


# ---------------------------------------------------------------- bootstrap
def test_tls_lines_only_the_profile():
    d = design()
    lines = tls_lines(BASELINES[0].read_text())
    assert lines == ["management security", f"ssl profile {d['eapi_ssl_profile']}",
                     f"certificate {d['eapi_certificate']} key {d['eapi_certificate_key']}",
                     "management api http-commands", f"protocol https ssl profile {d['eapi_ssl_profile']}"]


class Verified:
    def __init__(self, ok):
        self.ok, self.calls = ok, []

    def run(self, node, cmds, fmt="json"):
        self.calls.append(cmds)
        if not self.ok:
            raise TransportError(f"{node}: certificate verify failed")
        return [{}] * len(cmds)


def boot_args(tmp_path):
    intended(tmp_path)
    return type("A", (), dict(intended_dir=str(tmp_path), tls_min_valid_days=DAYS, session_prefix="t",
                              commit_timer="00:05:00"))()


def test_bootstrap_loads_only_the_profile_and_confirms_over_a_verified_call(tmp_path):
    ins, ver, out = Rec(), Verified(True), __import__("io").StringIO()

    def run(node, cmds, fmt="json"):   # the session load returns normally here
        ins.calls.append(cmds)
        return [{"output": ""}, {"output": ""}] if cmds[0] == "dir certificate:" else [{}] * len(cmds)
    ins.run = run
    rc = bootstrap_tls(boot_args(tmp_path), ["L1"], insecure=ins, verified=ver, files={"L1": GOOD}, out=out,
                       token=lambda: "abcd", wait=0, tries=1)
    assert rc == 0 and "delivered" in out.getvalue()
    load = next(c for c in ins.calls if isinstance(c[0], str) and c[0] == "configure session t-tls-abcd" and len(c) > 2)
    assert load[1:-1] == tls_lines(BASELINES[0].read_text())
    assert ["configure session t-tls-abcd", "commit timer 00:05:00"] in ins.calls
    assert ver.calls == [["show version"],
                         ["configure session t-tls-abcd commit", "copy running-config startup-config"]]


def test_bootstrap_not_confirmed_when_eapi_does_not_verify(tmp_path):
    ins, ver, out = Rec(), Verified(False), __import__("io").StringIO()
    ins.run = lambda n, c, f="json": ([{"output": ""}, {"output": ""}] if c[0] == "dir certificate:" else [{}] * len(c))
    rc = bootstrap_tls(boot_args(tmp_path), ["L1"], insecure=ins, verified=ver, files={"L1": GOOD}, out=out,
                       wait=0, tries=2)
    assert rc == 1 and "not confirmed" in out.getvalue() and len(ver.calls) == 2


def test_bootstrap_refuses_a_bad_pair_with_nothing_sent(tmp_path):
    ins, out = Rec(), __import__("io").StringIO()
    rc = bootstrap_tls(boot_args(tmp_path), ["L1"], insecure=ins, verified=Verified(True),
                       files={"L1": (GOOD[0], OTHER[1])}, out=out)
    assert rc == 1 and "does not match" in out.getvalue() and ins.calls == []
    assert OTHER[1].splitlines()[1] not in out.getvalue()


# ---------------------------------------------------------------- vault and lab
def test_tls_plan_reads_every_node_from_the_vault():
    class C:
        def eapi_tls(self, site, device):
            if device == "L2":
                raise VaultError("vault read kv/aaa/S1/L2/eapi_tls: HTTP 404")
            return GOOD
    a = type("A", (), dict(vault_addr="https://v", vault_site="S1"))()
    files, secrets = tls_plan(a, ["L1"], C())
    assert files == {"L1": GOOD} and secrets == {"L1": [GOOD[1]]}
    with pytest.raises(VaultError, match="L2"):
        tls_plan(a, ["L1", "L2"], C())
    assert tls_plan(type("A", (), {})(), ["L1"]) == ({}, {})


def test_lab_helper_gives_each_node_a_usable_pair(tmp_path):
    d = design()
    binds = write_lab(tmp_path, {"DC1-POD01-L1": "172.20.20.11", "DC1-POD01-S1": "172.20.20.21"},
                      d["eapi_certificate"], d["eapi_certificate_key"], 30)
    from cryptography import x509
    ca = x509.load_pem_x509_certificate((tmp_path / "ca.pem").read_bytes())
    for node, ip in (("DC1-POD01-L1", "172.20.20.11"), ("DC1-POD01-S1", "172.20.20.21")):
        cert = (tmp_path / node / "certs" / d["eapi_certificate"]).read_text()
        kf = tmp_path / node / "keys" / d["eapi_certificate_key"]
        assert check_pair(cert, kf.read_text(), names=[ip], min_valid_days=DAYS) == []
        assert check_pair(cert, kf.read_text(), names=[node], min_valid_days=DAYS) == []
        assert x509.load_pem_x509_certificate(cert.encode()).issuer == ca.subject
        assert kf.stat().st_mode & 0o777 == 0o600
        assert tls_delivery_commands(d["eapi_certificate"], d["eapi_certificate_key"], cert, kf.read_text())
        assert binds[node][0].endswith(":/persist/secure/ssl/certs")
        assert binds[node][1].endswith(":/persist/secure/ssl/keys")
    with pytest.raises(ValueError):
        write_lab(tmp_path, {"../x": "172.20.20.1"}, "eapi.crt", "eapi.key", 30)


def test_plan_carries_the_minimum_validity(tmp_path):
    from scripts import ci_day2_plan as P
    base = {"day2_session_prefix": "day2", "day2_commit_timer": "00:05:00", "eapi_protocol": "https",
            "day2_waves": [["role__leaf"]], "day2_max_workers": 8, "day2_eapi_timeout_s": 60, "day2_canary_count": 0,
            "eapi_certificate_min_valid_days": DAYS}
    p = P.plan(base)
    assert p["tls_min_valid_days"] == DAYS
    P.write_plan(p, tmp_path)
    assert f"tls_min_valid_days={DAYS}\n" in (tmp_path / "plan.env").read_text()
    for bad in (None, 0, True):
        with pytest.raises(P.PlanError, match="eapi_certificate_min_valid_days"):
            P.plan({**base, "eapi_certificate_min_valid_days": bad})
    wf = ROOT / ".github" / "workflows" / "day2-deploy.yml"
    if wf.exists():                       # checked only where the Day-2 workflow file is present
        assert '--tls-min-valid-days "$tls_min_valid_days"' in wf.read_text()


def test_vault_run_needs_the_minimum_validity(capsys):
    from lab.day2.nornir_run import main
    base = ["--waves", "w", "--intended-dir", "i", "--session-prefix", "t", "--commit-timer", "00:05:00",
            "--max-workers", "1", "--infrahub-url", "u", "--branch", "main", "--token-env", "T", "--defaults-file",
            "d", "--group-file", "g", "--scheme", "https", "--timeout", "5", "--vault-addr", "https://v",
            "--vault-token-env", "VT", "--vault-mount", "kv", "--vault-prefix", "aaa", "--vault-site", "S1"]
    with pytest.raises(SystemExit):
        main(base)
    assert "--tls-min-valid-days" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(base[:-10] + ["--tls-min-valid-days", "14", "--bootstrap-tls", "L1"])   # bootstrap without vault
    assert "--bootstrap-tls needs --vault-addr" in capsys.readouterr().err


# ---------------------------------------------------------------- Ansible full replace
def test_ansible_refuses_a_switch_without_the_named_files():
    from test_ansible_day2 import _load_filter
    day2_load = _load_filter()
    c, k = names()
    lines = BASELINES[0].read_text().splitlines()
    assert day2_load.day2_tls_missing(lines, listing(c), listing(k)) == []
    assert day2_load.day2_tls_missing(lines, listing("old.crt"), listing(k)) == [f"certificate:{c}"]
    assert day2_load.day2_tls_missing(lines, listing(), "") == [f"certificate:{c}", f"sslkey:{k}"]
    assert day2_load.day2_tls_missing(["hostname x"], "", "") == []
    tasks = yaml.safe_load((ROOT / "ansible/roles/day2_push/tasks/main.yml").read_text())
    order = [t["name"] for t in tasks]
    i_ref = order.index("Refuse when the config names eAPI certificate files the switch does not have")
    assert order.index("Read the eAPI certificate files on the switch before loading anything") < i_ref
    assert i_ref < order.index("Push through a configure session")
    assert "--bootstrap-tls" in tasks[i_ref]["ansible.builtin.assert"]["fail_msg"]
    assert tasks[i_ref - 1]["ansible.builtin.include_tasks"] == "tls_files.yml"
    inc = (ROOT / "ansible/roles/day2_push/tasks/tls_files.yml").read_text()
    assert "day2_tls_missing(day2_tls_dir.stdout[0], day2_tls_dir.stdout[1])" in inc and "no_log: true" in inc


def test_lab_certificates_verify_as_a_strict_tls_client_would(tmp_path):
    """CA: critical CA:TRUE and keyCertSign/cRLSign, SKI. Leaf: AKI = CA SKI, digitalSignature + keyEncipherment,
    serverAuth, IP SAN; and it verifies against the CA with Python's strict X.509 checks and the IP as host name."""
    import ssl
    import subprocess

    from cryptography import x509
    from cryptography.x509.oid import ExtendedKeyUsageOID
    c, k = names()
    write_lab(tmp_path, {"DC1-POD01-S1": "192.0.2.21"}, c, k, 30)
    ca = x509.load_pem_x509_certificate((tmp_path / "ca.pem").read_bytes())
    leaf = x509.load_pem_x509_certificate((tmp_path / "DC1-POD01-S1" / "certs" / c).read_bytes())
    ext = lambda cert, cls: cert.extensions.get_extension_for_class(cls)  # noqa: E731
    assert ext(ca, x509.BasicConstraints).critical and ext(ca, x509.BasicConstraints).value.ca
    assert ext(ca, x509.KeyUsage).critical and ext(ca, x509.KeyUsage).value.key_cert_sign
    assert ext(ca, x509.KeyUsage).value.crl_sign
    aki = ext(leaf, x509.AuthorityKeyIdentifier).value.key_identifier
    assert aki == ext(ca, x509.SubjectKeyIdentifier).value.digest
    ku = ext(leaf, x509.KeyUsage).value
    assert ku.digital_signature and ku.key_encipherment and not ku.key_cert_sign
    assert ExtendedKeyUsageOID.SERVER_AUTH in ext(leaf, x509.ExtendedKeyUsage).value
    import socket
    import threading
    srv = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv.load_cert_chain(tmp_path / "DC1-POD01-S1" / "certs" / c, tmp_path / "DC1-POD01-S1" / "keys" / k)
    ls = socket.create_server(("127.0.0.1", 0))

    def serve():
        for _ in range(2):
            conn, _a = ls.accept()
            try:
                srv.wrap_socket(conn, server_side=True).close()
            except (ssl.SSLError, OSError):
                conn.close()
    threading.Thread(target=serve, daemon=True).start()

    def handshake(host):
        ctx = ssl.create_default_context(cafile=str(tmp_path / "ca.pem"))
        if hasattr(ssl, "VERIFY_X509_STRICT"):
            ctx.verify_flags |= ssl.VERIFY_X509_STRICT
        with socket.create_connection(ls.getsockname(), timeout=5) as raw:
            ctx.wrap_socket(raw, server_hostname=host).close()
    handshake("192.0.2.21")                         # what requests/urllib do with verify=<CA> and the IP in the URL
    with pytest.raises(ssl.SSLCertVerificationError):
        handshake("192.0.2.99")
    ls.close()
    r = subprocess.run(["openssl", "verify", "-x509_strict", "-purpose", "sslserver", "-verify_ip", "192.0.2.21",
                        "-CAfile", str(tmp_path / "ca.pem"), str(tmp_path / "DC1-POD01-S1" / "certs" / c)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    bad = subprocess.run(["openssl", "verify", "-verify_ip", "192.0.2.99", "-CAfile", str(tmp_path / "ca.pem"),
                          str(tmp_path / "DC1-POD01-S1" / "certs" / c)], capture_output=True, text=True)
    assert bad.returncode != 0                     # negative control: wrong address fails


def test_dry_run_reports_a_present_different_certificate_read_only(tmp_path):
    c, k = names()
    t = Rec(have=listing(c, k), served=OTHER[0])
    r = push(tmp_path, t, dry_run=True)("L1")
    assert r.status == "refused" and "not the vault's certificate" in r.message
    assert dict_cmds(t.calls) == [] and not any(x[0].startswith("configure session") for x in t.calls)


def test_vault_key_must_match_the_certificate_on_the_switch(tmp_path):
    c, k = names()
    import lab.day2.nornir_run as nr
    t = Rec(have=listing(c, k), served=GOOD[0])
    orig = nr.check_pair
    nr.check_pair = lambda *a, **kw: []          # a pair that slipped past the vault checks
    try:
        r = push(tmp_path, t, files={"L1": (GOOD[0], OTHER[1])})("L1")
    finally:
        nr.check_pair = orig
    assert r.status == "refused" and "vault key does not match" in r.message and dict_cmds(t.calls) == []


def bootstrap_argv():
    return ["--bootstrap-tls", "L1", "--intended-dir", "i", "--session-prefix", "t", "--commit-timer", "00:05:00",
            "--infrahub-url", "u", "--branch", "main", "--token-env", "T", "--scheme", "https", "--timeout", "5",
            "--vault-addr", "https://v", "--vault-token-env", "VT", "--vault-mount", "kv", "--vault-prefix", "aaa",
            "--vault-site", "S1", "--tls-min-valid-days", "14"]


def test_bootstrap_runs_from_a_host_shell_without_push_only_arguments(monkeypatch, capsys):
    import lab.day2.nornir_run as nr
    seen = {}
    def fake_run(a):
        seen["a"], seen["files"] = a, [Path(a.defaults_file).is_file(), Path(a.group_file).is_file()]
        return 0
    monkeypatch.setattr(nr, "run", fake_run)
    assert nr.main(bootstrap_argv()) == 0
    a = seen["a"]
    assert a.bootstrap_tls == ["L1"] and a.waves is None
    assert seen["files"] == [True, True]                                        # empty files made for the inventory
    assert not Path(a.defaults_file).parent.exists()                            # and removed after the run
    monkeypatch.setattr(nr, "run", lambda a: seen.update(a=a) or (_ for _ in ()).throw(RuntimeError("x")))
    assert nr.main(bootstrap_argv()) == 2 and not Path(seen["a"].defaults_file).parent.exists()   # also on error
    assert "python3 -m lab.day2.nornir_run --bootstrap-tls" in nr.__doc__
    push = [x for x in bootstrap_argv() if x not in ("--bootstrap-tls", "L1")]
    with pytest.raises(SystemExit):
        nr.main(push)                                               # a push still needs its own arguments
    assert "a push needs --waves --max-workers --defaults-file --group-file" in capsys.readouterr().err


def test_bootstrap_does_not_need_a_waves_file(monkeypatch, tmp_path):
    import lab.day2.nornir_run as nr
    called = {}
    monkeypatch.setattr(nr, "plugin_options", lambda **k: {})
    monkeypatch.setattr(nr, "tls_plan", lambda a, hosts, vault: ({}, {}))
    monkeypatch.setattr(nr, "bootstrap_tls", lambda a, hosts, **k: called.setdefault("hosts", hosts) and 0)
    a = type("A", (), dict(bootstrap_tls=["L1"], waves=None, infrahub_url="u", branch="b", token_env="T",
                           defaults_file="d", group_file="g", timeout=5, scheme="https"))()
    inv = type("I", (), {"hosts": {"L1": "192.0.2.1"}})()
    monkeypatch.setenv("EOS_USERNAME", "u")
    monkeypatch.setenv("EOS_PASSWORD", "p")
    assert nr.run(a, loader=lambda o: inv, transport=object()) == 0 and called["hosts"] == ["L1"]


def test_job_log_shows_the_whole_message(monkeypatch, tmp_path):
    import io

    import lab.day2.nornir_run as nr
    from lab.day2.push import PushResult
    msg = nr._tls_refusal("DC1-POD01-L1", "eAPI certificate copy failed, nothing loaded: [SSL: "
                          "CERTIFICATE_VERIFY_FAILED] certificate verify failed")
    assert len(msg) > 100 and msg.endswith("--bootstrap-tls DC1-POD01-L1")
    (tmp_path / "w.yml").write_text("waves: [[all]]\n")
    monkeypatch.setattr(nr, "plugin_options", lambda **k: {})
    monkeypatch.setattr(nr, "expand_waves", lambda w, inv: [["DC1-POD01-L1"]])
    monkeypatch.setattr(nr, "run_waves", lambda waves, f, n: type("R", (), {
        "results": {"DC1-POD01-L1": PushResult("DC1-POD01-L1", "refused", message=msg)},
        "node_status": {"DC1-POD01-L1": "refused"}})())
    a = type("A", (), dict(infrahub_url="u", branch="b", token_env="T", defaults_file="d", group_file="g",
                           waves=str(tmp_path / "w.yml"), intended_dir=str(tmp_path), session_prefix="t",
                           commit_timer="00:05:00", dry_run=True, max_workers=1))()
    out = io.StringIO()
    assert nr.run(a, loader=lambda o: object(), transport=object(), out=out) == 1
    assert msg in out.getvalue()


def test_bootstrap_refuses_dry_run(monkeypatch, capsys):
    import lab.day2.nornir_run as nr
    monkeypatch.setattr(nr, "run", lambda a: (_ for _ in ()).throw(AssertionError("ran")))
    with pytest.raises(SystemExit):
        nr.main(bootstrap_argv() + ["--dry-run"])
    assert "--bootstrap-tls cannot be combined with --dry-run" in capsys.readouterr().err
