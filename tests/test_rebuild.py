"""Offline tests for scripts/rebuild.py."""
import importlib.util
import sys
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("rebuild", Path(__file__).parent.parent / "scripts" / "rebuild.py")
rb = importlib.util.module_from_spec(spec)
sys.modules["rebuild"] = rb
spec.loader.exec_module(rb)

SAMPLE = """
schemas: [schemas/a, schemas/b.yml]
objects: [objects/]
generator_definitions:
  - name: gen_one
artifact_definitions:
  - name: art_one
    transformation: tr_one
"""
TOKEN = "SECRET-TOKEN-VALUE"


def repo(tmp_path, infra=SAMPLE, project="arista-pods"):
    (tmp_path / ".infrahub.yml").write_text(infra)
    (tmp_path / "docker-compose.yml").write_text(f"name: {project}\nservices: {{}}\n")
    return tmp_path


def test_plan_order(tmp_path):
    names = [s.name for s in rb.build_steps(repo(tmp_path))]
    assert names == ["schema load", "objects objects/", "generator gen_one",
                     "render art_one"]


def test_plan_without_generators_is_schema_and_objects_only(tmp_path):
    names = [s.name for s in rb.build_steps(repo(tmp_path, "schemas: [s]\nobjects: [o]\n"))]
    assert names == ["schema load", "objects o"]


def test_reset_allowed_for_expected_project(tmp_path):
    rb.check_reset_allowed(repo(tmp_path))


def test_reset_refused_for_other_project(tmp_path):  # negative control
    with pytest.raises(rb.RebuildError, match="refusing --reset"):
        rb.check_reset_allowed(repo(tmp_path, project="other"))


def test_run_reset_refused_before_any_command(tmp_path, monkeypatch):  # negative control
    monkeypatch.setenv("TOK", TOKEN)
    r = repo(tmp_path, project="other")
    code = rb.main(["run", "--repo", str(r), "--address", "http://x", "--token-env", "TOK", "--wait", "1",
                    "--timeout", "5", "--baselines", str(tmp_path), "--out", str(tmp_path / "o"), "--log-dir", str(tmp_path / "l"), "--reset"])
    assert code == 1 and not list((tmp_path / "l").iterdir())


def test_compare_identical(tmp_path):
    for d in ("r", "b"):
        (tmp_path / d).mkdir()
        (tmp_path / d / "x.txt").write_bytes(b"a")
    assert rb.compare_dirs(tmp_path / "r", tmp_path / "b") == {"added": [], "missing": [], "changed": []}
    assert rb.main(["compare", "--rendered", str(tmp_path / "r"), "--baselines", str(tmp_path / "b")]) == 0


@pytest.mark.parametrize("case", ["added", "missing", "changed"])
def test_compare_detects_each_difference(tmp_path, case):  # negative controls
    r, b = tmp_path / "r", tmp_path / "b"
    r.mkdir()
    b.mkdir()
    (r / "same").write_bytes(b"1")
    (b / "same").write_bytes(b"1")
    if case == "added":
        (r / "new").write_bytes(b"1")
    elif case == "missing":
        (b / "gone").write_bytes(b"1")
    else:
        (r / "same").write_bytes(b"2")
    d = rb.compare_dirs(r, b)
    assert d[case] and sum(len(v) for v in d.values()) == 1
    assert rb.main(["compare", "--rendered", str(r), "--baselines", str(b)]) == 1


def test_failing_step_stops_with_message(tmp_path):  # negative control
    with pytest.raises(rb.RebuildError, match="exit 3"):
        rb.Runner(tmp_path / "logs", 30).run("boom", ["sh", "-c", "exit 3"])


def test_token_never_logged(tmp_path):
    runner = rb.Runner(tmp_path / "logs", 30, token=TOKEN)
    runner.run("ok", ["true"])
    assert all(TOKEN not in p.read_text() for p in (tmp_path / "logs").iterdir())


