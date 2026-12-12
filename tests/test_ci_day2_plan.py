"""scripts/ci_day2_plan.py: Day-2 deploy plan from FabricDesign, and the approval gate that fails closed."""
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import ci_day2_plan as P  # noqa: E402

from lab.day2.nornir_run import load_waves_file  # noqa: E402

DESIGN = {"day2_session_prefix": "day2", "day2_commit_timer": "00:05:00", "eapi_protocol": "https",
          "day2_waves": [["role__leaf&pod__dc1-pod01"], ["role__leaf"], ["role__pod-spine"], ["role__super-spine"]],
          "day2_max_workers": 8, "day2_eapi_timeout_s": 60, "day2_canary_count": 1,
          "eapi_certificate_min_valid_days": 14}


def test_plan_from_design(tmp_path):
    plan = P.plan(DESIGN)
    assert plan["session_prefix"] == "day2" and plan["commit_timer"] == "00:05:00" and plan["scheme"] == "https"
    assert plan["max_workers"] == 8 and plan["timeout"] == 60 and plan["waves"] == DESIGN["day2_waves"]
    P.write_plan(plan, tmp_path)
    assert load_waves_file(tmp_path / "waves.yml") == DESIGN["day2_waves"]       # the runner's own loader accepts it
    out = (tmp_path / "plan.env").read_text().splitlines()
    assert "session_prefix=day2" in out and "commit_timer=00:05:00" in out and "max_workers=8" in out


@pytest.mark.parametrize("key", sorted(P.DESIGN_KEYS))
def test_every_design_key_is_required(key):
    d = {k: v for k, v in DESIGN.items() if k != key}
    with pytest.raises(P.PlanError, match=key):
        P.plan(d)


@pytest.mark.parametrize("key,bad", [("day2_commit_timer", "5m"), ("day2_commit_timer", "00:00:00"),
                                     ("day2_session_prefix", "day 2"), ("day2_waves", []), ("day2_waves", [[]]),
                                     ("day2_waves", [["role__leaf"], "x"]), ("day2_max_workers", 0),
                                     ("day2_max_workers", True), ("day2_eapi_timeout_s", -1), ("eapi_protocol", "ftp")])
def test_bad_design_values_fail(key, bad):
    with pytest.raises(P.PlanError):
        P.plan({**DESIGN, key: bad})


def test_no_defaults_in_the_helper():
    """No design value is hardcoded: the plan of another design carries that design's values."""
    other = {**DESIGN, "day2_commit_timer": "00:09:30", "day2_max_workers": 3, "day2_waves": [["role__dci"]]}
    p = P.plan(other)
    assert (p["commit_timer"], p["max_workers"], p["waves"]) == ("00:09:30", 3, [["role__dci"]])


def test_site_waves_intersect_every_expression():
    w = P.site_waves([["role__leaf&pod__dc1-pod01"], ["role__leaf", "role__border-leaf"]], "DC1")
    assert w == [["role__leaf&pod__dc1-pod01&site__dc1"], ["role__leaf&site__dc1", "role__border-leaf&site__dc1"]]


def test_design_from_node_reads_attributes():
    class A:
        def __init__(self, v):
            self.value = v

    class N:
        day2_session_prefix, day2_commit_timer, eapi_protocol = A("day2"), A("00:05:00"), A("https")
    d = P.design_from_node(N())
    assert d["day2_session_prefix"] == "day2" and d["day2_waves"] is None       # missing attribute -> None -> plan fails
    with pytest.raises(P.PlanError, match="day2_waves"):
        P.plan(d)


# ---------------------------------------------------------------- the approval gate (no paid GitHub feature)
SHA = "a" * 64
C1, C2 = "1" * 40, "2" * 40                     # two commit SHAs
GATE_ENV = {"GITHUB_SHA": C1, "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_ACTOR": "owner1",
            "GITHUB_TRIGGERING_ACTOR": "owner1", "DAY2_APPROVERS": "owner1, lead2", "APPROVE_PLAN": SHA}


def plan_dirs(tmp_path):
    a, b = tmp_path / "day2-plan", tmp_path / "intended"
    (a / "sub").mkdir(parents=True)
    b.mkdir()
    (a / "plan.json").write_text("{}")
    (a / "sub" / "w.yml").write_text("waves: []")
    (b / "L1.cfg").write_text("hostname L1")
    return [a, b]


