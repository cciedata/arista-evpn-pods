"""Offline tests for lab/day2/inventory.py and lab/day2/nornir_run.py (fake Nornir objects, fake transport)."""
from __future__ import annotations

import io
from argparse import Namespace
from types import SimpleNamespace as NS

import pytest

from lab.day2.inventory import InventoryError, check_inventory, expand_waves, plugin_options
from lab.day2.nornir_run import main, run
from lab.eos_transport import TransportError


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setenv("T", "x")


def host(groups, hostname="10.0.0.1"):
    return NS(hostname=hostname, groups=[NS(name=g) for g in groups])


def fake_nornir(hosts):
    return NS(hosts=hosts)


HOSTS = {
    "l1": host(["site__dc1", "pod__p1", "role__leaf"], "10.0.0.1"),
    "l2": host(["site__dc1", "pod__p1", "role__leaf"], "10.0.0.2"),
    "s1": host(["site__dc1", "pod__p1", "role__pod-spine"], "10.0.0.3"),
    "l3": host(["site__dc2", "pod__p2", "role__leaf"], "10.0.1.1"),
}


def loader_for(hosts):
    return lambda options: check_inventory(fake_nornir(hosts))


@pytest.fixture
def files(tmp_path):
    d, g = tmp_path / "d.yml", tmp_path / "g.yml"
    d.write_text("--- {}\n")
    g.write_text("--- {}\n")
    return {"defaults_file": str(d), "group_file": str(g)}


def test_plugin_options_from_explicit_arguments(files):
    o = plugin_options(address="http://ih", branch="main", token_env="T", environ={"T": "secret"}, **files)
    assert o["address"] == "http://ih" and o["branch"] == "main" and o["token"] == "secret"
    assert o["defaults_file"] == files["defaults_file"] and o["group_file"] == files["group_file"]
    assert o["host_node"] == {"kind": "DcimDevice"}
    assert {"name": "hostname", "mapping": "primary_address.address"} in o["schema_mappings"]
    assert o["group_mappings"] == ["site.name", "hall.name", "pod.name", "role"]


@pytest.mark.parametrize("kw", [{"address": ""}, {"branch": ""}, {"token_env": ""}, {"token_env": "UNSET"},
                                {"defaults_file": ""}, {"group_file": "/nonexistent/g.yml"}])
def test_plugin_options_missing_value_fails(kw, files):  # negative control
    base = {"address": "a", "branch": "b", "token_env": "T", **files}
    with pytest.raises(InventoryError):
        plugin_options(**{**base, **kw}, environ={"T": "x"})


def test_plugin_registered_if_nornir_present():
    pytest.importorskip("nornir_infrahub")
    from nornir_infrahub.plugins.inventory.infrahub import InfrahubInventory  # noqa: F401


def test_hosts_and_groups():
    inv = check_inventory(fake_nornir(HOSTS))
    assert inv.hosts["l1"] == "10.0.0.1"
    assert inv.groups["site__dc1"] == ["l1", "l2", "s1"] and inv.groups["role__leaf"] == ["l1", "l2", "l3"]


def test_host_without_hostname_fails():  # negative control
    for bad in (None, ""):
        with pytest.raises(InventoryError, match="without a hostname"):
            check_inventory(fake_nornir({**HOSTS, "bad": host(["role__leaf"], bad)}))


def test_shared_hostname_fails():  # negative control: plugin carrying a previous host's value
    with pytest.raises(InventoryError, match="share hostname '10.0.0.1'"):
        check_inventory(fake_nornir({**HOSTS, "dup": host(["role__leaf"], "10.0.0.1")}))


