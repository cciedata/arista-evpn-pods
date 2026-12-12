"""Lab eAPI certificates: lab.fullab.bringup tls writes a pair per cEOS node and binds it into the node before its
first boot; lab.fullab.bringup eapi-tls is the eAPI gate with verification against the lab CA."""
from __future__ import annotations

import json
import ssl
from pathlib import Path

import pytest

from lab.clab_topology import topology
from lab.day2.eapi_tls import check_pair
from lab.fullab import bringup as B
from lab.security.eapi_tls import CERT_DIR, KEY_DIR

ROOT = Path(__file__).resolve().parent.parent
S1 = (ROOT / "tests" / "expected-configs" / "DC1-POD01-S1.cfg").read_text()
L1 = (ROOT / "tests" / "expected-configs" / "DC1-POD01-L1.cfg").read_text()


def lab_dir(tmp_path):
    cfg = tmp_path / "rendered"
    cfg.mkdir()
    (cfg / "DC1-POD01-S1.cfg").write_text(S1)
    (cfg / "DC1-POD01-L1.cfg").write_text(L1)
    doc = {"lab_name": "t", "mgmt": {"network": "m", "ipv4_subnet": "172.20.20.0/24", "ipv4_gateway": "172.20.20.1"},
           "nodes": [{"name": "DC1-POD01-S1", "kind": "arista_ceos", "image": "ceos:x", "model": "7050SX3-48YC8",
                      "mgmt_ipv4": "172.20.20.11", "groups": {"role": "pod-spine"}},
                     {"name": "DC1-POD01-L1", "kind": "arista_ceos", "image": "ceos:x", "model": "7050SX3-48YC8",
                      "mgmt_ipv4": "172.20.20.12", "groups": {"role": "leaf"}},
                     {"name": "ISP1", "kind": "linux", "image": "frr:x", "mgmt_ipv4": "172.20.20.20",
                      "groups": {"role": "isp"}, "binds": ["a:/etc/frr/daemons"]}],
           "links": []}
    (tmp_path / "lab_topology_input.json").write_text(json.dumps(doc))
    return tmp_path


def run_tls(d):
    return B.main(["tls", "--topology", str(d / "lab_topology_input.json"), "--configs-dir", str(d / "rendered"),
                   "--out", str(d / "tls")])


def test_tls_writes_a_pair_per_ceos_node_and_binds_it(tmp_path):
    d = lab_dir(tmp_path)
    assert run_tls(d) == 0
    doc = json.loads((d / "lab_topology_input.json").read_text())
    from lab.day2.vault import eapi_tls_files
    names = eapi_tls_files(S1)
    for n in doc["nodes"]:
        if n["kind"] != "arista_ceos":
            assert n["binds"] == ["a:/etc/frr/daemons"]
            continue
        certs, keys = d / "tls" / n["name"] / "certs", d / "tls" / n["name"] / "keys"
        assert f"{certs}:{CERT_DIR}" in n["binds"] and f"{keys}:{KEY_DIR}" in n["binds"]
        assert check_pair((certs / names[0]).read_text(), (keys / names[1]).read_text(),
                          names=[n["mgmt_ipv4"]], min_valid_days=1) == []
    # the containerlab writer carries the binds through (repo topology fixture, its cEOS nodes given the pair)
    fx = json.loads((ROOT / "tests" / "fixtures" / "lab_topology_input.json").read_text())
    ceos = [x for x in fx["nodes"] if x["kind"] == "arista_ceos"]
    B.lab_tls(fx, {x["name"]: S1 for x in ceos}, tmp_path / "fx-tls", 30)
    clab = topology(fx)
    for x in ceos:
        bl = clab["topology"]["nodes"][x["name"]]["binds"]
        assert bl[0].endswith(":ro") and bl[-2].endswith(f":{CERT_DIR}") and bl[-1].endswith(f":{KEY_DIR}")
    ssl.create_default_context(cafile=str(d / "tls" / "ca.pem"))


def test_tls_is_idempotent_and_refuses_mixed_names(tmp_path):
    d = lab_dir(tmp_path)
    assert run_tls(d) == 0
    import shutil
    shutil.rmtree(d / "tls")
    assert run_tls(d) == 0
    doc = json.loads((d / "lab_topology_input.json").read_text())
    s1 = next(n for n in doc["nodes"] if n["name"] == "DC1-POD01-S1")
    assert sum(b.endswith(f":{CERT_DIR}") for b in s1["binds"]) == 1
    (d / "rendered" / "DC1-POD01-L1.cfg").write_text(L1.replace("certificate eapi.crt", "certificate other.crt"))
    shutil.rmtree(d / "tls")
    assert run_tls(d) == 2


