"""Offline tests for lab/eos_transport.py against a local fake eAPI server (plain HTTP, no real network)."""
from __future__ import annotations

import base64
import importlib.util
import json
import socket
import ssl
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures" / "eapi"

_spec = importlib.util.spec_from_file_location("eos_transport", ROOT / "lab" / "eos_transport.py")
et = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(et)

USER, PASSWORD = "testuser", "testpass"


def fixture(name: str):
    return json.loads((FIX / name).read_text())


class FakeEapi:
    """Serves recorded replies. Commands: show version, show bgp evpn summary, show bfd peers (text),
    'show bogus' -> JSON-RPC error, 'show garbage' -> non-JSON, 'show slow' -> sleeps, 'show badid' -> wrong id."""

    def __init__(self):
        self.requests: list[dict] = []
        self.paths: list[str] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                want = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
                if self.headers.get("Authorization") != want:
                    self.send_response(401)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                outer.requests.append(body)
                outer.paths.append(self.path)
                cmds = body["params"]["cmds"][1:]
                fmt = body["params"]["format"]
                reply, raw = None, None
                results = [{}]
                for c in cmds:
                    if c == "show bogus":
                        reply = fixture("error_invalid_command.json")
                        reply["id"] = body["id"]
                    elif c == "show garbage":
                        raw = b"<html>not json</html>"
                    elif c == "show slow":
                        time.sleep(1.0)
                        results.append({})
                    elif c == "show version":
                        results.append(fixture("show_version.json") if fmt == "json" else {"output": "Arista cEOSLab"})
                    elif c == "show bgp evpn summary":
                        results.append(fixture("show_bgp_evpn_summary.json"))
                    elif c == "show bfd peers":
                        results.append(fixture("show_bfd_peers.text.json"))
                    else:
                        results.append({})
                if raw is None:
                    rid = "wrong" if "show badid" in cmds else body["id"]
                    reply = reply or {"jsonrpc": "2.0", "id": rid, "result": results}
                    raw = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.addr = f"127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake():
    f = FakeEapi()
    yield f
    f.close()


def make(fake, **kw):
    kw.setdefault("timeout", 5.0)
    return et.EapiTransport({"LEAF1": fake.addr, "LEAF2": fake.addr}, USER, PASSWORD, scheme="http", **kw)


def test_request_body_and_json_unwrap(fake):
    out = make(fake).eos_json("LEAF1", "show version | json")
    assert out == fixture("show_version.json")
    req = fake.requests[0]
    assert req["jsonrpc"] == "2.0" and req["method"] == "runCmds" and req["id"]
    assert req["params"] == {"version": 1, "cmds": ["enable", "show version"], "format": "json"}
    assert fake.paths == ["/command-api"]


def test_run_drops_enable_result_and_keeps_order(fake):
    res = make(fake).run("LEAF1", ["show version", "show bgp evpn summary | json"])
    assert len(res) == 2
    assert res[0]["modelName"] == "cEOSLab"
    assert "vrfs" in res[1]
    assert fake.requests[0]["params"]["cmds"] == ["enable", "show version", "show bgp evpn summary"]


def test_text_format(fake):
    rc, text = make(fake).eos_text("LEAF1", "show bfd peers")
    assert rc == 0 and "DstAddr" in text and "Ethernet49/1" in text
    assert fake.requests[0]["params"]["format"] == "text"
    assert make(fake).run("LEAF1", ["show version"], fmt="text") == [{"output": "Arista cEOSLab"}]


def test_raw_saving(fake, tmp_path):
    tr = make(fake, raw_dir=tmp_path)
    tr.eos_json("LEAF1", "show version")
    tr.eos_text("LEAF1", "show bfd peers")
    assert json.loads((tmp_path / "LEAF1" / "show_version.json").read_text()) == fixture("show_version.json")
    assert "DstAddr" in (tmp_path / "LEAF1" / "show_bfd_peers.txt").read_text()
    calls = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text().splitlines()]
    assert [c["node"] for c in calls] == ["LEAF1", "LEAF1"]
    assert calls[0]["cmds"] == ["show version"] and calls[0]["status"] == 200 and calls[0]["seconds"] >= 0
    assert calls[0]["files"] == ["LEAF1/show_version.json"] and calls[0]["error"] is None


