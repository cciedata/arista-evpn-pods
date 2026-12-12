"""Infrahub proposed-change checks (checks/pod_checks.py, check_definitions in .infrahub.yml).

PodValuesCheck: every FabricDesign / pod type / segment template / pod value the pod plan needs is present and in
range; the rules are generators/pod_plan.py (parse + build, PlanError), not a second copy.
PodCablingCheck: every DcimCable of the pod joins two existing InterfacePhysical ends, as one planned link, and each
end has the interface role the plan gives that port.
Each check is shown failing on a deliberately bad fixture before it passes on the repo's objects.
infrahub-sdk is not installable in the offline venv: a stand-in InfrahubCheck (params, log_error, errors) is used
when the SDK is missing; with the SDK installed the real class is used.
"""
from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import re
import sys
import types
from pathlib import Path

import pytest
import yaml

from generators import pod_plan as P

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests/fixtures"
PODS = ("DC1-BORDER", "DC1-POD01", "DC2-BORDER", "DC2-POD01")
BRANCH = "proposed-change-branch"      # the branch Infrahub runs the check on; a run parameter, not a design value
IHY = yaml.safe_load((ROOT / ".infrahub.yml").read_text())


def checks_module():
    if "infrahub_sdk.checks" not in sys.modules:
        try:
            import infrahub_sdk.checks  # noqa: F401
        except ImportError:
            mod = types.ModuleType("infrahub_sdk.checks")

            class InfrahubCheck:
                """infrahub_sdk/checks.py v1.23.2 surface the checks use: __init__(branch, params, ...), query
                required, log_error -> _write_log_entry (entry holds branch_name), errors. branch_name without an
                explicit branch reads the local git HEAD there (GitRepoManager.active_branch); here it raises, so a
                check built without a branch fails offline as it fails in a detached-HEAD checkout."""
                query = ""

                def __init__(self, branch=None, root_directory="", output=None, initializer=None, params=None,
                             client=None):
                    self.git = None
                    self.logs = []
                    self.branch = branch
                    self.params = params or {}
                    self._client = client
                    if not self.query:
                        raise ValueError("A query must be provided")

                @property
                def branch_name(self):
                    if self.branch:
                        return self.branch
                    raise RuntimeError("no branch given: the SDK would read the local git HEAD")

                def log_error(self, message, object_id=None, object_type=None):
                    entry = {"level": "ERROR", "message": message, "branch": self.branch_name}
                    if object_id:
                        entry["object_id"] = object_id
                    if object_type:
                        entry["object_type"] = object_type
                    self.logs.append(entry)

                @property
                def errors(self):
                    return [e for e in self.logs if e["level"] == "ERROR"]

            mod.InfrahubCheck = InfrahubCheck
            sys.modules.setdefault("infrahub_sdk", types.ModuleType("infrahub_sdk"))
            sys.modules["infrahub_sdk.checks"] = mod
    spec = importlib.util.spec_from_file_location("pod_checks_under_test", ROOT / "checks/pod_checks.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def errors(chk) -> list[str]:
    return [e["message"] for e in chk.errors] if hasattr(chk, "errors") else []


def run(cls_name: str, data: dict, pod: str, client=None) -> list[str]:
    """validate as InfrahubCheck.run calls it (infrahub-sdk 1.23.2 checks.py L162-165: awaited when a coroutine)."""
    cls = getattr(checks_module(), cls_name)
    chk = cls(branch=BRANCH, params={"pod": pod}, client=client)
    out = chk.validate(data)
    if asyncio.iscoroutine(out):
        asyncio.run(out)
    return errors(chk)


def _v(x):
    return {"value": x}


def pod_data(pod: str) -> dict:
    return json.loads((FIX / f"pod_site_{pod}.json").read_text(encoding="utf-8"))


def with_cables(pod: str) -> dict:
    """pod_checks reply on the repo's objects: the pod_site part plus the cables the generator saves (one per planned
    link, both ends InterfacePhysical with the planned role)."""
    data = pod_data(pod)
    plan = P.build(P.parse(data))
    roles = {(i.device, i.name): i.role for i in plan.interfaces}
    edges = []
    for lk in plan.links:
        ends = [{"node": {"__typename": "InterfacePhysical", "id": f"{d}:{i}", "name": _v(i), "role": _v(roles[(d, i)]),
                          "device": {"node": {"name": _v(d)}}}}
                for d, i in ((lk.b_device, lk.b_interface), (lk.a_device, lk.a_interface))]   # B first on purpose
        edges.append({"node": {"id": P.cable_name(lk), "name": _v(P.cable_name(lk)),
                               "connected_endpoints": {"edges": ends}}})
    data["DcimCable"] = {"count": len(edges), "edges": edges}
    return data


# ---------------------------------------------------------------- .infrahub.yml and the query

def test_check_definitions_point_at_real_classes_queries_and_groups():
    defs = IHY.get("check_definitions") or []
    assert {d["class_name"] for d in defs} == {"PodValuesCheck", "PodCablingCheck"}
    queries = {q["name"]: q["file_path"] for q in IHY["queries"]}
    groups = {g["name"] for doc in yaml.safe_load_all((ROOT / "objects/00-groups.yml").read_text())
              for g in doc["spec"]["data"]}
    m = checks_module()
    for d in defs:
        cls = getattr(m, d["class_name"])
        assert (ROOT / d["file_path"]).is_file()
        assert cls.query in queries, d
        gql = (ROOT / queries[cls.query]).read_text()
        assert set(re.findall(r"\$(\w+):", gql)) == set(d["parameters"]), d
        assert d["targets"] in groups, d
    # both pod generator target groups are checked by both checks
    assert {(d["class_name"], d["targets"]) for d in defs} == {
        (c, g) for c in ("PodValuesCheck", "PodCablingCheck") for g in ("pod-central-targets", "pod-generator-targets")}


def _strip(gql: str) -> str:
    return "\n".join(ln for ln in gql.splitlines() if ln.strip() and not ln.lstrip().startswith("#"))


def test_pod_checks_query_is_pod_site_plus_cables():
    """The check query selects exactly what the generator reads (pod_site.gql) plus the pod's cables: no second
    selection to drift."""
    site = _strip((ROOT / "queries/pod_site.gql").read_text()).replace("query pod_site(", "query pod_checks(")
    chk = _strip((ROOT / "queries/pod_checks.gql").read_text())
    cables = re.search(r"\n  DcimCable\(pod__name__value: \$pod\) \{\n.*?\n  \}", chk, re.S)
    assert cables, "no DcimCable(pod__name__value: $pod) block"
    assert chk.replace(cables.group(0), "", 1) == site
    for f in ("connected_endpoints", "InterfacePhysical", "role { value }", "device { node { name { value } } }"):
        assert f in cables.group(0)


# ---------------------------------------------------------------- PodValuesCheck

@pytest.mark.parametrize("pod", PODS)
def test_values_pass_on_repo_objects(pod):
    assert run("PodValuesCheck", pod_data(pod), pod) == []


def test_values_fail_on_missing_design_value():
    d = pod_data("DC1-POD01")
    del d["FabricDesign"]["edges"][0]["node"]["super_spine_planes"]
    err = run("PodValuesCheck", d, "DC1-POD01")
    print("BAD FIXTURE (super_spine_planes removed):", err)
    assert len(err) == 1 and "super_spine_planes" in err[0]


def test_values_fail_on_out_of_range_value():
    d = pod_data("DC1-POD01")
    pod = d["FabricPod"]["edges"][0]["node"]
    pod["pod_index"]["value"] = 0                         # reserved /18 index of a server/lab pod
    err = run("PodValuesCheck", d, "DC1-POD01")
    print("BAD FIXTURE (pod_index 0):", err)
    assert len(err) == 1 and "pod_index" in err[0]


def test_values_reports_target_pod_missing():
    d = pod_data("DC1-POD01")
    d["FabricPod"]["edges"] = []
    err = run("PodValuesCheck", d, "DC1-POD01")
    assert len(err) == 1 and "FabricPod" in err[0]


# ---------------------------------------------------------------- PodCablingCheck

@pytest.mark.parametrize("pod", PODS)
def test_cabling_pass_on_repo_objects(pod):
    d = with_cables(pod)
    assert d["DcimCable"]["edges"]
    assert run("PodCablingCheck", d, pod) == []


def _first_end(d, k=0):
    return d["DcimCable"]["edges"][0]["node"]["connected_endpoints"]["edges"][k]


def test_cabling_fail_on_missing_end():
    d = with_cables("DC1-POD01")
    d["DcimCable"]["edges"][0]["node"]["connected_endpoints"]["edges"].pop()
    err = run("PodCablingCheck", d, "DC1-POD01")
    print("BAD FIXTURE (one cable end removed):", err)
    assert len(err) == 1 and "1 end" in err[0]


def test_cabling_fail_on_end_that_is_not_an_interface():
    d = with_cables("DC1-POD01")
    _first_end(d)["node"] = {"__typename": "DcimFrontPort"}       # not InterfacePhysical: no name/device selected
    err = run("PodCablingCheck", d, "DC1-POD01")
    print("BAD FIXTURE (end not an InterfacePhysical):", err)
    assert len(err) == 1 and "not an existing InterfacePhysical" in err[0]


def test_cabling_fail_on_wrong_role():
    d = with_cables("DC1-POD01")
    end = _first_end(d)["node"]
    want = end["role"]["value"]
    end["role"]["value"] = next(r for r in ("access", "management", "fabric") if r != want)
    err = run("PodCablingCheck", d, "DC1-POD01")
    print("BAD FIXTURE (end role changed):", err)
    assert len(err) == 1 and "role" in err[0] and want in err[0]


def test_cabling_fail_on_unplanned_pair():
    d = with_cables("DC1-POD01")
    a, b = d["DcimCable"]["edges"][0]["node"], d["DcimCable"]["edges"][1]["node"]
    a["connected_endpoints"]["edges"][0], b["connected_endpoints"]["edges"][0] = (
        copy.deepcopy(b["connected_endpoints"]["edges"][0]), copy.deepcopy(a["connected_endpoints"]["edges"][0]))
    err = run("PodCablingCheck", d, "DC1-POD01")
    print("BAD FIXTURE (two cables swapped one end):", err)
    assert len(err) == 2 and all("not a planned link" in e for e in err)


def test_cabling_fail_when_plan_cannot_be_built():
    d = with_cables("DC1-POD01")
    del d["FabricDesign"]["edges"][0]["node"]["super_spine_planes"]
    err = run("PodCablingCheck", d, "DC1-POD01")
    assert len(err) == 1 and "super_spine_planes" in err[0]


def test_cabling_fail_on_missing_cable():
    d = with_cables("DC1-POD01")
    gone = d["DcimCable"]["edges"].pop(0)["node"]["name"]["value"]
    d["DcimCable"]["count"] -= 1
    err = run("PodCablingCheck", d, "DC1-POD01")
    print("BAD FIXTURE (one planned cable missing):", err)
    assert len(err) == 1 and "no cable of that name" in err[0] and gone.split(" <-> ")[0] in err[0]


def test_cabling_fail_on_truncated_reply_without_client():
    d = with_cables("DC1-POD01")
    d["DcimCable"]["count"] += 1                       # Infrahub has more cables than the reply holds
    err = run("PodCablingCheck", d, "DC1-POD01")
    print("BAD FIXTURE (reply truncated, no client to page):", err)
    assert len(err) == 1 and "reply truncated" in err[0] and "no cabling verdict" in err[0]


class PagingClient:
    """Async client stand-in: execute_graphql(query, variables, branch_name) as infrahub-sdk 1.23.2 client.py L1383;
    pagination_size as client.py L286. Serves the pod's cables in pages of `limit` from `offset`."""

    def __init__(self, edges, size):
        self.edges, self.pagination_size, self.calls = edges, size, []

    async def execute_graphql(self, query, variables=None, branch_name=None, **_kw):
        self.calls.append((variables["pod"], variables["offset"], variables["limit"], branch_name))
        assert "DcimCable(pod__name__value: $pod, offset: $offset, limit: $limit)" in query
        page = self.edges[variables["offset"]:variables["offset"] + variables["limit"]]
        return {"DcimCable": {"count": len(self.edges), "edges": page}}


def test_cabling_reads_every_page_of_a_truncated_reply():
    d = with_cables("DC1-POD01")
    every = d["DcimCable"]["edges"]
    size = (len(every) + 1) // 2                       # two pages
    d["DcimCable"]["edges"] = every[:size]             # the check's one query reply holds the first page only
    client = PagingClient(every, size)
    assert run("PodCablingCheck", d, "DC1-POD01", client) == []
    assert client.calls == [("DC1-POD01", size, size, BRANCH)]


def test_cabling_paged_reply_still_finds_a_bad_cable_on_page_two():
    d = with_cables("DC1-POD01")
    every = copy.deepcopy(d["DcimCable"]["edges"])
    every[-1]["node"]["connected_endpoints"]["edges"][0]["node"]["role"]["value"] = "access"
    size = (len(every) + 1) // 2
    d["DcimCable"]["edges"] = every[:size]
    err = run("PodCablingCheck", d, "DC1-POD01", PagingClient(every, size))
    assert len(err) == 1 and "'access'" in err[0]


def test_cabling_duplicate_cable_on_the_same_pair():
    d = with_cables("DC1-POD01")
    dup = copy.deepcopy(d["DcimCable"]["edges"][0])
    first = dup["node"]["name"]["value"]
    dup["node"]["id"], dup["node"]["name"]["value"] = "dup-1", "duplicate of the first cable"
    d["DcimCable"]["edges"].append(dup)
    d["DcimCable"]["count"] += 1
    err = run("PodCablingCheck", d, "DC1-POD01")
    print("BAD FIXTURE (second cable on the same interface pair):", err)
    assert len(err) == 2 and all("already in cable" in e and first in e for e in err)


def test_cabling_one_interface_in_two_cables():
    d = with_cables("DC1-POD01")
    dup = copy.deepcopy(d["DcimCable"]["edges"][0])
    first = dup["node"]["name"]["value"]
    end = dup["node"]["connected_endpoints"]["edges"][1]["node"]
    end["id"], end["name"]["value"] = "spare", "Ethernet999/1"           # other end on a port no cable uses
    dup["node"]["id"], dup["node"]["name"]["value"] = "dup-2", "second cable on one port"
    d["DcimCable"]["edges"].append(dup)
    d["DcimCable"]["count"] += 1
    err = run("PodCablingCheck", d, "DC1-POD01")
    print("BAD FIXTURE (one interface in two cables):", err)
    assert len(err) == 1 and "already in cable" in err[0] and first in err[0]


# ---------------------------------------------------------------- branch: never from the local git HEAD

def test_errors_carry_the_given_branch():
    d = pod_data("DC1-POD01")
    del d["FabricDesign"]["edges"][0]["node"]["super_spine_planes"]
    chk = checks_module().PodValuesCheck(branch=BRANCH, params={"pod": "DC1-POD01"})
    chk.validate(d)
    assert [e["branch"] for e in chk.errors] == [BRANCH]


def test_branch_from_client_default_when_none_given():
    client = types.SimpleNamespace(default_branch="main-of-client")
    chk = checks_module().PodCablingCheck(branch=None, client=client, params={"pod": "DC1-POD01"})
    assert chk.branch_name == "main-of-client"


def test_no_branch_and_no_client_is_refused_not_read_from_git():
    with pytest.raises(ValueError, match="no branch given"):
        checks_module().PodValuesCheck(params={"pod": "DC1-POD01"})
