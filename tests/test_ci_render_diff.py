"""scripts/ci_render_diff.py: offline rendered-diff report between two checkouts (PR base and head)."""
import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import ci_render_diff as R  # noqa: E402

IHY = """jinja2_transforms:
  - name: t_leaf
    query: q
    template_path: templates/leaf.j2
"""
TPL = "hostname {{ data.DcimDevice.edges[0].node.name.value }}\ninterface Ethernet1\n   description {{ data.d }}\nend"


def tree(root: Path, devices: dict[str, str], tpl: str = TPL) -> Path:
    (root / "templates").mkdir(parents=True)
    (root / "tests" / "fixtures").mkdir(parents=True)
    (root / ".infrahub.yml").write_text(IHY)
    (root / "templates" / "leaf.j2").write_text(tpl)
    for name, desc in devices.items():
        data = {"DcimDevice": {"edges": [{"node": {"name": {"value": name}}}]}, "d": desc}
        (root / "tests" / "fixtures" / f"config_{name}.json").write_text(json.dumps({"transform": "t_leaf", "data": data}))
    return root


def test_no_change_no_device(tmp_path):
    rep = R.compare(tree(tmp_path / "b", {"L1": "x", "L2": "y"}), tree(tmp_path / "h", {"L1": "x", "L2": "y"}))
    assert rep["changed"] == {} and rep["added"] == [] and rep["removed"] == [] and rep["rendered"] == 2


def test_fixture_change_reports_only_that_device(tmp_path):
    rep = R.compare(tree(tmp_path / "b", {"L1": "x", "L2": "y"}), tree(tmp_path / "h", {"L1": "x", "L2": "z"}))
    assert sorted(rep["changed"]) == ["L2"]
    rm, add = R.changed_lines(rep["changed"]["L2"])
    assert [ln.strip() for ln in rm] == ["description y"] and [ln.strip() for ln in add] == ["description z"]


def test_template_change_reports_every_device_of_the_transform(tmp_path):
    rep = R.compare(tree(tmp_path / "b", {"L1": "x", "L2": "y"}),
                    tree(tmp_path / "h", {"L1": "x", "L2": "y"}, TPL.replace("Ethernet1", "Ethernet2")))
    assert sorted(rep["changed"]) == ["L1", "L2"]


def test_added_and_removed_devices(tmp_path):
    rep = R.compare(tree(tmp_path / "b", {"L1": "x", "L2": "y"}), tree(tmp_path / "h", {"L1": "x", "L3": "y"}))
    assert rep["added"] == ["L3"] and rep["removed"] == ["L2"] and rep["changed"] == {}


def test_strict_undefined_fails_the_report(tmp_path):
    with pytest.raises(R.RenderError):
        R.compare(tree(tmp_path / "b", {"L1": "x"}), tree(tmp_path / "h", {"L1": "x"}, TPL + "\n{{ data.missing }}"))


def test_unknown_filter_fails(tmp_path):
    with pytest.raises(R.RenderError):
        R.compare(tree(tmp_path / "b", {"L1": "x"}), tree(tmp_path / "h", {"L1": "x"}, TPL + "\n{{ 'a' | tojson | xmlattr2 }}"))


def test_report_text_and_exit(tmp_path, capsys):
    b, h = tree(tmp_path / "b", {"L1": "x"}), tree(tmp_path / "h", {"L1": "q"})
    out = tmp_path / "out"
    assert R.main(["--base", str(b), "--head", str(h), "--out", str(out)]) == 0
    md = (out / "render-diff.md").read_text()
    assert "L1" in md and "+   description q" in md
    assert json.loads((out / "render-diff.json").read_text())["changed"] == ["L1"]
    bad = tree(tmp_path / "h2", {"L1": "x"}, TPL + "{{ nope }}")
    assert R.main(["--base", str(b), "--head", str(bad), "--out", str(out)]) == 1


def test_real_repo_against_itself_is_empty(tmp_path):
    """The repo's own fixtures render on both sides with the same harness rules; no device differs."""
    rep = R.compare(ROOT, ROOT)
    assert rep["rendered"] == len(list((ROOT / "tests" / "fixtures").glob("config_*.json"))) and rep["changed"] == {}


def test_real_repo_one_design_value_changes_every_render(tmp_path):
    head = tmp_path / "h"
    for p in (".infrahub.yml", "templates", "tests/fixtures"):
        src, dst = ROOT / p, head / p
        dst.parent.mkdir(parents=True, exist_ok=True)
        (shutil.copytree if src.is_dir() else shutil.copy)(src, dst)
    f = head / "tests" / "fixtures" / "config_DC1-POD01-L1.json"
    fx = json.loads(f.read_text())
    fx["data"]["FabricDesign"]["edges"][0]["node"]["anycast_gateway_mac"]["value"] = "0200.0000.00bb"
    f.write_text(json.dumps(fx))
    rep = R.compare(ROOT, head)
    assert list(rep["changed"]) == ["DC1-POD01-L1"]


# ---------------------------------------------------------------- fail closed
def empty_tree(root: Path) -> Path:
    tree(root, {})
    return root


def test_zero_renders_fail_closed(tmp_path):
    out = tmp_path / "out"
    full = tree(tmp_path / "f", {"L1": "x"})
    for b, h in ((empty_tree(tmp_path / "e1"), empty_tree(tmp_path / "e2")), (full, empty_tree(tmp_path / "e3")),
                 (empty_tree(tmp_path / "e4"), full)):
        assert R.main(["--base", str(b), "--head", str(h), "--out", str(out)]) == 1
        assert "FAIL" in (out / "render-diff.md").read_text()


def test_device_set_change_fails_unless_allowed(tmp_path):
    b, h = tree(tmp_path / "b", {"L1": "x", "L2": "y"}), tree(tmp_path / "h", {"L1": "x", "L3": "y"})
    out = tmp_path / "out"
    assert R.main(["--base", str(b), "--head", str(h), "--out", str(out)]) == 1
    md = (out / "render-diff.md").read_text()
    assert "FAIL" in md and "L3" in md and "L2" in md
    assert R.main(["--base", str(b), "--head", str(h), "--out", str(out), "--allow-set-change"]) == 0


def test_verdict_rules():
    ok = {"rendered": 2, "base_count": 2, "head_count": 2, "added": [], "removed": [], "changed": {}}
    assert R.verdict(ok, False) == []
    assert R.verdict({**ok, "base_count": 0}, True) and R.verdict({**ok, "head_count": 0}, True)
    assert R.verdict({**ok, "added": ["X"]}, False) and R.verdict({**ok, "added": ["X"]}, True) == []