def test_raw_saving_records_failures(fake, tmp_path):
    with pytest.raises(et.CommandError):
        make(fake, raw_dir=tmp_path).eos_json("LEAF1", "show bogus")
    call = json.loads((tmp_path / "calls.jsonl").read_text().splitlines()[0])
    assert call["error"].startswith("CommandError") and call["status"] == 200


def test_concurrent_targets_in_thread_pool(fake, tmp_path):
    tr = make(fake, raw_dir=tmp_path)
    jobs = [("LEAF1" if i % 2 else "LEAF2", "show version") for i in range(40)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda j: tr.eos_json(*j), jobs))
    assert all(r == fixture("show_version.json") for r in results)
    ids = [r["id"] for r in fake.requests]
    assert len(ids) == 40 and len(set(ids)) == 40
    lines = (tmp_path / "calls.jsonl").read_text().splitlines()
    assert len(lines) == 40 and all(json.loads(x)["node"] in ("LEAF1", "LEAF2") for x in lines)


def test_error_auth_401(fake):
    tr = et.EapiTransport({"LEAF1": fake.addr}, USER, "wrong", scheme="http", timeout=5)
    with pytest.raises(et.AuthError):
        tr.eos_json("LEAF1", "show version")


def test_error_jsonrpc_error_has_code_message_index(fake):
    with pytest.raises(et.CommandError) as ei:
        make(fake).run("LEAF1", ["show version", "show bogus"])
    e = ei.value
    assert e.code == 1002 and "invalid command" in e.message
    assert e.index == 1 and e.command == "show bogus"


def test_error_timeout(fake):
    with pytest.raises(et.TransportTimeout):
        make(fake, timeout=0.2).eos_json("LEAF1", "show slow")


def test_error_garbage_reply(fake):
    with pytest.raises(et.ProtocolError):
        make(fake).eos_json("LEAF1", "show garbage")


def test_error_malformed_reply_id_mismatch(fake):
    with pytest.raises(et.ProtocolError):
        make(fake).eos_json("LEAF1", "show badid")


def test_error_unknown_node(fake):
    with pytest.raises(et.UnknownNodeError):
        make(fake).eos_json("NOPE", "show version")
    assert fake.requests == []


def test_error_connection_refused():
    tr = et.EapiTransport({"LEAF1": "127.0.0.1:1"}, USER, PASSWORD, scheme="http", timeout=2)
    with pytest.raises(et.TransportError):
        tr.eos_json("LEAF1", "show version")


def test_error_types_share_base():
    for cls in (et.AuthError, et.CommandError, et.TransportTimeout, et.ProtocolError, et.UnknownNodeError):
        assert issubclass(cls, et.TransportError)


def test_verify_tls_flag_builds_context():
    off = et.EapiTransport({}, "u", "p", verify_tls=False)
    assert off._ctx.verify_mode == ssl.CERT_NONE and not off._ctx.check_hostname
    assert et.EapiTransport({}, "u", "p", verify_tls=True)._ctx.verify_mode == ssl.CERT_REQUIRED
    ctx = ssl.create_default_context()
    assert et.EapiTransport({}, "u", "p", verify_tls=ctx)._ctx is ctx


