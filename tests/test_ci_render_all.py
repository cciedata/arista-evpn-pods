"""scripts/ci_render_all.py: the rendered-config set of the main-branch build (offline fixtures, or every device of
Infrahub through its artifact target group)."""
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import ci_render_all as A  # noqa: E402

IHY = yaml.safe_load((ROOT / ".infrahub.yml").read_text())


def dev(name, *groups):
    return {"name": name, "groups": sorted(groups)}


def test_targets_by_artifact_group():
    devs = [dev("L1", "leaf-config-targets", "x"), dev("S1", "pod-spine-config-targets"), dev("H1", "other")]
    t, skipped = A.targets(devs, IHY)
    assert t == {"L1": "leaf_config", "S1": "pod_spine_config"} and skipped == ["H1"]


def test_two_config_groups_fail():
    with pytest.raises(ValueError, match="L1"):
        A.targets([dev("L1", "leaf-config-targets", "pod-spine-config-targets")], IHY)


def test_no_target_fails():
    with pytest.raises(ValueError, match="no device"):
        A.targets([dev("H1", "other")], IHY)


def test_offline_writes_every_fixture_render(tmp_path):
    n = A.offline(ROOT, tmp_path)
    files = sorted(p.name for p in tmp_path.glob("*.cfg"))
    assert n == len(files) == len(list((ROOT / "tests" / "fixtures").glob("config_*.json")))
    assert (tmp_path / "DC1-POD01-L1.cfg").read_text() == (ROOT / "tests/expected-configs/DC1-POD01-L1.cfg").read_text()


def test_infrahub_mode_renders_through_infrahubctl(tmp_path):
    calls = []

    def render(devs, branch, d, out, root):
        calls.append((dict(devs), branch))
        d.mkdir(parents=True, exist_ok=True)
        for n in devs:
            (d / f"{n}.cfg").write_text("x")
        return []
    devices = [dev("L1", "leaf-config-targets"), dev("H1", "other")]
    assert A.infrahub(devices, IHY, "main", tmp_path, render=render) == (1, ["H1"])
    assert calls == [({"L1": "leaf_config"}, "main")]
    with pytest.raises(ValueError, match="render failed"):
        A.infrahub(devices, IHY, "main", tmp_path, render=lambda *a: ["L1"])


def test_infrahub_mode_needs_infrahubctl_on_path(tmp_path, monkeypatch):
    """R8: the default render runs `infrahubctl`; without it on PATH the build fails before any render, naming it."""
    monkeypatch.setattr(A.shutil, "which", lambda name: None)
    with pytest.raises(ValueError, match="infrahubctl"):
        A.infrahub([dev("L1", "leaf-config-targets")], IHY, "main", tmp_path)
    monkeypatch.setattr(A.shutil, "which", lambda name: "/venv/bin/infrahubctl")
    calls = []
    monkeypatch.setattr("lab.fullab.ops_infrahub._render", lambda d, *a: calls.append(dict(d)) or [])
    assert A.infrahub([dev("L1", "leaf-config-targets")], IHY, "main", tmp_path) == (1, [])
    assert calls == [{"L1": "leaf_config"}]


def test_render_logs_stay_out_of_the_hashed_config_dir(tmp_path):
    """The Day-2 gate hashes the config dir; the infrahubctl log (run-dependent text) is written beside it, not in it."""
    seen = {}

    def render(devs, branch, d, out, root):
        seen["d"], seen["log"] = d, out
        return []
    A.infrahub([dev("L1", "leaf-config-targets")], IHY, "main", tmp_path / "intended", render=render)
    assert seen["d"] == tmp_path / "intended" and seen["log"] != seen["d"] and seen["log"].is_dir()
