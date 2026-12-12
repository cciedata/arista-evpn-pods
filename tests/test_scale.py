"""Scale build: 13 pods per DC (1 lab pod + 12 server pods) in both DCs (objects plus the objects-scale overlay),
planned and written offline through the fake SDK of tests/test_pod_site_shell.py.

Checks:
  - counts: 462 switches per DC (12 x 36 + 12 + 8 super-spines + 10 border pod switches), 924 in all;
  - one writer: across every run, no port, cable, prefix or address is planned twice;
  - the generator runs for all 28 pods write every planned object, a rerun changes and deletes nothing, and the
    in-place change from the lab set to the scale set (DC1-POD02 lab -> server, every POD01 unchanged) completes
    without a server-side refusal;
  - time: planning stays inside a per-pod budget; the whole offline build inside a total budget.
"""
from __future__ import annotations

import time
from collections import Counter
from pathlib import Path

import pytest

from generators import pod_plan as P
from scripts import scale_plan
from scripts.build_pod_fixture import build, load_objects
from tests.test_pod_site_shell import UNIQUE, FakeClient, Gen, SkipsWithoutGroup

ROOT = Path(__file__).resolve().parent.parent
OVERLAY = ROOT / "objects-scale"
PLAN_BUDGET_S = 0.5          # per pod plan, offline
BUILD_BUDGET_S = 240         # all runs twice plus the in-place change, offline fake SDK


@pytest.fixture(scope="module")
def results():
    return scale_plan.plan_all(ROOT / "objects", OVERLAY)


# devices per role and DC from the anchors:
# 13 pods x 4 pod spines; 12 server pods x 32 leaves + 1 lab pod x 8; one pair per border pod role; 5 clusters x 2
ROLES_PER_DC = {"super_spine": 8, "pod_spine": 13 * 4, "leaf": 12 * 32 + 8, "border_leaf": 2, "service_leaf": 2,
                "dci": 2, "edge": 2, "dmz": 2, "firewall": 10, "isp_router": 2}


def check_role_counts(results) -> list[str]:
    got = {dc: Counter() for dc in ("DC1", "DC2")}
    for _name, _data, plan, _s in results:
        got[plan.site].update(dv.role for dv in plan.devices)
    return [f"{dc}: {dict(c)}" for dc, c in got.items() if c != ROLES_PER_DC]


def test_counts(results):
    """462 switches per DC (12 x 36 + 12 + 8 + 10), 924 in all; 474 devices per DC with the stand-ins."""
    assert check_role_counts(results[:-1]), "negative control: one pod dropped was not seen"
    assert check_role_counts(results) == []
    sw = Counter()
    for _name, _data, plan, _s in results:
        sw[plan.site] += sum(1 for dv in plan.devices if dv.role not in scale_plan.STANDINS)
    assert sw == {"DC1": 462, "DC2": 462} and sum(sw.values()) == 924


def check_one_writer(plans) -> list[str]:
    errs = []
    for what, keys in (("port", lambda p: [(i.device, i.name) for i in p.interfaces]),
                       ("cable", lambda p: [P.cable_name(lk) for lk in p.links]),
                       ("prefix", lambda p: [x.prefix for x in p.prefixes]),
                       ("address", lambda p: [a for i in p.interfaces for a in (i.address, i.address_v6) if a])):
        seen = Counter(k for p in plans for k in keys(p))
        errs += [f"{what} {k} planned {n} times" for k, n in seen.items() if n > 1]
    return errs


def test_one_writer_across_all_runs(results):
    plans = [plan for _n, _d, plan, _s in results]
    bad = [*plans, plans[3]]                       # negative control: one pod planned by two runs
    assert check_one_writer(bad)
    assert check_one_writer(plans) == []


def test_plan_time_per_pod(results, capsys):
    slow = [(n, round(s, 3)) for n, _d, _p, s in results if s > PLAN_BUDGET_S]
    with capsys.disabled():
        print(f"\nplan time: max {max(s for *_x, s in results) * 1000:.1f} ms, "
              f"total {sum(s for *_x, s in results) * 1000:.0f} ms for {len(results)} pods")
    assert slow == []


# ---------------------------------------------------------------- fake SDK with indexes (same rules, scale speed)

READ_FIELDS = ("name", "prefix", "address", "asn", "device")      # fields the generator filters its reads on