def test_token_on_command_line_is_refused(tmp_path):  # negative control
    runner = rb.Runner(tmp_path / "logs", 30, token=TOKEN)
    with pytest.raises(rb.RebuildError, match="token"):
        runner.run("leak", ["echo", TOKEN])
    assert not list((tmp_path / "logs").iterdir())


def test_schemas_loaded_in_one_call(tmp_path):
    s = rb.build_steps(repo(tmp_path), 7)[0]
    assert s.cmd == ["infrahubctl", "schema", "load", "schemas/a", "schemas/b.yml", "--wait", "7"]


def test_compose_argv_exact_and_ignores_env(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPOSE_FILE", "/elsewhere.yml")
    assert rb.compose_cmd(tmp_path, "down", "-v") == [
        "docker", "compose", "-f", str(tmp_path / "docker-compose.yml"), "-p", "arista-pods", "down", "-v"]


def test_render_and_generator_argv(tmp_path):
    steps = {s.name: s.cmd for s in rb.build_steps(repo(tmp_path), 1, tmp_path / "o")}
    assert steps["render art_one"] == ["infrahubctl", "render", "tr_one", "--branch", "main",
                                       "--out", str(tmp_path / "o" / "art_one.txt")]
    assert steps["generator gen_one"] == ["infrahubctl", "generator", "gen_one", "--branch", "main",
                                          "--path", str(tmp_path)]


def test_timeout_becomes_rebuild_error(tmp_path):  # negative control
    with pytest.raises(rb.RebuildError, match="timed out"):
        rb.Runner(tmp_path / "logs", 1).run("slow", ["sleep", "5"])


def test_token_redacted_from_child_output(tmp_path):  # negative control: raw output holds the token
    runner = rb.Runner(tmp_path / "logs", 30, token=TOKEN)
    runner.run("echo", ["sh", "-c", f"echo {TOKEN[:6]}$(echo {TOKEN[6:]})"])
    text = next((tmp_path / "logs").iterdir()).read_text()
    assert TOKEN not in text and "[REDACTED]" in text


def test_compare_missing_dir_and_empty_baselines(tmp_path):  # negative controls
    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "x").write_bytes(b"1")
    (tmp_path / "b").mkdir()
    assert rb.main(["compare", "--rendered", str(tmp_path / "r"), "--baselines", str(tmp_path / "b")]) == 1
    assert rb.main(["compare", "--rendered", str(tmp_path / "r"), "--baselines", str(tmp_path / "nope")]) == 1
    assert rb.main(["compare", "--rendered", str(tmp_path / "nope"), "--baselines", str(tmp_path / "r")]) == 1


def test_run_refuses_nonempty_out(tmp_path, monkeypatch):  # negative control
    monkeypatch.setenv("TOK", TOKEN)
    (tmp_path / "o").mkdir()
    (tmp_path / "o" / "stale").write_text("x")
    code = rb.main(["run", "--repo", str(repo(tmp_path)), "--address", "http://x", "--token-env", "TOK",
                    "--wait", "1", "--timeout", "5", "--baselines", str(tmp_path), "--out", str(tmp_path / "o"),
                    "--log-dir", str(tmp_path / "l")])
    assert code == 1 and not (tmp_path / "l").exists()


def test_run_calls_compare_last(tmp_path, monkeypatch):
    monkeypatch.setenv("TOK", TOKEN)
    monkeypatch.setattr(rb.Runner, "run", lambda self, name, cmd, cwd=None: None)
    seen = []
    monkeypatch.setattr(rb, "do_compare", lambda r, b: seen.append((r, b)) or 0)
    code = rb.main(["run", "--repo", str(repo(tmp_path)), "--address", "http://x", "--token-env", "TOK",
                    "--wait", "1", "--timeout", "5", "--baselines", str(tmp_path / "b"),
                    "--out", str(tmp_path / "o"), "--log-dir", str(tmp_path / "l")])
    assert code == 0 and seen == [(tmp_path / "o", tmp_path / "b")]


