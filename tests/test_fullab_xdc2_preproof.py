"""xdc2-preproof (one FRR container): the XDC-2 positive host setup, evidence commands
and verdict lines run through network namespaces of one container. Fake docker exec; every check has its negative."""
from __future__ import annotations

import base64
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from lab.fullab import failure_domain as F  # noqa: E402
from lab.fullab import traffic as T  # noqa: E402
from test_fullab_failure_domain import eth, icmp, ipv4, pcap, vxlan  # noqa: E402

LAB = T.load_lab()
K = LAB["xdc2_preproof"]
S1_MAC, S2_MAC, BR_MAC = "aa:00:00:00:00:01", "aa:00:00:00:00:02", "aa:00:00:00:00:fe"
S1_IP, S2_IP = (str(__import__("ipaddress").ip_network(K["subnet"]).network_address + o) for o in K["host_offsets"])


class Dk:
    """docker exec stand-in for one container: records every script; answers the read-backs, ping, ARP and capture."""

    def __init__(self, ttl=64, neigh=S2_MAC, vni=K["vni"], dev_ok=True, build_ok=True, pre="", frames=5):
        self.calls, self.ttl, self.neigh, self.vni, self.dev_ok, self.build_ok, self.pre = [], ttl, neigh, vni, dev_ok, build_ok, pre
        self.frames = frames

    def argv(self, node, cmd):
        return ["docker", "exec", node, *cmd]

    def sh(self, node, script, timeout=120, check=True):
        self.calls.append((node, script))
        if script.startswith("ip netns list"):
            return self.pre
        if "ip link add xpbr type bridge" in script and not self.build_ok:
            raise RuntimeError(f"{node}: build rc 2: RTNETLINK answers: Operation not permitted")
        m = re.search(r"ip -d -o link show (\S+); ip -o -4 addr show dev \S+", script)
        if m:
            ip = S1_IP if "xpp-s1" in script else S2_IP
            vid = K["vlan"] if self.dev_ok else K["vlan"] + 1
            return (f"9: {m.group(1)}@bond0: <UP> mtu 1500 \\    vlan protocol 802.1Q id {vid} <REORDER_HDR>\n"
                    f"9: {m.group(1)}    inet {ip}/24 scope global {m.group(1)}\n")
        if "ping -n" in script:
            dst = script.split()[-3] if script.rstrip().endswith("; true'") else re.findall(r"(\d+\.\d+\.\d+\.\d+) 2>&1", script)[-1]
            return (f"64 bytes from {dst}: icmp_seq=1 ttl={self.ttl} time=0.1 ms\n"
                    f"5 packets transmitted, 5 received, 0% packet loss\n")
        if "ip neigh show" in script:
            return f"{S2_IP} lladdr {self.neigh} REACHABLE\n" if self.neigh else ""
        if "/sys/class/net/xpbr/address" in script:
            return BR_MAC + "\n"
        if "cat /sys/class/net/bond0.3000/address" in script:
            return (S2_MAC if "xpp-s2" in script else S1_MAC) + "\n"
        if "ip_default_ttl" in script:
            return "64\n"
        if script.startswith("base64 "):
            fr = eth(BR_MAC, BR_MAC, ipv4(K["underlay"][0], K["underlay"][1], 64, 17,
                                         vxlan(self.vni, eth(S2_MAC, S1_MAC, ipv4(S1_IP, S2_IP, 64, 1, icmp())))))
            return base64.b64encode(pcap([fr] * self.frames)).decode()
        return ""


class NoProc:
    def wait(self, timeout=None):
        return 0


@pytest.fixture(autouse=True)
def no_popen(monkeypatch):
    monkeypatch.setattr(F, "capture", lambda dk, node, iface, flt, tag, lab: (NoProc(), f"/tmp/fullab-{tag}.pcap"))
    monkeypatch.setattr(T.time, "sleep", lambda s: None)


def run(tmp_path, **kw):
    dk = Dk(**kw)
    return dk, T.xdc2_preproof(dk, "fullabpp-frr", LAB, tmp_path)


def test_preproof_passes_and_runs_the_row_code(tmp_path):
    dk, rs = run(tmp_path)
    assert rs and all(s == "PASS" for _, s, _ in rs), rs
    names = [n for n, _, _ in rs]
    for key in ("host_setup", "s1 bond0.3000 read back", "s2 bond0.3000 read back", "default TTL", "own MAC", "VXLAN VNI",
                "stretched VLAN"):
        assert any(key in n for n in names), key
    assert all(node == "fullabpp-frr" for node, _ in dk.calls)               # one container
    setup = [s for _, s in dk.calls if "ip link add link bond0 name bond0.3000 type vlan id 3000" in s]
    assert len(setup) == 2 and all(s.startswith("ip netns exec xpp-s") for s in setup)
    want = T.bond_lines(LAB["host_bond"], [LAB["host_ifaces"][0]], None)[0]
    assert all(want in s for s in setup)                                  # the row's host_setup lines
    assert any("ip netns exec xpp-s1 sh -c 'ip neigh flush dev bond0.3000'" == s for _, s in dk.calls)
    assert dk.calls[-1][1].startswith("ip netns del xpp-s1")              # cleaned up


@pytest.mark.parametrize("kw,bad", [
    ({"ttl": 63}, "default TTL"),
    ({"neigh": BR_MAC}, "own MAC"),
    ({"neigh": None}, "own MAC"),
    ({"vni": 50001}, "VXLAN VNI"),
    ({"frames": 0}, "VXLAN VNI"),
    ({"dev_ok": False}, "read back"),
])
def test_preproof_fails_on_each_parser_or_readback(tmp_path, kw, bad):
    _, rs = run(tmp_path, **kw)
    assert [n for n, s, _ in rs if s == "FAIL" and bad in n], (kw, rs)


def test_preproof_build_failure_and_existing_namespaces(tmp_path):
    _, rs = run(tmp_path, build_ok=False)
    assert rs[0][1] == "FAIL" and len(rs) == 1
    dk, rs = run(tmp_path, pre="xpp-s1 (id: 3)\n")
    assert rs[0][1] == "FAIL" and not any("ip netns add" in s for _, s in dk.calls)


def test_cli_entry(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(F, "Docker", lambda prefix, log: Dk())
    rc = T.main(["xdc2-preproof", "--container", "fullabpp-frr", "--out", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0 and "RESULT xdc2-preproof: PASS" in out and (tmp_path / "xdc2-preproof.json").exists()
    monkeypatch.setattr(F, "Docker", lambda prefix, log: Dk(ttl=63))
    assert T.main(["xdc2-preproof", "--container", "fullabpp-frr", "--out", str(tmp_path)]) == 1