class FastClient(FakeClient):
    """FakeClient with index lookups: same refusals (one cable per interface, uniqueness) and the same tracking."""

    pagination_size = 50        # the SDK default page size: the scale build reads in realistic chunks

    def __init__(self, pods):
        super().__init__()
        for pod in pods:
            self.nodes[f"FabricPod:{pod}"] = {"kind": "FabricPod", "data": {"name": pod}}
        self.by_key: dict[tuple, str] = {}
        self.by_end: dict[str, str] = {}
        self.by_unique: dict[tuple, str] = {}
        self.by_field: dict[tuple, set] = {}       # (kind, field, value) -> ids, for the generator's list reads
        for node_id, node in self.nodes.items():      # seeded nodes are found like saved ones
            self.index(node_id, node["kind"], node["data"])

    def find(self, kind, key):
        node_id = self.by_key.get((kind, key))
        if node_id in self.nodes and self.hfid(kind, self.nodes[node_id]["data"]) == key:
            return node_id
        return super().find(kind, key) if node_id is not None else None

    def check_save(self, kind, node_id, merged):
        if kind == "DcimCable":
            for end in merged.get("connected_endpoints") or []:
                other = self.by_end.get(end)
                if other not in (None, node_id) and other in self.nodes and \
                        end in self.nodes[other]["data"].get("connected_endpoints", []):
                    raise ValueError(f"interface already cabled by {self.nodes[other]['data'].get('name')}")
        for fields in UNIQUE.get(kind, []):
            other = self.by_unique.get((kind, fields, tuple(merged.get(f) for f in fields)))
            if other not in (None, node_id) and other in self.nodes and \
                    tuple(self.nodes[other]["data"].get(f) for f in fields) == tuple(merged.get(f) for f in fields):
                raise ValueError(f"{kind} uniqueness {fields} held by {other}")

    def store(self, node_id, merged):
        super().store(node_id, merged)
        self.index(node_id, self.nodes[node_id]["kind"], merged)

    def index(self, node_id, kind, merged):
        self.by_key[(kind, self.hfid(kind, merged))] = node_id
        for end in merged.get("connected_endpoints") or [] if kind == "DcimCable" else []:
            self.by_end[end] = node_id
        for fields in UNIQUE.get(kind, []):
            self.by_unique[(kind, fields, tuple(merged.get(f) for f in fields))] = node_id
        for f in READ_FIELDS:
            v = merged.get(f)
            if v is not None and not isinstance(v, list):
                self.by_field.setdefault((kind, f, v), set()).add(node_id)

    def candidates(self, kind, field, values):
        ids = set().union(*(self.by_field.get((kind, field, v), ()) for v in values if not isinstance(v, list)))
        return sorted(i for i in ids if i in self.nodes and self.nodes[i]["kind"] == kind
                      and self.nodes[i]["data"].get(field) in values)


def test_fast_client_keeps_the_refusals():
    """Negative control: the indexed client still refuses a second cable and a uniqueness clash."""
    import asyncio
    import types

    from tests.test_border_external import data as border_data
    c = FastClient(["DC1-BORDER"])
    c.run(Gen, "DC1-BORDER", border_data("DC1-BORDER"))
    cable = next(iter(c.of_kind("DcimCable").values()))
    shell = types.SimpleNamespace(client=c)
    with pytest.raises(ValueError, match="already cabled"):
        asyncio.run(Gen.upsert(shell, "DcimCable", {**cable, "name": "second"}))
    att = next(iter(c.of_kind("FabricAttachment").values()))
    with pytest.raises(ValueError, match="uniqueness"):
        asyncio.run(Gen.upsert(shell, "FabricAttachment", {**att, "name": "second"}))


def run_all(c, objects, order, cls=Gen):
    for name in order:
        c.run(cls, name, build(name, loaded=objects))


def owner(c, node_id) -> str | None:
    """The pod a node belongs to: its pod relationship, or its device's."""
    data = c.nodes[node_id]["data"]
    if "pod" in data:
        return data["pod"]
    device = c.nodes.get(data.get("device"))
    return device["data"].get("pod") if device else None


