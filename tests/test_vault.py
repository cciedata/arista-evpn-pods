"""Offline tests for lab/day2/vault.py and its hook in lab/day2/nornir_run.py (fake OpenBao on loopback)."""
from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from lab.day2.nornir_run import make_push_one, redact, run, vault_plan
from lab.day2.vault import MARKER, MarkerError, VaultClient, VaultError, has_marker, substitute

TOKEN = "tok-FAKE-0123456789"
KEY = "tacacs-FAKE-key-1"
HASH = "$6$saltsalt$" + "A" * 86
SECRETS = {
    "/v1/kv/data/aaa/S1/tacacs": {"key": KEY},
    "/v1/kv/data/aaa/S1/L1/breakglass": {"username": "bg", "sha512": HASH},
    "/v1/kv/data/aaa/S1/L2/breakglass": {"username": "bg", "sha512": "plaintext-password"},
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/v1/kv/data/aaa/S1/redir":
            self.send_response(302)
            self.send_header("Location", "/v1/kv/data/aaa/S1/tacacs")
            self.end_headers()
            return
        if self.headers.get("X-Vault-Token") != TOKEN:
            code, body = 403, {"errors": ["permission denied " + KEY]}
        elif self.path in SECRETS:
            code, body = 200, {"data": {"data": SECRETS[self.path], "metadata": {}}}
        else:
            code, body = 404, {"errors": []}
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture(scope="module")
def addr():
    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def client(addr, token=TOKEN):
    return VaultClient(addr, "VT", "kv", "aaa", verify_tls=False, timeout=5.0, environ={"VT": token})


def test_aaa_lines(addr):
    assert client(addr).aaa_lines("S1", "L1") == [
        f"tacacs-server key 0 {KEY}", f"username bg privilege 15 role network-admin secret sha512 {HASH}"]


def test_plaintext_password_refused_as_hash(addr):  # negative control: only a sha512 hash is accepted
    with pytest.raises(VaultError, match="malformed") as e:
        client(addr).aaa_lines("S1", "L2")
    assert "plaintext-password" not in str(e.value)


def test_missing_secret_and_bad_names(addr):
    with pytest.raises(VaultError, match="HTTP 404"):
        client(addr).aaa_lines("S1", "L9")
    with pytest.raises(VaultError, match="bad device"):
        client(addr).aaa_lines("S1", "../x")


def test_secret_never_in_exception_log_or_repr(addr, caplog):  # negative control: server echoes the key in its 403 body
    caplog.set_level(logging.DEBUG)
    c = client(addr, token="wrong-token-FAKE")
    with pytest.raises(VaultError) as e:
        c.aaa_lines("S1", "L1")
    seen = str(e.value) + repr(e.value) + repr(c) + caplog.text + repr(e.value.__cause__)
    assert KEY not in seen and "wrong-token-FAKE" not in seen and TOKEN not in seen
    assert "HTTP 403" in str(e.value)


def test_redirect_refused(addr):
    with pytest.raises(VaultError, match="redirect"):
        client(addr).read("S1/redir")


def test_token_env_missing_or_bad():
    with pytest.raises(VaultError, match="VT"):
        VaultClient("https://x", "VT", "kv", "aaa", timeout=1.0, environ={})
    with pytest.raises(VaultError, match="vault address"):
        VaultClient("ftp://x", "VT", "kv", "aaa", timeout=1.0, environ={"VT": "t"})


def test_no_proxy_used(addr, monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    assert client(addr).read("S1/tacacs") == {"key": KEY}


# marker substitution
CFG = f"hostname x\n!\n{MARKER}\n!\nend\n"


def test_substitute_one():
    assert substitute(CFG, ["a b", "c"]) == "hostname x\n!\na b\nc\n!\nend\n"
    assert not has_marker(substitute(CFG, ["a"]))


@pytest.mark.parametrize("cfg", ["hostname x\n", f"{MARKER}\n!\n{MARKER}\n"])
def test_substitute_zero_or_two_refused(cfg):  # negative controls
    with pytest.raises(MarkerError, match="exactly 1"):
        substitute(cfg, ["a"])


@pytest.mark.parametrize("lines", [[], ["a\nb"], [f"x {MARKER}"]])
def test_substitute_bad_lines(lines):
    with pytest.raises(MarkerError):
        substitute(CFG, lines)


def test_substitute_marker_not_alone():
    with pytest.raises(MarkerError, match="alone"):
        substitute(f"x {MARKER}\n", ["a"])


# `show maintenance | json` of an active cEOS 4.36.2F switch (raw, tests/fixtures/ceos-4.36.2F-maintenance-boot.txt
# [active]): no units; the Day-2 push guard reads it before loading
MAINT_ACTIVE = {"units": {}, "interfaces": {}, "vrfs": {}, "warnings": ["Maintenance Mode is disabled."]}


# call site in the runner
class Boom:
    def run(self, *a, **k):
        raise AssertionError("a session was opened")

    eos_text = run


def intended(tmp_path: Path) -> Path:
    (tmp_path / "L1.cfg").write_text(f"hostname L1\nmanagement api http-commands\n   no shutdown\n{MARKER}\n")
    return tmp_path


def test_marker_left_is_refused_before_any_session(tmp_path):
    p = make_push_one(Boom(), intended(tmp_path), session_prefix="t", commit_timer="00:05:00", dry_run=False)
    r = p("L1")
    assert r.status == "refused" and "marker" in r.message


def test_hook_failure_refused_and_hook_leftover_marker_refused(tmp_path):
    d = intended(tmp_path)

    def fail(node, text):
        raise VaultError("vault read kv/aaa/S1/tacacs: HTTP 403")
    r = make_push_one(Boom(), d, session_prefix="t", commit_timer="00:05:00", dry_run=False, substitute=fail)("L1")
    assert r.status == "refused" and "HTTP 403" in r.message
    r = make_push_one(Boom(), d, session_prefix="t", commit_timer="00:05:00", dry_run=False,
                      substitute=lambda n, t: t)("L1")
    assert r.status == "refused" and "marker" in r.message


def test_hook_substitutes_before_push(tmp_path, addr):
    seen = {}

    class Rec(Boom):
        def run(self, node, cmds, fmt="json"):
            if cmds[0].startswith("configure session"):
                seen["cmds"] = cmds
                raise RuntimeError("stop")  # not a TransportError: push_config reached the load with the new text
            return [MAINT_ACTIVE] if cmds == ["show maintenance"] else [{"sessions": {}}]

    a = type("A", (), dict(vault_addr=addr, vault_token_env="VT", vault_mount="kv", vault_prefix="aaa",
                           vault_site="S1", vault_insecure=True, timeout=5.0))()
    hook, secrets = vault_plan(a, ["L1"], client(addr))
    p = make_push_one(Rec(), intended(tmp_path), session_prefix="t", commit_timer="00:05:00", dry_run=False,
                      substitute=hook, secrets=secrets)
    with pytest.raises(RuntimeError):
        p("L1")
    assert MARKER not in " ".join(seen["cmds"]) and f"tacacs-server key 0 {KEY}" in seen["cmds"]


def test_no_vault_args_no_hook():
    assert vault_plan(type("A", (), {})(), ["L1"]) == (None, {})


def test_http_vault_needs_insecure_flag():  # negative control: switch --insecure must not relax vault TLS
    with pytest.raises(VaultError, match="insecure"):
        VaultClient("http://127.0.0.1:1", "VT", "kv", "aaa", timeout=1.0, environ={"VT": "t"})
    VaultClient("https://x", "VT", "kv", "aaa", timeout=1.0, environ={"VT": "t"})  # https verifies by default


@pytest.mark.parametrize("bad", ["abc|def-ghij", 'abc"defghij', "abc defghij", "abc\ndefghij", "short1"])
def test_key_charset_refused(addr, bad, monkeypatch):  # negative control
    monkeypatch.setitem(SECRETS["/v1/kv/data/aaa/S1/tacacs"], "key", bad)
    with pytest.raises(VaultError, match="malformed") as e:
        client(addr).aaa_lines("S1", "L1")
    assert bad not in str(e.value)


def test_failing_load_never_prints_secret(tmp_path, addr):  # negative control for the CommandError leak
    from lab.eos_transport import CommandError

    class Reject(Boom):
        def run(self, node, cmds, fmt="json"):
            if cmds[0].startswith("configure session"):
                raise CommandError(1000, f"% Invalid input: tacacs-server key 0 {KEY} and {HASH}", 1, cmds[-1])
            return [MAINT_ACTIVE] if cmds == ["show maintenance"] else [{"sessions": {}}]

    a = type("A", (), dict(vault_addr=addr, vault_token_env="VT", vault_mount="kv", vault_prefix="aaa",
                           vault_site="S1", vault_insecure=True, timeout=5.0))()
    hook, secrets = vault_plan(a, ["L1"], client(addr))
    r = make_push_one(Reject(), intended(tmp_path), session_prefix="t", commit_timer="00:05:00", dry_run=False,
                      substitute=hook, secrets=secrets)("L1")
    assert r.status == "failed" and KEY not in r.message + r.diff and HASH not in r.message + r.diff
    assert "***" in r.message
    assert KEY in str(CommandError(1, KEY))  # the control: without redaction the key is there


def test_redact():
    assert redact("a SECRETX b", ["SECRETX", ""]) == "a *** b"


def _args(tmp_path, addr, **kw):
    from argparse import Namespace
    (tmp_path / "w.yml").write_text("waves:\n  - [g1]\n  - [g2]\n")
    (tmp_path / "d.yml").write_text("--- {}\n")
    d = tmp_path / "intended"
    d.mkdir()
    for n in ("L1", "L2"):
        (d / f"{n}.cfg").write_text(f"hostname {n}\nmanagement api http-commands\n{MARKER}\n")
    base = dict(waves=str(tmp_path / "w.yml"), intended_dir=str(d), session_prefix="t", commit_timer="00:05:00",
                max_workers=1, dry_run=True, infrahub_url="x", branch="main", token_env="T",
                defaults_file=str(tmp_path / "d.yml"), group_file=str(tmp_path / "d.yml"), scheme="https",
                timeout=5.0, insecure=False, vault_addr=addr, vault_token_env="VT", vault_mount="kv",
                vault_prefix="aaa", vault_site="S1", vault_insecure=True)
    return Namespace(**{**base, **kw})


class Inv:
    hosts = {"L1": "a", "L2": "b"}




def test_vault_failure_aborts_before_wave_one(tmp_path, addr, monkeypatch):  # L2 has no secret in the fake vault
    monkeypatch.setenv("T", "x")
    import lab.day2.nornir_run as nr
    monkeypatch.setattr(nr, "expand_waves", lambda w, inv: [["L1"], ["L2"]])
    calls = []
    monkeypatch.setattr(nr, "run_waves", lambda *a, **k: calls.append(1))
    tr = Boom()
    with pytest.raises(VaultError, match="L2"):
        run(_args(tmp_path, addr), loader=lambda o: Inv, transport=tr, out=__import__("io").StringIO(),
            vault=client(addr))
    assert calls == []


def test_raw_dir_refused_with_vault_hook(tmp_path, addr, monkeypatch):  # negative control: no raw_dir, no refusal
    monkeypatch.setenv("T", "x")
    import lab.day2.nornir_run as nr
    monkeypatch.setattr(nr, "expand_waves", lambda w, inv: [["L1"]])
    monkeypatch.setattr(nr, "run_waves", lambda *a, **k: (_ for _ in ()).throw(AssertionError("ran")))

    class Raw(Boom):
        raw_dir = tmp_path
    with pytest.raises(VaultError, match="raw_dir"):
        run(_args(tmp_path, addr), loader=lambda o: Inv, transport=Raw(), vault=client(addr))
