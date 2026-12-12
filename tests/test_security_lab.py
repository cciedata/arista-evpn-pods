"""Offline tests for lab/security/render.py and scripts/openbao_bootstrap.py."""
from __future__ import annotations

import copy
import importlib.util
import json
import stat
from pathlib import Path

import pytest

from lab.security.render import RenderError, main, render

FIX = Path(__file__).parent / "fixtures" / "security"
TAC = json.loads((FIX / "tacacs.json").read_text())
BAO = json.loads((FIX / "openbao.json").read_text())

spec = importlib.util.spec_from_file_location(
    "bootstrap", Path(__file__).parent.parent / "scripts" / "openbao_bootstrap.py")
bs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bs)


def test_tacacs_render():
    out = render("tacacs", TAC)
    assert "listen { port = 49 }" in out
    assert "key = __SECRET_lab_switch_key__" in out and "address = 192.0.2.0/24" in out
    assert "device lab-switches" in out and "host " not in out.replace("hostname", "")
    assert "authentication log = authclog" in out and "\n    group netadmin\n" in out
    assert "set priv-lvl = 15" in out and "set priv-lvl = 1\n" in out
    ro = out[out.index("profile netoperator"):out.index("user alice")]
    assert "deny" in ro and "(show|ping|traceroute)" in ro  # read-only does not permit every command
    assert "profile netadmin" in out and "profile netoperator" in out
    assert "accounting log = acctlog" in out and "member = netoperator" in out


def test_openbao_render():
    out = render("openbao", BAO)
    assert 'storage "raft"' in out and 'path    = "/openbao/data"' in out and 'node_id = "lab1"' in out
    assert "tls_disable = true" in out and 'cluster_addr = "http://192.0.2.5:8201"' in out
    assert "disable_mlock" not in out and 'storage "file"' not in out
    assert 'api_addr     = "http://192.0.2.5:8200"' in out


def test_openbao_tls_needs_files():
    bad = {**BAO, "tls_disable": False}
    with pytest.raises(RenderError, match="tls_cert_file"):
        render("openbao", bad)
    good = {**bad, "tls_cert_file": "/c/cert.pem", "tls_key_file": "/c/key.pem"}
    assert 'tls_cert_file = "/c/cert.pem"' in render("openbao", good)


@pytest.mark.parametrize("kind,base,key", [("tacacs", TAC, "listen_port"), ("tacacs", TAC, "roles"),
                                           ("tacacs", TAC, "users"), ("openbao", BAO, "storage_path"),
                                           ("openbao", BAO, "api_addr"), ("openbao", BAO, "cluster_addr"),
                                           ("openbao", BAO, "node_id"), ("openbao", BAO, "image"),
                                           ("tacacs", TAC, "image")])
def test_missing_value_fails(kind, base, key):  # negative control: strict render
    d = copy.deepcopy(base)
    del d[key]
    with pytest.raises(RenderError, match="missing"):
        render(kind, d)


def test_nested_missing_empty_and_unknown_fail():
    d = copy.deepcopy(TAC)
    del d["clients"][0]["key_ref"]
    with pytest.raises(RenderError, match="key_ref"):
        render("tacacs", d)
    d = copy.deepcopy(TAC)
    d["users"][0]["password_ref"] = ""
    with pytest.raises(RenderError, match="bad or empty"):
        render("tacacs", d)
    with pytest.raises(RenderError, match="unknown"):
        render("tacacs", {**TAC, "extra": 1})
    d = copy.deepcopy(TAC)
    d["roles"]["readonly"] = d["roles"]["admin"]
    with pytest.raises(RenderError, match="differ"):
        render("tacacs", d)
    d = copy.deepcopy(TAC)
    d["clients"][0]["address"] = "1.2.3.4\n}"
    with pytest.raises(RenderError):
        render("tacacs", d)


def test_cli(tmp_path):
    out = tmp_path / "t.cfg"
    assert main(["tacacs", "--input", str(FIX / "tacacs.json"), "--output", str(out)]) == 0
    assert "id = spawnd" in out.read_text()
    (tmp_path / "bad.json").write_text("{}")
    assert main(["tacacs", "--input", str(tmp_path / "bad.json"), "--output", str(tmp_path / "x")]) == 2
    assert not (tmp_path / "x").exists()