def test_runner_catch_all_prints_one_line_and_exits_nonzero(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("T", "x")
    rc = main(["--waves", "w", "--intended-dir", "i", "--session-prefix", "s", "--commit-timer", "00:05:00",
               "--max-workers", "1", "--infrahub-url", "u", "--branch", "b", "--token-env", "T",
               "--defaults-file", str(tmp_path / "nope"), "--group-file", str(tmp_path / "nope"),
               "--scheme", "https", "--timeout", "1"])
    err = capsys.readouterr().err
    assert rc != 0 and err.startswith("ERROR InventoryError:") and "Traceback" not in err


def test_wave_expansion_and_intersection():
    inv = check_inventory(fake_nornir(HOSTS))
    assert expand_waves([["role__pod-spine"], ["role__leaf&site__dc1", "pod__p2"]], inv) == [["s1"], ["l1", "l2", "l3"]]


def test_unknown_group_fails():  # negative control
    with pytest.raises(InventoryError, match="unknown group 'role__leef'.*close matches.*role__leaf"):
        expand_waves([["role__leef"]], check_inventory(fake_nornir(HOSTS)))


def test_duplicate_host_across_waves_fails():  # negative control
    with pytest.raises(InventoryError, match="already in wave 0"):
        expand_waves([["role__leaf"], ["pod__p1"]], check_inventory(fake_nornir(HOSTS)))


def test_empty_expression_fails():
    with pytest.raises(InventoryError, match="matches no host"):
        expand_waves([["role__pod-spine&site__dc2"]], check_inventory(fake_nornir(HOSTS)))


# `show maintenance | json` of an active cEOS 4.36.2F switch (raw, tests/fixtures/ceos-4.36.2F-maintenance-boot.txt
# [active]): no units; the Day-2 push guard reads it before loading
MAINT_ACTIVE = {"units": {}, "interfaces": {}, "vrfs": {}, "warnings": ["Maintenance Mode is disabled."]}


class FakeTransport:
    def __init__(self, fail=()):
        self.fail, self.loaded = set(fail), []

    def run(self, node, cmds, fmt="json"):
        if cmds == ["show configuration sessions"]:
            return [{"sessions": {}}]
        if cmds == ["show maintenance"]:
            return [MAINT_ACTIVE]
        if node in self.fail and cmds[0].startswith("configure session") and "rollback clean-config" in cmds:
            raise TransportError("boom")
        if "rollback clean-config" in cmds:
            self.loaded.append(node)
        return [{}]

    def eos_text(self, node, cmd):
        if cmd == "show running-config diffs":           # startup equals running after the save
            return 0, ""
        return 0, "+hostname x" if "diffs" in cmd else "ok"


def args(tmp_path, waves_text, **kw):
    (tmp_path / "w.yml").write_text(waves_text)
    (tmp_path / "d.yml").write_text("--- {}\n")
    (tmp_path / "g.yml").write_text("--- {}\n")
    d = tmp_path / "intended"
    d.mkdir(exist_ok=True)
    for n in ("l1", "l2", "s1", "l3"):
        (d / f"{n}.cfg").write_text("hostname x\nmanagement api http-commands\n   no shutdown\n")
    base = dict(waves=str(tmp_path / "w.yml"), intended_dir=str(d), session_prefix="t", commit_timer="00:05:00",
                max_workers=2, dry_run=False, infrahub_url="x", branch="main", token_env="T",
                defaults_file=str(tmp_path / "d.yml"), group_file=str(tmp_path / "g.yml"), scheme="https",
                timeout=1.0, insecure=False)
    return Namespace(**{**base, **kw})


def test_runner_all_ok(tmp_path):
    tr, out = FakeTransport(), io.StringIO()
    rc = run(args(tmp_path, "waves:\n  - [role__pod-spine]\n  - [role__leaf]\n"),
            loader=loader_for(HOSTS), transport=tr, out=out)
    assert rc == 0 and tr.loaded[0] == "s1" and sorted(tr.loaded) == ["l1", "l2", "l3", "s1"]
    assert "pushed" in out.getvalue()


def test_runner_stops_at_first_failing_wave(tmp_path):  # negative control
    tr, out = FakeTransport(fail={"s1"}), io.StringIO()
    rc = run(args(tmp_path, "waves:\n  - [role__pod-spine]\n  - [role__leaf]\n"),
            loader=loader_for(HOSTS), transport=tr, out=out)
    assert rc == 1 and tr.loaded == []
    text = out.getvalue()
    assert "failed" in text and text.count("not-started") == 3


def test_runner_dry_run_ok_and_missing_intended_fails(tmp_path):
    a = args(tmp_path, "waves:\n  - [role__leaf]\n", dry_run=True)
    assert run(a, loader=loader_for(HOSTS), transport=FakeTransport(), out=io.StringIO()) == 0
    (tmp_path / "intended" / "l2.cfg").unlink()
    assert run(a, loader=loader_for(HOSTS), transport=FakeTransport(), out=io.StringIO()) == 1
