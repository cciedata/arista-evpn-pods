"""lab/up.sh and lab/down.sh: shell syntax, and the dry run prints the bring-up and teardown commands in order."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UP, DOWN = ROOT / "lab" / "up.sh", ROOT / "lab" / "down.sh"


def _dry(script: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("EOS_", "INFRAHUB_"))}
    r = subprocess.run(["bash", str(script), "--dry-run", *args], cwd=ROOT, env=env, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stdout


def test_bash_syntax():
    for s in (UP, DOWN):
        r = subprocess.run(["bash", "-n", str(s)], capture_output=True, text=True)
        assert r.returncode == 0, f"{s.name}: {r.stderr}"


def test_up_dry_run_order(tmp_path):
    out = _dry(UP, "--lab-dir", str(tmp_path / "lab1"))
    steps = ["lab.fullab.bringup fetch", "lab.fullab.bringup targets", "infrahubctl render", "lab.fullab.bringup build",
             "lab.fullab.isp_edge plan", "lab.fullab.bringup prep", "lab.fullab.bringup tls", "lab/clab_topology.py",
             "lab.fullab.bringup waves", "containerlab deploy", "--node-filter", "lab.fullab.bringup ready",
             "lab.fullab.bringup flags", "lab.fullab.bringup version", "lab.fullab.bringup tls-state",
             "lab.fullab.bringup fabric-wait",
             "lab.fullab.bringup eapi-tls", "lab.fullab.isp_edge setup"]
    pos = [out.find(s) for s in steps]
    assert all(p >= 0 for p in pos), [s for s, p in zip(steps, pos) if p < 0]
    assert pos == sorted(pos), out
    assert "send on closed channel" in out and "--max-workers 8" in out
    assert out.count("lab.fullab.bringup eapi-tls") == 1 and "--ca " in out and "/tls/ca.pem" in out
    assert not (tmp_path / "lab1").exists(), "a dry run must not create the lab directory"


def test_up_refuses_used_lab_dir(tmp_path):
    r = subprocess.run(["bash", str(UP), "--dry-run", "--lab-dir", str(tmp_path)], cwd=ROOT, capture_output=True,
                       text=True, timeout=60)
    assert r.returncode != 0 and "exists" in r.stderr


def test_down_dry_run(tmp_path):
    out = _dry(DOWN, "--lab-dir", str(tmp_path))
    assert "containerlab destroy" in out and "--cleanup" in out


def test_help_prints_the_header_only():
    for s in (UP, DOWN):
        out = subprocess.run(["bash", str(s), "-h"], capture_output=True, text=True).stdout
        assert out.startswith("# ") and "set -euo pipefail" not in out and "HELP_LINES" not in out, s.name


def test_option_without_value_gives_usage():
    for s in (UP, DOWN):
        r = subprocess.run(["bash", str(s), "--lab-dir"], capture_output=True, text=True)
        assert r.returncode == 2 and "needs a value" in r.stderr and "unbound" not in r.stderr, s.name


def test_partial_eos_credentials_refused(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("EOS_")}
    env["EOS_USERNAME"] = "lab"
    r = subprocess.run(["bash", str(UP), "--dry-run", "--lab-dir", str(tmp_path / "x")], env=env, capture_output=True,
                       text=True)
    assert r.returncode == 2 and "together" in r.stderr


def test_relative_inputs_resolved_from_the_caller(tmp_path):
    out = subprocess.run(["bash", str(UP), "--dry-run", "--lab-dir", "x", "--mgmt-network", "m.json",
                          "--topology-input", "t.json"], cwd=tmp_path, capture_output=True, text=True).stdout
    out2 = subprocess.run(["bash", str(UP), "--dry-run", "--lab-dir", "y", "--mgmt-network", "m.json"], cwd=tmp_path,
                          capture_output=True, text=True).stdout
    assert f"--mgmt-network {tmp_path}/m.json" in out2 and f"--out {tmp_path}/y" in out2
    assert f"cp {tmp_path}/t.json {tmp_path}/x/lab_topology_input.json" in out
    assert "lab.fullab.bringup build" not in out


def test_down_stops_on_a_bad_topology_input(tmp_path):
    (tmp_path / "lab_topology_input.json").write_text('{"mgmt": {"network": "n"}}')
    env = dict(os.environ, CLAB="echo DESTROY-CALLED", DOCKER="echo")
    r = subprocess.run(["bash", str(DOWN), "--lab-dir", str(tmp_path)], env=env, capture_output=True, text=True)
    assert r.returncode != 0 and "DESTROY-CALLED" not in r.stdout
    assert "no lab_name or mgmt network" in r.stderr and "Traceback" not in r.stderr


def test_up_eapi_check_is_a_report_unless_required(tmp_path):
    out = _dry(UP, "--lab-dir", str(tmp_path / "lab1"))
    line = next(ln for ln in out.splitlines() if "lab.fullab.bringup eapi-tls" in ln)
    assert "--require" not in line
    out = _dry(UP, "--lab-dir", str(tmp_path / "lab2"), "--require-eapi")
    line = next(ln for ln in out.splitlines() if "lab.fullab.bringup eapi-tls" in ln)
    assert line.endswith(" --require")


def test_up_tls_state_is_a_hard_gate_after_each_wave(tmp_path):
    out = _dry(UP, "--lab-dir", str(tmp_path / "lab1"))
    lines = [ln for ln in out.splitlines() if "lab.fullab.bringup tls-state" in ln]
    assert len(lines) == 2 and "--wave 1" in lines[0] and all("--configs-dir" in ln for ln in lines)
    assert all("--require" not in ln for ln in lines)          # a gate always, no report-only mode


def _down_lab(tmp_path):
    d = tmp_path / "lab"
    for n in ("A", "B"):
        (d / "tls" / n / "keys").mkdir(parents=True)
        (d / "tls" / n / "keys" / "eapi.key").write_text("k")
        (d / "tls" / n / "keys" / ".eapi.key.swp").write_text("k")
        (d / "tls" / n / "certs").mkdir(parents=True)
        (d / "tls" / n / "certs" / "eapi.crt").write_text("c")
    (d / "lab_topology_input.json").write_text('{"lab_name": "t", "mgmt": {"network": "n"}}')
    return d


def test_down_removes_the_lab_private_keys(tmp_path):
    d = _down_lab(tmp_path)
    keep = tmp_path / "other.key"
    keep.write_text("x")
    env = dict(os.environ, CLAB="true", DOCKER="true")
    r = subprocess.run(["bash", str(DOWN), "--lab-dir", str(d)], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not [f for f in d.glob("tls/*/keys/*")] and not list(d.glob("tls/*/keys/.*"))
    assert len(list(d.glob("tls/*/certs/*"))) == 2 and keep.exists()
    assert "lab private keys removed: 4" in r.stdout
    out = _dry(DOWN, "--lab-dir", str(d))
    assert "rm -f" in out and "/tls/*/keys/*" in out


def test_down_key_removal_guards(tmp_path):
    d = _down_lab(tmp_path)
    (d / "tls").rename(tmp_path / "real-tls")
    (d / "tls").symlink_to(tmp_path / "real-tls")             # a symlinked tls dir is not followed
    env = dict(os.environ, CLAB="true", DOCKER="true")
    r = subprocess.run(["bash", str(DOWN), "--lab-dir", str(d)], env=env, capture_output=True, text=True)
    assert len(list((tmp_path / "real-tls").glob("*/keys/*eapi.key*"))) == 4 and "not removed" in r.stdout
    for bad in ("/", "//", "/."):
        r = subprocess.run(["bash", str(DOWN), "--lab-dir", bad], env=env, capture_output=True, text=True)
        assert r.returncode != 0