def test_digest_is_stable_and_covers_every_byte_and_name(tmp_path):
    dirs = plan_dirs(tmp_path)
    d1 = P.plan_digest(dirs, C1)
    assert re.fullmatch(r"[0-9a-f]{64}", d1) and P.plan_digest(dirs, C1) == d1
    (dirs[1] / "L1.cfg").write_text("hostname L1 ")
    d2 = P.plan_digest(dirs, C1)
    assert d2 != d1
    (dirs[1] / "L1.cfg").rename(dirs[1] / "L2.cfg")
    assert P.plan_digest(dirs, C1) != d2
    (dirs[1] / "L3.cfg").write_text("x")
    assert P.plan_digest(dirs, C1) not in (d1, d2)


def test_digest_of_an_empty_or_missing_dir_fails(tmp_path):
    (tmp_path / "e").mkdir()
    for d in (tmp_path / "e", tmp_path / "missing"):
        with pytest.raises(P.PlanError):
            P.plan_digest([d], C1)


def test_gate_passes_for_an_approver_with_the_plan_digest():
    ok, why = P.gate(GATE_ENV, SHA)
    assert ok, why


@pytest.mark.parametrize("change", [
    {"GITHUB_EVENT_NAME": "push"}, {"GITHUB_EVENT_NAME": "pull_request"}, {"GITHUB_EVENT_NAME": None},
    {"GITHUB_REF": "refs/heads/feature"}, {"GITHUB_REF": None},
    {"DAY2_APPROVERS": ""}, {"DAY2_APPROVERS": None}, {"DAY2_APPROVERS": " , "},
    {"GITHUB_ACTOR": "intruder"}, {"GITHUB_TRIGGERING_ACTOR": "intruder"}, {"GITHUB_ACTOR": None},
    {"GITHUB_ACTOR": "Owner1x"}, {"DAY2_APPROVERS": "owner"},
    {"APPROVE_PLAN": ""}, {"APPROVE_PLAN": None}, {"APPROVE_PLAN": "b" * 64}, {"APPROVE_PLAN": "A" * 64},
    {"APPROVE_PLAN": SHA[:63]}, {"APPROVE_PLAN": SHA + " "},
])
def test_gate_fails_closed(change):
    env = {k: v for k, v in {**GATE_ENV, **change}.items() if v is not None}
    ok, why = P.gate(env, SHA)
    assert not ok and why


def test_gate_fails_without_a_digest():
    assert not P.gate(GATE_ENV, "")[0] and not P.gate(GATE_ENV, None)[0]


def test_gate_does_not_trust_the_environment_variable_alone():
    """DAY2_GATE (an environment variable) is no approval: a private repo on Free/Pro/Team has no required reviewers."""
    env = {**GATE_ENV, "DAY2_GATE": "day2-push", "APPROVE_PLAN": ""}
    assert not P.gate(env, SHA)[0]


def test_gate_cli_recomputes_the_digest_from_the_files(tmp_path, monkeypatch, capsys):
    dirs = plan_dirs(tmp_path)
    for k, v in {**GATE_ENV, "APPROVE_PLAN": P.plan_digest(dirs, C1)}.items():
        monkeypatch.setenv(k, v)
    args = ["gate", "--dir", str(dirs[0]), "--dir", str(dirs[1])]
    assert P.main(args) == 0
    (dirs[1] / "L1.cfg").write_text("changed after the approval")
    assert P.main(args) == 1
    assert "FAIL" in capsys.readouterr().out