def test_tls_refuses_a_render_without_the_profile(tmp_path):
    d = lab_dir(tmp_path)
    (d / "rendered" / "DC1-POD01-L1.cfg").write_text(L1.replace("management security", "management securityX"))
    assert run_tls(d) == 2


def test_eapi_tls_gate_verifies_against_the_lab_ca(tmp_path, monkeypatch):
    d = lab_dir(tmp_path)
    assert run_tls(d) == 0
    seen = {}

    class T:
        def __init__(self, targets, user, pw, *, verify_tls, timeout, **kw):
            seen.update(targets=targets, verify=verify_tls)

        def run(self, n, cmds, fmt="json"):
            if n == "DC1-POD01-L1" and seen.get("fail"):
                raise B_err("certificate verify failed")
            return [{"version": "4.36.2F"}]
    from lab.eos_transport import TransportError as B_err
    monkeypatch.setattr("lab.eos_transport.EapiTransport", T)
    monkeypatch.setenv("EOS_USERNAME", "u")
    monkeypatch.setenv("EOS_PASSWORD", "p")
    args = ["eapi-tls", "--topology", str(d / "lab_topology_input.json"), "--ca", str(d / "tls" / "ca.pem"),
            "--out", str(d / "gate")]
    assert B.main(args + ["--require"]) == 0
    assert isinstance(seen["verify"], ssl.SSLContext) and seen["verify"].verify_mode == ssl.CERT_REQUIRED
    assert seen["verify"].check_hostname
    assert seen["targets"] == {"DC1-POD01-S1": "172.20.20.11", "DC1-POD01-L1": "172.20.20.12"}
    seen["fail"] = True
    assert B.main(args) == 0                       # default: report only
    assert B.main(args + ["--require"]) == 1       # gate: one node that does not verify fails it
    with pytest.raises(SystemExit):
        B.main(["eapi-tls", "--topology", str(d / "lab_topology_input.json"), "--out", str(d / "gate")])  # no --ca


def test_eapi_tls_report_prints_each_switch(tmp_path, monkeypatch, capsys):
    d = lab_dir(tmp_path)
    assert run_tls(d) == 0
    from lab.eos_transport import TransportError

    class T:
        def __init__(self, *a, **kw):
            pass

        def run(self, n, cmds, fmt="json"):
            if n == "DC1-POD01-L1":
                raise TransportError("timed out")
            return [{"version": "4.36.2F"}]
    monkeypatch.setattr("lab.eos_transport.EapiTransport", T)
    monkeypatch.setenv("EOS_USERNAME", "u")
    monkeypatch.setenv("EOS_PASSWORD", "p")
    assert B.main(["eapi-tls", "--topology", str(d / "lab_topology_input.json"), "--ca", str(d / "tls" / "ca.pem"),
                   "--out", str(d / "gate")]) == 0
    out = capsys.readouterr().out
    assert "DC1-POD01-S1" in out and "OK 4.36.2F" in out and "failed ERROR TransportError: timed out" in out
    assert "RESULT eapi-tls: INFO" in out and "verified 1 of 2" in out


# replies of cEOS 4.36.2F with the bound pair, verbatim (carriage returns removed)
FX = ROOT / "tests" / "fixtures" / "eapi_tls"
PROFILE_OK = (FX / "ceos-4.36.2F-ssl-profile.txt").read_text()
HTTP_OK = (FX / "ceos-4.36.2F-http-commands.txt").read_text()
PROFILE_BAD = PROFILE_OK.replace("EAPI-TLS valid", "EAPI-TLS invalid Certificate 'eapi.crt' does not exist")


