"""EVPN count targets (lab row MON-6) are the devices whose rendered config runs a BGP EVPN overlay.

Cause (seen in the lab): the evpn job kept every eAPI probe entry, so the DMZ switches (rendered without `router bgp`) were
scraped, `show bgp evpn ...` failed there and the exporter answered 500 (68/72 up). The device set comes from the
renders (lab.checks.intent.parse_config `overlay`), never a name or role list. Every rule has a negative control.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from lab.fullab import monitoring_rows as R
from monitoring import evpn, probes, render, targets
from monitoring import __main__ as CLI
from monitoring.design import parse_design
from tests.test_ansible_monitoring import (TASKS, devices, flag_env, load, operator_inputs, rendered, role_vars,
                                           task_named, walk)
from tests.test_monitoring import OOB, SENTINEL, reply_for

CONFIGS = Path(__file__).resolve().parent / "expected-configs"  # the repo's golden renders


@pytest.fixture(scope="module")
def sentinel():
    return parse_design(reply_for(SENTINEL, OOB))


def golden(name: str) -> str:
    return (CONFIGS / f"{name}.cfg").read_text()


# ---------------------------------------------------------------- the overlay rule, on the repo's renders
def test_overlay_rule_on_the_golden_renders():
    got = {p.stem: evpn.runs_evpn_overlay(p.read_text()) for p in sorted(CONFIGS.glob("*.cfg"))}
    no_overlay = sorted(n for n, v in got.items() if not v)
    # the DMZ render has no router bgp; the edge render has BGP (ISP, TRANSIT) but no EVPN address family
    assert no_overlay == ["DC1-BORDER-DMZ1", "DC1-BORDER-EDGE1", "DC2-BORDER-DMZ1", "DC2-BORDER-EDGE1"]
    assert "router bgp" not in golden("DC1-BORDER-DMZ1") and "router bgp" in golden("DC1-BORDER-EDGE1")
    assert len(got) - len(no_overlay) == 28


def test_overlay_rule_needs_an_activated_evpn_peer():  # negative controls
    leaf = golden("DC1-POD01-L1")
    assert evpn.runs_evpn_overlay(leaf)
    no_activate = "\n".join(x for x in leaf.splitlines() if not re.match(r"^\s+neighbor \S+ activate$", x))
    assert not evpn.runs_evpn_overlay(no_activate)
    no_bgp = re.sub(r"(?ms)^router bgp .*?(?=^\S)", "", leaf)
    assert "address-family evpn" not in no_bgp and not evpn.runs_evpn_overlay(no_bgp)


def test_overlay_devices_refuses_a_device_without_a_render():  # negative control
    cfg = {"A": golden("DC1-POD01-L1"), "B": golden("DC1-BORDER-DMZ1")}
    assert evpn.overlay_devices(["A", "B"], cfg) == {"A"}
    with pytest.raises(targets.TargetsError, match="no rendered config"):
        evpn.overlay_devices(["A", "B", "C"], cfg)


# ---------------------------------------------------------------- probe targets mark and the scrape job
def sd_for(d: dict, overlay: set[str]) -> list[dict]:
    return evpn.mark_targets(probes.probe_targets(targets.monitored_devices(devices(d), d), d), d, overlay)


def test_mark_targets_marks_only_the_eapi_entries_of_overlay_devices(sentinel):
    sd = sd_for(sentinel, {"DC1-L1", "DC1-S1"})
    marked = [(x["labels"]["__param_module"], x["labels"]["source"]) for x in sd if evpn.OVERLAY_LABEL in x["labels"]]
    assert sorted(marked) == [("qapi", "DC1-L1"), ("qapi", "DC1-S1")]
    plain = probes.probe_targets(targets.monitored_devices(devices(sentinel), sentinel), sentinel)
    assert [x["targets"] for x in sd] == [x["targets"] for x in plain]  # nothing dropped


def test_mark_targets_refusals(sentinel):  # negative controls
    plain = probes.probe_targets(targets.monitored_devices(devices(sentinel), sentinel), sentinel)
    with pytest.raises(targets.TargetsError, match="no monitored device"):
        evpn.mark_targets(plain, sentinel, set())
    with pytest.raises(targets.TargetsError, match="without a 'qapi' probe entry"):
        evpn.mark_targets(plain, sentinel, {"DC1-L1", "NOT-MONITORED"})


def kept(job: dict, sd: list[dict]) -> set[str]:
    """Sources Prometheus keeps for a job: every `keep` relabel (source labels joined by ';', anchored regex)."""
    keeps = [r for r in job["relabel_configs"] if r.get("action") == "keep"]
    return {x["labels"]["source"] for x in sd for _ in x["targets"]
            if all(re.fullmatch(r["regex"], ";".join(x["labels"].get(s, "") for s in r["source_labels"]))
                   for r in keeps)}


def test_evpn_job_scrapes_only_overlay_devices(sentinel):
    job = next(j for j in yaml.safe_load(render.render_all(sentinel, "QS1")["prometheus.yml"])["scrape_configs"]
               if j["job_name"] == sentinel["monitoring_evpn_counts"]["job_name"])
    assert kept(job, sd_for(sentinel, {"DC1-L1", "DC1-S1"})) == {"DC1-L1", "DC1-S1"}
    # the probe jobs still probe every device (the mark never removes a blackbox target)
    for pj in probes.scrape_configs(sentinel, "x:1"):
        assert len(kept(pj, sd_for(sentinel, {"DC1-L1"}))) == 5


# ---------------------------------------------------------------- the role: shape assert and post-check
def files_with(d: dict, overlay: set[str] | None) -> dict[str, str]:
    files = rendered(d, "QS1", devices(d))
    sd = probes.probe_targets(targets.monitored_devices(devices(d), d), d)
    files["/r/probe-targets.yml"] = yaml.safe_dump(sd if overlay is None else evpn.mark_targets(sd, d, overlay))
    return files


def evpn_shape(v: dict, files: dict[str, str]) -> bool:
    shape = next(t for t in walk(load(TASKS)) if str(t.get("name", "")).startswith("Refuse rendered files"))
    env = flag_env(files)
    return all(bool(env.compile_expression(x)(**v)) for x in shape["ansible.builtin.assert"]["that"] if "evpn" in x)


def test_role_counts_only_overlay_devices(sentinel):
    files = files_with(sentinel, {"DC1-L1", "DC1-L2", "DC1-S1", "DC2-L1"})
    v = role_vars(operator_inputs(design=sentinel), files)
    assert int(v["monitoring_stack_evpn_target_count"]) == 4 and int(v["monitoring_stack_target_count"]) == 5
    assert evpn_shape(v, files)


def test_role_refuses_unmarked_probe_targets(sentinel):  # negative control: a targets file from before the fix
    files = files_with(sentinel, None)
    assert not evpn_shape(role_vars(operator_inputs(design=sentinel), files), files)


def test_post_check_still_needs_every_overlay_target_up(sentinel):  # not loosened
    files = files_with(sentinel, {"DC1-L1", "DC1-L2", "DC1-S1", "DC2-L1"})
    v = role_vars(operator_inputs(design=sentinel), files)
    until = " ".join(str(task_named("Wait for every EVPN count target to be loaded and up")["until"]).split())
    env = flag_env(files)

    def run(*health):
        act = [{"scrapePool": v["monitoring_stack_evpn_job"], "health": h} for h in health]
        r = {"rc": 0, "stdout": json.dumps({"data": {"activeTargets": act}})}
        return bool(env.compile_expression(until)(**{**v, "monitoring_stack_live_targets": True,
                                                       "monitoring_stack_evpn_reply": r}))
    assert run("up", "up", "up", "up")
    assert not run("up", "up", "up", "down") and not run("up", "up", "up")


# ---------------------------------------------------------------- the targets command and MON-6
def cli_env(monkeypatch, d):
    monkeypatch.setattr(CLI.targets, "sdk_client", lambda *a: object())
    monkeypatch.setattr(CLI.targets, "fetch_design_reply", lambda *a: {})
    monkeypatch.setattr(CLI, "parse_design", lambda reply: d)
    monkeypatch.setattr(CLI.targets, "fetch_devices", lambda *a: devices(d))


def test_targets_command_marks_from_the_renders(sentinel, tmp_path, monkeypatch):
    cli_env(monkeypatch, sentinel)
    cfg = tmp_path / "renders"
    cfg.mkdir()
    for n in ("DC1-L1", "DC1-L2", "DC1-S1", "DC1-SS1", "DC2-L1"):
        (cfg / f"{n}.cfg").write_text(golden("DC1-BORDER-DMZ1" if n == "DC1-L2" else "DC1-POD01-L1"))
    base = ["targets", "--address", "x", "--token-env", "T", "--branch", "b", "--design", "d",
            "--out", str(tmp_path / "t.yaml"), "--probe-out", str(tmp_path / "p.yml")]
    assert CLI.main(base + ["--configs-dir", str(cfg)]) == 0
    sd = yaml.safe_load((tmp_path / "p.yml").read_text())
    assert sorted(x["labels"]["source"] for x in sd if evpn.OVERLAY_LABEL in x["labels"]) == \
        ["DC1-L1", "DC1-S1", "DC1-SS1", "DC2-L1"]
    assert CLI.main(base) == 1  # negative control: no renders, no probe targets file guessed
    (cfg / "DC2-L1.cfg").unlink()
    assert CLI.main(base + ["--configs-dir", str(cfg)]) == 1  # negative control: a monitored device without a render


def test_mon6_targets_are_exactly_the_overlay_devices(sentinel):
    sd = sd_for(sentinel, {"DC1-L1", "DC1-S1"})
    assert R.mon6_target_problems(sd, sentinel, {"DC1-L1", "DC1-S1"}) == []
    assert R.mon6_target_problems(sd, sentinel, {"DC1-L1"}) == [
        "evpn target without an EVPN overlay in its render: DC1-S1"]
    assert R.mon6_target_problems(sd, sentinel, {"DC1-L1", "DC1-S1", "DC2-L1"}) == ["not an evpn target: DC2-L1"]