def scale_build(cls) -> tuple[list[str], float, float, int]:
    """Lab set, then in place to the scale set, then a rerun: (problems, lab seconds, scale seconds, deletions in the
    lab -> scale change)."""
    start = time.perf_counter()
    lab = load_objects(ROOT / "objects")
    scale = load_objects(ROOT / "objects", OVERLAY)
    order = scale_plan.run_order(scale)
    c = FastClient(order)
    run_all(c, lab, scale_plan.run_order(lab), cls)      # the lab set as built today
    lab_t = time.perf_counter() - start
    lab_pods = {n: dict(c.of_kind("DcimDevice")) for n in ("DC1-POD01", "DC2-POD01")}
    before = {i: dict(n["data"]) for i, n in c.nodes.items()}
    lab_names = {p["name"] for p in lab["FabricPod"]}
    run_all(c, scale, order, cls)                         # in place to the scale set
    moved = len(c.deleted)
    plans = [P.build(P.parse(build(n, loaded=scale))) for n in order]
    problems = [f"{c.nodes[i]['kind']} {c.nodes[i]['data'].get('name')} changed outside DC1-POD02"
                for i, old in before.items() if i in c.nodes and c.nodes[i]["data"] != old
                and owner(c, i) != "FabricPod:DC1-POD02"
                and not (c.nodes[i]["kind"] == "FabricPod" and c.nodes[i]["data"]["name"] not in lab_names)]
    for name, before in lab_pods.items():          # the kept lab pods are unchanged by the scale set
        mine = {k: v for k, v in c.of_kind("DcimDevice").items() if v.get("pod") == f"FabricPod:{name}"}
        if mine != {k: v for k, v in before.items() if v.get("pod") == f"FabricPod:{name}"} or len(mine) != 12:
            problems.append(f"{name} changed")
        lab_json, scale_json = (P.to_json(P.build(P.parse(build(name, loaded=x)))) for x in (lab, scale))
        if lab_json != scale_json:
            problems.append(f"{name} plan changed")
    if sum(1 for v in c.of_kind("DcimDevice").values() if v.get("pod") == "FabricPod:DC1-POD02") != 36:
        problems.append("DC1-POD02 not a server pod")
    if len(c.of_kind("DcimDevice")) != sum(len(p.devices) for p in plans):
        problems.append("device count")
    if len(c.of_kind("DcimCable")) != sum(len(p.links) for p in plans):
        problems.append("cable count")
    if not set(c.of_kind("IpamPrefix")) >= {("default", x.prefix) for p in plans for x in p.prefixes}:
        problems.append("prefixes missing")
    changes, deleted = c.changes, len(c.deleted)
    run_all(c, scale, order, cls)                         # rerun: nothing changes, nothing is deleted
    if (c.changes, len(c.deleted)) != (changes, deleted):
        problems.append(f"rerun: {c.changes - changes} changes, {len(c.deleted) - deleted} deletions")
    if moved:
        problems.append(f"{moved} objects deleted by the lab -> scale change")
    return problems, lab_t, time.perf_counter() - start - lab_t, moved


def test_scale_build_negative_control():
    """A shell that skips stored objects without keeping them in its group loses them to tracking: the same scale
    check must see it, as wrong data or as a run stopped by what an earlier rerun deleted."""
    try:
        problems, *_ = scale_build(SkipsWithoutGroup)
    except ValueError as exc:
        problems = [str(exc)]
    assert problems


def test_scale_build_writes_reruns_and_changes_in_place(capsys):
    problems, lab_t, scale_t, moved = scale_build(Gen)
    with capsys.disabled():
        print(f"\nfake SDK: lab set {lab_t:.1f} s, lab -> scale and rerun {scale_t:.1f} s, "
              f"{moved} objects deleted by the lab -> scale change")
    assert problems == [] and moved == 0
    assert lab_t + scale_t < BUILD_BUDGET_S


# ---------------------------------------------------------------- the overlay itself

OVERLAY_FIELDS = {"pod_type"}     # the only fields the overlay may change on an objects/ row


def overlay_problems(rows) -> list[str]:
    """Overlay rows: schema fields and references valid; a row for an objects/ pod changes only OVERLAY_FIELDS and
    changes something; merged with objects/, per DC 13 pods at indexes 1..13,
    POD01 a lab pod and the other 12 server pods; every server hall holds 3 or 4."""
    from tests.test_schema_offline import index, load_schemas, rule_object_fields, rule_references
    base = [(k, r) for k, rs in load_objects(ROOT / "objects").items() for r in rs]
    idx = index(load_schemas())
    errs = rule_object_fields(idx, rows) + rule_references(idx, base + rows)
    merged = {r["name"]: dict(r) for k, r in base if k == "FabricPod"}
    for kind, row in rows:
        old = merged.get(row.get("name")) if kind == "FabricPod" else None
        if old is not None:
            changed = {f for f in set(row) | set(old) if row.get(f, old.get(f)) != old.get(f)}
            if not changed or not changed <= OVERLAY_FIELDS:
                errs.append(f"{row['name']}: overlay row changes {sorted(changed) or 'nothing'}")
            old.update(row)
        elif kind == "FabricPod":
            merged[row["name"]] = dict(row)
    for dc in ("DC1", "DC2"):
        mine = [p for p in merged.values() if p["site"] == dc and p["pod_type"] != "border"]
        types = {p["pod_index"]: p["pod_type"] for p in mine}
        if len(mine) != 13 or types != {i: "lab" if i == 1 else "server" for i in range(1, 14)}:
            errs.append(f"{dc}: pods {sorted(types.items())}")
        per_hall = Counter(p["hall"] for p in mine)
        if sorted(per_hall) != [f"{dc}-H{h}" for h in range(1, 5)] or not set(per_hall.values()) <= {3, 4}:
            errs.append(f"{dc}: pods per hall {dict(per_hall)}")
    return errs