# bootstrap
class Rec:
    def __init__(self, replies=None):
        self.calls, self.replies = [], list(replies or [])

    def __call__(self, addr, method, path, body=None, token=None, timeout=30.0):
        self.calls.append((method, path, body, token))
        return self.replies.pop(0) if self.replies else {}


def test_init_writes_0600_and_refuses_overwrite(tmp_path):
    r = Rec([{"keys": ["k1", "k2"], "root_token": "rt"}])
    f = tmp_path / "init.json"
    bs.do_init("http://x", 2, 2, f, r)
    assert stat.S_IMODE(f.stat().st_mode) == 0o600 and json.loads(f.read_text())["root_token"] == "rt"
    r2 = Rec()
    with pytest.raises(bs.BootstrapError, match="init not run"):  # file exists: stop before init
        bs.do_init("http://x", 2, 2, f, r2)
    assert r2.calls == [] and json.loads(f.read_text())["root_token"] == "rt"
    with pytest.raises(bs.BootstrapError, match="init not run"):  # unwritable path
        bs.do_init("http://x", 2, 2, tmp_path / "nodir" / "i.json", r2)
    assert r2.calls == []
    g = tmp_path / "fail.json"
    with pytest.raises(bs.BootstrapError):  # init fails: no empty file left behind
        bs.do_init("http://x", 2, 2, g, lambda *a, **k: (_ for _ in ()).throw(bs.BootstrapError("HTTP 500")))
    assert not g.exists()
    with pytest.raises(bs.BootstrapError):
        bs.do_init("http://x", 3, 5, tmp_path / "n.json", r)


def test_unseal_stops_when_unsealed(tmp_path):
    f = tmp_path / "i.json"
    f.write_text(json.dumps({"keys": ["a", "b", "c"], "root_token": "t"}))
    r = Rec([{"sealed": True}, {"sealed": False}])
    assert bs.do_unseal("http://x", f, r) is True and len(r.calls) == 2
    assert bs.do_unseal("http://x", f, Rec([{"sealed": True}] * 3)) is False


def test_mount_and_put(tmp_path):
    r = Rec()
    bs.do_mount("http://x", "tok", "kv", r)
    assert r.calls[0] == ("POST", "/v1/sys/mounts/kv", {"type": "kv", "options": {"version": "2"}}, "tok")
    s = tmp_path / "key.txt"
    s.write_text("S3cret-FAKE\n")
    bs.do_put("http://x", "tok", "kv", "aaa/S1/tacacs", {"key": s}, r)
    assert r.calls[1] == ("POST", "/v1/kv/data/aaa/S1/tacacs", {"data": {"key": "S3cret-FAKE"}}, "tok")


def test_put_rejects_bad_names_and_empty_file(tmp_path):
    s = tmp_path / "e.txt"
    s.write_text("\n")
    with pytest.raises(bs.BootstrapError, match="empty"):
        bs.do_put("http://x", "t", "kv", "a/b", {"key": s}, Rec())
    s.write_text("v")
    with pytest.raises(bs.BootstrapError, match="bad path"):
        bs.do_put("http://x", "t", "kv", "../b", {"key": s}, Rec())


def test_cli_secret_not_printed(tmp_path, monkeypatch, capsys):
    s = tmp_path / "k.txt"
    s.write_text("S3cret-FAKE")
    monkeypatch.setattr(bs, "call", lambda *a, **k: (_ for _ in ()).throw(bs.BootstrapError("POST /x: HTTP 500")))
    monkeypatch.setenv("T", "tok")
    argv = ["put", "--addr", "http://x", "--token-env", "T", "--mount", "kv", "--path", "a", "--field", f"key={s}"]
    rc = bs.main(argv)
    cap = capsys.readouterr()
    assert rc == 2 and "S3cret-FAKE" not in cap.out + cap.err


@pytest.mark.parametrize("image", ["openbao/openbao:latest", "openbao/openbao", "x@sha256:abc", ""])
def test_image_must_be_digest_pinned(image):  # negative control: no tags
    with pytest.raises(RenderError, match="image"):
        render("openbao", {**BAO, "image": image})


def test_old_disable_mlock_rejected():
    with pytest.raises(RenderError, match="unknown"):
        render("openbao", {**BAO, "disable_mlock": True})


def test_print_image(tmp_path, capsys):
    assert main(["openbao", "--input", str(FIX / "openbao.json"), "--output", str(tmp_path / "c.hcl"),
                 "--print-image"]) == 0
    assert capsys.readouterr().out.strip() == BAO["image"]
