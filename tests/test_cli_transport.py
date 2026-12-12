"""Offline tests of lab.eos_transport.CliTransport (docker exec Cli with the eAPI run() contract) and lab_transport.

A fake exec stands in for docker: it records each Cli script and answers from a table. Every assertion passes on the
fake and fails on its own negative.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from lab.eos_transport import (CliTransport, CommandError, EapiTransport, ProtocolError, TransportError,  # noqa: E402
                               TransportTimeout, UnknownNodeError, lab_transport)


class Fake:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def __call__(self, container, argv, timeout):
        assert argv[:3] == ["Cli", "-p", "15"] and argv[3] == "-c"
        self.calls.append((container, argv[4], timeout))
        return self.answers.get(argv[4], (0, "", ""))


def tr(answers, **kw):
    f = Fake(answers)
    return CliTransport("clab-fullab-", ["L1"], timeout=7, execf=f, **kw), f


def test_show_json_and_text():
    t, f = tr({"show version | json": (0, json.dumps({"version": "4.36.2F"}), ""), "show clock": (0, "now\n", "")})
    assert t.run("L1", ["show version"]) == [{"version": "4.36.2F"}]
    assert t.run("L1", ["show clock"], "text") == [{"output": "now\n"}]
    assert t.eos_json("L1", "show version | json") == {"version": "4.36.2F"}
    assert f.calls[0] == ("clab-fullab-L1", "show version | json", 7)


def test_bgp_inactive_is_code_1000_other_errors_1002():
    t, _ = tr({"show bgp evpn summary | json": (0, json.dumps({"errors": ["BGP inactive"]}), ""),
               "show nothing | json": (0, "% Invalid input\n", ""),
               "show ip bgp summary | json": (0, "% BGP inactive\n", "")})
    with pytest.raises(CommandError) as e:
        t.run("L1", ["show bgp evpn summary"])
    assert e.value.code == 1000
    with pytest.raises(CommandError) as e:
        t.run("L1", ["show nothing"])
    assert e.value.code == 1002
    with pytest.raises(CommandError) as e:
        t.run("L1", ["show ip bgp summary"])
    assert e.value.code == 1000


def test_configure_is_one_session_with_input_lines():
    t, f = tr({})
    r = t.run("L1", ["configure", "router bgp 1", {"cmd": "code", "input": "a\nb"}, "end"])
    assert r == [{}, {}, {}, {}] and f.calls[0][1] == "configure\nrouter bgp 1\ncode\na\nb\nend"
    t, _ = tr({"configure\nfoo\nend": (0, "% Invalid input (at token 0: 'foo')\n", "")})
    with pytest.raises(CommandError):
        t.run("L1", ["configure", "foo", "end"])


def test_timeout_rc_nonjson_unknown_node():
    t, _ = tr({"show a | json": (124, "", "timeout"), "show b | json": (1, "", "no such container"),
               "show c | json": (0, "not json", "")})
    with pytest.raises(TransportTimeout):
        t.run("L1", ["show a"])
    with pytest.raises(TransportError):
        t.run("L1", ["show b"])
    with pytest.raises(ProtocolError):
        t.run("L1", ["show c"])
    with pytest.raises(UnknownNodeError):
        t.run("X", ["show a"])


def test_raw_saved(tmp_path):
    t, _ = tr({"show version | json": (0, "{}", "")}, raw_dir=tmp_path)
    t.run("L1", ["show version"])
    assert (tmp_path / "L1" / "show_version.json").exists() and (tmp_path / "calls.jsonl").read_text().count("\n") == 1


def test_lab_transport_kinds(monkeypatch):
    assert isinstance(lab_transport("docker", {"L1": "x"}, "p-", 5), CliTransport)
    monkeypatch.setenv("EOS_USERNAME", "u")
    monkeypatch.setenv("EOS_PASSWORD", "p")
    assert isinstance(lab_transport("eapi", {"L1": "192.0.2.1"}, "p-", 5, insecure=True), EapiTransport)
    with pytest.raises(ValueError):
        lab_transport("ssh", {}, "p-", 5)