def test_cli_prints_json(fake, monkeypatch, capsys):
    monkeypatch.setenv("EOS_USERNAME", USER)
    monkeypatch.setenv("EOS_PASSWORD", PASSWORD)
    rc = et.main(["--target", f"LEAF1={fake.addr}", "--target", f"LEAF2={fake.addr}", "--cmd", "show version",
                  "--scheme", "http"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["LEAF1"][0]["version"] == "4.36.2F" and set(out) == {"LEAF1", "LEAF2"}


def test_cli_credentials_file_and_error_exit(fake, tmp_path, capsys):
    cred = tmp_path / "cred.json"
    cred.write_text(json.dumps({"username": USER, "password": "bad"}))
    rc = et.main(["--target", f"LEAF1={fake.addr}", "--cmd", "show version", "--scheme", "http",
                  "--credentials-file", str(cred)])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and out["LEAF1"]["error"] == "AuthError"


def test_cli_requires_credentials(monkeypatch):
    monkeypatch.delenv("EOS_USERNAME", raising=False)
    monkeypatch.delenv("EOS_PASSWORD", raising=False)
    with pytest.raises(SystemExit):
        et.main(["--target", "A=127.0.0.1:1", "--cmd", "show version"])


# ------------------------------------------------------------------ docker exec transport (subprocess faked)
class FakeRun:
    def __init__(self, rc=0, out="", err="", exc=None):
        self.rc, self.out, self.err, self.exc, self.calls = rc, out, err, exc, []

    def __call__(self, argv, capture_output, text, timeout):
        self.calls.append((argv, timeout))
        if self.exc:
            raise self.exc
        return subprocess.CompletedProcess(argv, self.rc, self.out, self.err)


def test_docker_eos_json_and_text(monkeypatch, tmp_path):
    fr = FakeRun(out='{"a": 1}')
    monkeypatch.setattr(et.subprocess, "run", fr)
    tr = et.DockerExecTransport("clab-x-", raw_dir=tmp_path)
    assert tr.eos_json("L1", "show mlag") == {"a": 1}
    assert fr.calls[0][0] == ["docker", "exec", "clab-x-L1", "Cli", "-p", "15", "-c", "show mlag | json"]
    assert tr.eos_text("L1", "show mlag") == (0, '{"a": 1}')
    assert (tmp_path / "L1" / "show_mlag.json").exists() and (tmp_path / "L1" / "show_mlag.txt").exists()
    call = json.loads((tmp_path / "calls.jsonl").read_text().splitlines()[0])
    assert call["node"] == "L1" and call["rc"] == 0 and call["file"] == "L1/show_mlag.json"


def test_docker_failures_return_none_or_rc(monkeypatch):
    monkeypatch.setattr(et.subprocess, "run", FakeRun(rc=1, out="x", err="boom"))
    tr = et.DockerExecTransport("p-")
    assert tr.eos_json("L1", "show mlag") is None
    assert tr.eos_text("L1", "show mlag") == (1, "xboom")
    monkeypatch.setattr(et.subprocess, "run", FakeRun(exc=subprocess.TimeoutExpired("docker", 1)))
    assert tr.exec("L1", ["Cli"])[0] == 124
    monkeypatch.setattr(et.subprocess, "run", FakeRun(exc=FileNotFoundError("docker")))
    assert tr.exec("L1", ["Cli"])[0] == 127


def test_docker_frr_and_ping(monkeypatch):
    fr = FakeRun(out="3 packets transmitted, 2 received")
    monkeypatch.setattr(et.subprocess, "run", fr)
    tr = et.DockerExecTransport("p-")
    assert tr.ping("H1", "10.0.0.1") == (3, 2)
    assert fr.calls[0][0][-6:] == ["ping", "-c", "3", "-w", "5", "10.0.0.1"] and fr.calls[0][1] == 15
    fr.out = '{"b": 2}'
    assert tr.frr_json("F1", "show bgp summary") == {"b": 2}
    assert fr.calls[1][0][-3:] == ["vtysh", "-c", "show bgp summary json"]
    assert tr.frr_text("F1", "show bgp summary")[0] == 0


def test_docker_prefix_has_no_default():
    with pytest.raises(TypeError):
        et.DockerExecTransport()


# ------------------------------------------------------------------ hostile servers (raw sockets)
class RawServer:
    """TCP server that hands each connection to fn(conn); records the request head it received."""

    def __init__(self, fn):
        self.fn, self.heads = fn, []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.addr = f"127.0.0.1:{self.sock.getsockname()[1]}"
        self.stop = False
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while not self.stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn):
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                data += chunk
            head, _, rest = data.partition(b"\r\n\r\n")
            n = int([ln.split(b":")[1] for ln in head.split(b"\r\n") if ln.lower().startswith(b"content-length")][0])
            while len(rest) < n:
                rest += conn.recv(4096)
            self.heads.append(head)
            self.fn(conn)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self.stop = True
        self.sock.close()


@pytest.fixture
def raw_server():
    made = []

    def mk(fn):
        s = RawServer(fn)
        made.append(s)
        return s
    yield mk
    for s in made:
        s.close()


def tr_for(addr, **kw):
    kw.setdefault("timeout", 3.0)
    return et.EapiTransport({"N1": addr}, USER, PASSWORD, scheme="http", **kw)


def test_error_bad_status_line_is_protocol_error(raw_server):
    s = raw_server(lambda c: c.sendall(b"GARBAGE\r\n\r\n"))
    with pytest.raises(et.ProtocolError):
        tr_for(s.addr).eos_json("N1", "show version")


def test_error_truncated_body_is_transport_error(raw_server):
    s = raw_server(lambda c: c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{\"a\""))
    with pytest.raises(et.TransportError):
        tr_for(s.addr).eos_json("N1", "show version")


def test_error_http_error_body_read_failure(raw_server):
    s = raw_server(lambda c: c.sendall(b"HTTP/1.1 500 Oops\r\nContent-Length: 100\r\n\r\npartial"))
    with pytest.raises(et.TransportError):
        tr_for(s.addr).eos_json("N1", "show version")


def test_error_http_error_body_read_timeout(raw_server):
    def fn(c):
        c.sendall(b"HTTP/1.1 500 Oops\r\nContent-Length: 100\r\n\r\npartial")
        time.sleep(2)
    s = raw_server(fn)
    with pytest.raises(et.TransportTimeout):
        tr_for(s.addr, timeout=0.5).eos_json("N1", "show version")


def test_cli_other_nodes_still_print_when_one_fails(fake, raw_server, monkeypatch, capsys):
    bad = raw_server(lambda c: c.sendall(b"GARBAGE\r\n\r\n"))
    monkeypatch.setenv("EOS_USERNAME", USER)
    monkeypatch.setenv("EOS_PASSWORD", PASSWORD)
    rc = et.main(["--target", f"BAD={bad.addr}", "--target", f"GOOD={fake.addr}", "--cmd", "show version",
                  "--scheme", "http"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and out["BAD"]["error"] == "ProtocolError" and out["GOOD"][0]["version"] == "4.36.2F"


def test_environment_proxy_is_ignored(fake, monkeypatch):
    for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.setenv(k, "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    assert make(fake).eos_json("LEAF1", "show version") == fixture("show_version.json")


def test_redirect_is_refused_and_target_never_contacted(raw_server):
    target = raw_server(lambda c: c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}"))
    s = raw_server(lambda c: c.sendall(
        f"HTTP/1.1 302 Found\r\nLocation: http://{target.addr}/command-api\r\nContent-Length: 0\r\n\r\n".encode()))
    with pytest.raises(et.ProtocolError):
        tr_for(s.addr).eos_json("N1", "show version")
    time.sleep(0.2)
    assert len(s.heads) == 1 and target.heads == []


def test_overall_deadline_with_trickling_server(raw_server):
    def fn(c):
        c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n")
        for _ in range(100):
            c.sendall(b"x")
            time.sleep(0.1)
    s = raw_server(fn)
    t0 = time.monotonic()
    with pytest.raises(et.TransportTimeout):
        tr_for(s.addr, timeout=0.6).eos_json("N1", "show version")
    assert time.monotonic() - t0 < 1.5