@pytest.mark.parametrize("prof,http,why", [
    (PROFILE_OK, HTTP_OK, None),
    (PROFILE_BAD, HTTP_OK, "not valid"),
    ("", HTTP_OK, "not valid"),
    (PROFILE_OK, HTTP_OK.replace("HTTPS server: running", "HTTPS server: shutdown"), "HTTPS server"),
    (PROFILE_OK, HTTP_OK.replace("Enabled: Yes", "Enabled: No"), "not enabled"),
    (PROFILE_OK, HTTP_OK.replace("SSL Profile: EAPI-TLS, valid", "SSL Profile: none"), "SSL profile"),
    (PROFILE_OK, HTTP_OK.replace("SSL Profile: EAPI-TLS, valid", "SSL Profile: EAPI-TLS, invalid"), "not valid"),
    (PROFILE_OK, HTTP_OK.replace("SSL Profile: EAPI-TLS, valid", "SSL Profile: EAPI-TLS"), "not valid"),
], ids=["ok", "invalid", "empty", "https-down", "disabled", "other-profile", "eapi-profile-invalid",
        "eapi-profile-no-state"])
def test_tls_state_rules(prof, http, why):
    p = B.tls_state_problems(prof, http, "EAPI-TLS")
    assert (p == []) if why is None else any(why in x for x in p), p


def test_tls_state_gate_over_docker_exec(tmp_path, monkeypatch, capsys):
    d = lab_dir(tmp_path)
    seen = []

    class Cli:
        def run(self, n, cmds, fmt="json"):
            seen.append((n, cmds, fmt))
            c = cmds[0]
            if c.startswith("show management security ssl profile"):
                return [{"output": PROFILE_BAD if n == "DC1-POD01-L1" else PROFILE_OK}]
            return [{"output": HTTP_OK}]
    monkeypatch.setattr(B, "_cli", lambda topo, lab, raw=None: Cli())
    now = [0.0]
    monkeypatch.setattr(B.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(B.time, "monotonic", lambda: now[0])
    args = ["tls-state", "--topology", str(d / "lab_topology_input.json"), "--configs-dir", str(d / "rendered"),
            "--out", str(d / "gate")]
    assert B.main(args) == 1
    out = capsys.readouterr().out
    assert "RESULT tls-state: FAIL" in out and "DC1-POD01-L1" in out
    assert ("DC1-POD01-S1", ["show management security ssl profile EAPI-TLS"], "text") in seen
    assert {n for n, _c, _f in seen} == {"DC1-POD01-S1", "DC1-POD01-L1"}            # cEOS only, not the ISP
    monkeypatch.setattr(B, "_cli", lambda topo, lab, raw=None: type("C", (Cli,), {"run": lambda s, n, c, f="json": [
        {"output": PROFILE_OK if c[0].startswith("show management security") else HTTP_OK}]})())
    assert B.main(args) == 0 and "RESULT tls-state: PASS" in capsys.readouterr().out


def test_fixtures_are_the_real_replies():
    assert "SSL Profile: EAPI-TLS, valid" in HTTP_OK and "EAPI-TLS valid" in PROFILE_OK and "\r" not in HTTP_OK
    for old in ("Enabled: Yes", "HTTPS server: running", "EAPI-TLS valid", "SSL Profile: EAPI-TLS, valid"):
        assert old in HTTP_OK + PROFILE_OK, old                       # every mutation above changes the real text


def test_tls_state_polls_until_https_is_up(tmp_path):
    d = lab_dir(tmp_path)
    now = [0.0]
    calls = {"n": 0}

    class Cli:
        def run(self, n, cmds, fmt="json"):
            calls["n"] += 1
            if cmds[0].startswith("show management security"):
                return [{"output": PROFILE_OK}]
            late = n == "DC1-POD01-L1" and now[0] < 20      # HTTPS comes up 20 s after the Cli
            return [{"output": HTTP_OK.replace("HTTPS server: running", "HTTPS server: shutdown") if late else HTTP_OK}]
    lab = dict(B.load_lab(), tls_state_wait_s=60, tls_state_poll_s=5, ready_workers=1)
    topo = json.loads((d / "lab_topology_input.json").read_text())
    res = B.tls_state_all(topo, lab, B._configs(d / "rendered"), d / "g", Cli(),
                          sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0])
    assert res == {"DC1-POD01-S1": [], "DC1-POD01-L1": []} and now[0] >= 20
    now[0] = 0.0
    lab["tls_state_wait_s"] = 10                         # negative control: gives up after the wait
    res = B.tls_state_all(topo, lab, B._configs(d / "rendered"), d / "g", Cli(),
                          sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0])
    assert res["DC1-POD01-L1"] == ["HTTPS server not running"] and 10 <= now[0] < 20
    assert B.load_lab()["tls_state_wait_s"] == 60