def test_generators_run_per_target_object_of_the_real_repo():
    """Each generator runs once per object of its target group (member_of_groups in objects/), with its parameter."""
    root = Path(__file__).parent.parent
    gens = [s.cmd for s in rb.build_steps(root) if s.name.startswith("generator ")]
    assert [c[2:4] for c in gens] == [
        ["pod_central", "pod=DC1-BORDER"], ["pod_central", "pod=DC2-BORDER"],
        ["pod_site", "pod=DC1-POD01"], ["pod_site", "pod=DC1-POD02"], ["pod_site", "pod=DC2-POD01"],
        ["config_targets", "design=global"]]
    assert all(c[4:] == ["--branch", "main", "--path", str(root)] for c in gens)


def test_generator_with_parameter_and_no_target_object_fails(tmp_path):  # negative control
    infra = """
objects: [objects/]
generator_definitions:
  - name: gen_one
    targets: grp
    parameters: {pod: name__value}
"""
    (tmp_path / "objects").mkdir()
    (tmp_path / "objects" / "a.yml").write_text(
        "apiVersion: infrahub.app/v1\nkind: Object\nspec:\n  kind: X\n  data:\n    - {name: p1, member_of_groups: [other]}\n")
    with pytest.raises(rb.RebuildError, match="gen_one"):
        rb.build_steps(repo(tmp_path, infra))
    (tmp_path / "objects" / "a.yml").write_text(
        "apiVersion: infrahub.app/v1\nkind: Object\nspec:\n  kind: X\n  data:\n    - {name: p1, member_of_groups: [grp]}\n")
    assert [s.cmd[3] for s in rb.build_steps(repo(tmp_path, infra)) if s.name.startswith("generator")] == ["pod=p1"]


def test_renders_run_per_member_of_the_target_group_of_the_real_repo(tmp_path):
    """Each artifact definition renders once per member of its target group, device=<name>, one <name>.cfg each."""
    root = Path(__file__).parent.parent
    renders = [s for s in rb.build_steps(root, 1, tmp_path) if s.name.startswith("render ")]
    leaf = next(s for s in renders if s.name == "render leaf_config")
    assert leaf.group == "leaf-config-targets" and "device=<each member of leaf-config-targets>" in leaf.cmd
    members = {"leaf-config-targets": ["DC1-POD01-L2", "DC1-POD01-L1"], "pod-spine-config-targets": ["DC1-POD01-S1"]}
    got = rb.expand_renders([leaf, next(s for s in renders if s.name == "render pod_spine_config")], members, tmp_path)
    assert [s.cmd for s in got] == [
        ["infrahubctl", "render", "leaf_config", "device=DC1-POD01-L1", "--branch", "main", "--out",
         str(tmp_path / "DC1-POD01-L1.cfg")],
        ["infrahubctl", "render", "leaf_config", "device=DC1-POD01-L2", "--branch", "main", "--out",
         str(tmp_path / "DC1-POD01-L2.cfg")],
        ["infrahubctl", "render", "pod_spine_config", "device=DC1-POD01-S1", "--branch", "main", "--out",
         str(tmp_path / "DC1-POD01-S1.cfg")]]


def test_render_group_without_member_fails(tmp_path):  # negative control
    root = Path(__file__).parent.parent
    leaf = next(s for s in rb.build_steps(root, 1, tmp_path) if s.name == "render leaf_config")
    with pytest.raises(rb.RebuildError, match="leaf-config-targets"):
        rb.expand_renders([leaf], {"leaf-config-targets": []}, tmp_path)


def test_group_members_from_device_groups():
    devs = [{"name": "B", "groups": ["g1", "x"]}, {"name": "A", "groups": ["g1"]}, {"name": "C", "groups": ["g2"]}]
    assert rb.group_members(devs, ["g1", "g2", "g3"]) == {"g1": ["A", "B"], "g2": ["C"], "g3": []}