def _overlay_rows():
    import yaml
    rows = []
    for f in sorted(OVERLAY.glob("*.yml")):
        for doc in yaml.safe_load_all(f.read_text(encoding="utf-8")):
            rows += [(doc["spec"]["kind"], r) for r in doc["spec"]["data"]]
    return rows


def _base_pod(name):
    return dict(next(r for r in load_objects(ROOT / "objects")["FabricPod"] if r["name"] == name))


@pytest.mark.parametrize("mutate", ["hall", "index", "type", "lab01", "repeat", "other_field", "field"])
def test_overlay_negative(mutate):
    rows = _overlay_rows()
    row = next(r for _k, r in rows if r["name"] == "DC1-POD05")
    if mutate == "hall":                # hall 1 drops to 2 pods, hall 2 rises to 5
        row["hall"] = "DC1-H2"
        next(r for _k, r in rows if r["name"] == "DC1-POD09")["hall"] = "DC1-H2"
    elif mutate == "index":
        row["pod_index"] = 14
    elif mutate == "type":
        row["pod_type"] = "lab"
    elif mutate == "lab01":             # POD01 must stay a lab pod
        rows.append(("FabricPod", {**_base_pod("DC1-POD01"), "pod_type": "server"}))
    elif mutate == "repeat":            # a full objects/ row repeated unchanged
        rows.append(("FabricPod", _base_pod("DC2-POD01")))
    elif mutate == "other_field":       # an objects/ pod moved to another hall
        next(r for _k, r in rows if r["name"] == "DC1-POD02")["hall"] = "DC1-H3"
    else:
        row["no_such_field"] = 1
    assert overlay_problems(rows)


def test_overlay_rows_valid():
    assert overlay_problems(_overlay_rows()) == []


def test_fast_client_matches_fake_client():
    """Differential: the lab set on the plain and the indexed fake client: same nodes, changes and deletions."""
    lab = load_objects(ROOT / "objects")
    order = scale_plan.run_order(lab)
    plain, fast = FakeClient(), FastClient([])
    assert fast.find("FabricPod", ("DC1-POD01",)) == "FabricPod:DC1-POD01"      # a seeded node is found
    for c in (plain, fast):
        run_all(c, lab, order)
        run_all(c, lab, order)
    assert fast.nodes == plain.nodes and (fast.changes, fast.deleted) == (plain.changes, plain.deleted)


class NoGuard(Gen):
    """Old behaviour: no removal guard."""

    async def removal_guard(self, plan, design, pod_id):
        return None


@pytest.mark.parametrize("cls", [NoGuard, Gen], ids=lambda c: c.__name__)
def test_scale_to_lab_revert_is_stopped(cls):
    """objects/ reloaded over the scale overlay (DC1-POD02 back to a lab pod): the next DC1-POD02 run would remove 24
    of its 36 devices; the guard stops it before any write."""
    lab = load_objects(ROOT / "objects")
    scale = load_objects(ROOT / "objects", OVERLAY)
    order = scale_plan.run_order(scale)
    c = FastClient(order)
    run_all(c, scale, order)
    devices, changes = len(c.of_kind("DcimDevice")), c.changes
    if cls is NoGuard:
        c.run(cls, "DC1-POD02", build("DC1-POD02", loaded=lab))
        assert devices - len(c.of_kind("DcimDevice")) == 24        # negative control: the revert deletes
        return
    with pytest.raises(ValueError, match="would remove 24 devices"):
        c.run(cls, "DC1-POD02", build("DC1-POD02", loaded=lab))
    assert (len(c.of_kind("DcimDevice")), c.changes) == (devices, changes)
    allowed = build("DC1-POD02", loaded=lab)                       # explicit permission in data: the run proceeds
    allowed["FabricDesign"]["edges"][0]["node"]["generator_removal_allowed_pods"]["value"] = ["DC1-POD02"]
    c.run(cls, "DC1-POD02", allowed)
    assert devices - len(c.of_kind("DcimDevice")) == 24