def test_digest_cli_prints_and_writes(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("GITHUB_SHA", C1)
    dirs = plan_dirs(tmp_path)
    out = tmp_path / "digest.txt"
    assert P.main(["digest", "--dir", str(dirs[0]), "--dir", str(dirs[1]), "--out", str(out)]) == 0
    assert out.read_text().strip() == P.plan_digest(dirs, C1) and P.plan_digest(dirs, C1) in capsys.readouterr().out
    assert P.main(["digest", "--dir", str(tmp_path / "missing"), "--out", str(out)]) == 1


def test_plan_cli_fails_closed_on_missing_keys(tmp_path):
    f = tmp_path / "design.yml"
    f.write_text(yaml.safe_dump({k: v for k, v in DESIGN.items() if k != "day2_waves"}))
    assert P.main(["plan", "--design", str(f), "--out", str(tmp_path / "o")]) == 1
    assert not (tmp_path / "o" / "waves.yml").exists()
    f.write_text(yaml.safe_dump(DESIGN))
    assert P.main(["plan", "--design", str(f), "--out", str(tmp_path / "o")]) == 0
    assert (tmp_path / "o" / "waves.yml").is_file()


def test_per_site_wave_files(tmp_path):
    P.write_plan(P.plan(DESIGN), tmp_path, ["DC1", "DC2"])
    assert (tmp_path / "sites.txt").read_text() == "DC1\nDC2\n"
    assert load_waves_file(tmp_path / "waves-DC2.yml")[0] == ["role__leaf&pod__dc1-pod01&site__dc2"]
    with pytest.raises(P.PlanError):
        P.write_plan(P.plan(DESIGN), tmp_path, ["DC1; rm"])


# ---------------------------------------------------------------- the FabricDesign object carries the Day-2 values
OBJECTS = ROOT / "objects" / "07-design.yml"


def test_object_file_plan_passes():
    """objects/07-design.yml (what a load puts into Infrahub) holds every DESIGN_KEY and the plan accepts it."""
    d = P.design_from_objects(OBJECTS)
    assert [k for k in P.DESIGN_KEYS if d.get(k) is None] == []
    p = P.plan(d)
    assert p["waves"] == d["day2_waves"] and p["max_workers"] == d["day2_max_workers"]


def test_object_values_are_what_ops1_pushed_with():
    """The values OPS-1 used on the 72-switch lab push (lab/fullab/ops_lab.yml waves.roles in order, max_workers,
    push_cli_timeout_s), as nornir-infrahub role groups (slugify: _ -> -)."""
    import lab.fullab.ops as O
    lab = O.load_lab()
    d = P.design_from_objects(OBJECTS)
    assert d["day2_waves"] == [[f"role__{r.replace('_', '-')}" for r in rs] for rs in lab["waves"]["roles"]]
    assert d["day2_max_workers"] == lab["max_workers"]
    assert d["day2_eapi_timeout_s"] == lab["push_cli_timeout_s"]
    assert lab["waves"]["canary"] is True and d["day2_canary_count"] == 1      # ops_lab.yml:7, ops.py:116-117


def test_object_file_without_the_day2_keys_fails_closed(tmp_path):
    doc = [x for x in yaml.safe_load_all(OBJECTS.read_text()) if x]
    for x in doc:
        for o in x["spec"]["data"]:
            for k in ("day2_waves", "day2_max_workers", "day2_eapi_timeout_s", "day2_canary_count"):
                o.pop(k, None)
    f = tmp_path / "design.yml"
    f.write_text(yaml.safe_dump_all(doc))
    with pytest.raises(P.PlanError, match="day2_waves"):
        P.plan(P.design_from_objects(f))
    f.write_text("spec: {kind: Other, data: []}\n")
    with pytest.raises(P.PlanError, match="exactly 1"):
        P.design_from_objects(f)


def test_schema_declares_the_day2_keys():
    s = yaml.safe_load((ROOT / "schemas" / "design.yml").read_text())
    attrs = {a["name"]: a for n in s["nodes"] if n["name"] == "Design" for a in n["attributes"]}
    assert {k: attrs[k]["kind"] for k in ("day2_waves", "day2_max_workers", "day2_eapi_timeout_s", "day2_canary_count")} == \
        {"day2_waves": "JSON", "day2_max_workers": "Number", "day2_eapi_timeout_s": "Number", "day2_canary_count": "Number"}
    assert all(attrs[k]["optional"] is True and "default_value" not in attrs[k] for k in P.DESIGN_KEYS)


# ---------------------------------------------------------------- canary wave (OPS-1 shape)
def test_canary_count_is_required():
    with pytest.raises(P.PlanError, match="day2_canary_count"):
        P.plan({k: v for k, v in {**DESIGN, "day2_canary_count": 1}.items() if k != "day2_canary_count"})
    for bad in (-1, True, "1"):
        with pytest.raises(P.PlanError):
            P.plan({**DESIGN, "day2_canary_count": bad})
    assert P.plan({**DESIGN, "day2_canary_count": 1})["canary_count"] == 1


def test_canary_split_follows_the_ops1_rule():
    """lab/fullab/ops.py plan_waves: the first node (name order) of the first wave alone, removed from that wave."""
    assert P.canary_waves([["l2", "l1", "l3"], ["s1"]], 1) == [["l1"], ["l2", "l3"], ["s1"]]
    assert P.canary_waves([["l2", "l1", "l3"], ["s1"]], 2) == [["l1", "l2"], ["l3"], ["s1"]]
    assert P.canary_waves([["l1"], ["s1"]], 1) == [["l1"], ["s1"]]          # a one-node first wave stays as it is
    assert P.canary_waves([["l1", "l2"]], 0) == [["l1", "l2"]]


def test_canary_split_matches_ops_plan_waves():
    import lab.fullab.ops as O
    lab = O.load_lab()
    topo = {"nodes": [{"name": n, "kind": O.CEOS, "groups": {"role": r}} for n, r in
                      [("L3", "leaf"), ("L1", "leaf"), ("L2", "leaf"), ("S1", "pod_spine"), ("SS1", "super_spine")]]}
    unsplit = O.plan_waves(topo, {**lab, "waves": {**lab["waves"], "canary": False}})
    assert P.canary_waves(unsplit, P.design_from_objects(OBJECTS)["day2_canary_count"]) == O.plan_waves(topo, lab)


def test_resolved_waves_are_host_expressions_with_the_canary(tmp_path):
    from lab.day2.inventory import Inventory
    inv = Inventory(hosts={n: f"10.0.0.{i}" for i, n in enumerate(["L2", "L1", "S1", "X1"])},
                    groups={"role__leaf": ["L1", "L2"], "role__pod-spine": ["S1"], "site__dc1": ["L1", "L2", "S1"],
                            "site__dc2": ["X1"]})
    w = P.resolve([["role__leaf&site__dc1"], ["role__pod-spine&site__dc1"]], P.with_host_groups(inv), 1)
    assert w == [["host__L1"], ["host__L2"], ["host__S1"]]
    from lab.day2.inventory import expand_waves
    assert expand_waves(w, inv) == [["L1"], ["L2"], ["S1"]]               # the runner's own expansion accepts them


def test_push_runs_nornir_run_with_host_groups(monkeypatch):
    from lab.day2 import nornir_run as N
    from lab.day2.inventory import Inventory
    seen = {}

    def fake_run(a, loader=None, **kw):
        seen["inv"] = loader({})
        seen["waves"] = a.waves
        return 0
    monkeypatch.setattr(N, "run", fake_run)
    monkeypatch.setattr("lab.day2.inventory.load_inventory", lambda o: Inventory(hosts={"L1": "x"}, groups={}))
    args = ["--waves", "w.yml", "--intended-dir", "i", "--session-prefix", "p", "--commit-timer", "00:05:00",
            "--max-workers", "1", "--infrahub-url", "u", "--branch", "main", "--token-env", "T", "--defaults-file",
            "d", "--group-file", "g", "--scheme", "https", "--timeout", "5"]
    assert P.main(["push", "--", *args]) == 0
    assert seen["inv"].groups == {"host__L1": ["L1"]} and seen["waves"] == "w.yml"
    assert N.run is fake_run                                                     # restored after the call


# ---------------------------------------------------------------- the digest binds the commit
def test_same_plan_other_commit_has_another_digest(tmp_path):
    dirs = plan_dirs(tmp_path)
    assert P.plan_digest(dirs, C1) != P.plan_digest(dirs, C2)


@pytest.mark.parametrize("bad", ["", None, "1" * 39, "G" * 40, "1" * 64])
def test_digest_needs_a_commit_sha(tmp_path, bad):
    with pytest.raises(P.PlanError, match="commit"):
        P.plan_digest(plan_dirs(tmp_path), bad)


def test_gate_refuses_the_same_plan_on_another_commit(tmp_path, monkeypatch, capsys):
    """Approved on C1; main moved to C2 that renders the same plan: the dispatch run on C2 is refused."""
    dirs = plan_dirs(tmp_path)
    for k, v in {**GATE_ENV, "APPROVE_PLAN": P.plan_digest(dirs, C1)}.items():
        monkeypatch.setenv(k, v)
    args = ["gate", "--dir", str(dirs[0]), "--dir", str(dirs[1])]
    assert P.main(args) == 0
    monkeypatch.setenv("GITHUB_SHA", C2)
    assert P.main(args) == 1
    monkeypatch.delenv("GITHUB_SHA")
    assert P.main(args) == 1
    assert "commit" in capsys.readouterr().out


def test_digest_cli_binds_github_sha(tmp_path, monkeypatch):
    dirs = plan_dirs(tmp_path)
    out = tmp_path / "d.txt"
    monkeypatch.setenv("GITHUB_SHA", C2)
    assert P.main(["digest", "--dir", str(dirs[0]), "--dir", str(dirs[1]), "--out", str(out)]) == 0
    assert out.read_text().strip() == P.plan_digest(dirs, C2)
    monkeypatch.delenv("GITHUB_SHA")
    assert P.main(["digest", "--dir", str(dirs[0]), "--dir", str(dirs[1]), "--out", str(out)]) == 1
