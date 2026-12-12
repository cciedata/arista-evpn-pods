"""Generator shell against a fake SDK that models Infrahub upserts by the real human-friendly ids and generator
tracking as infrahub-sdk 1.23.2 does it: a save and an awaited group_context.add_related_nodes put a node in the
run's group; group members of the previous run that the new run does not put there are deleted. add_related_nodes
is async as in the SDK, so a call without await (commit a293997) adds nothing, as the live rerun showed. Reads of stored objects go through execute_graphql with the generator's own query text.
Each fix has a negative control: the old behaviour, put back in a subclass, makes the same check fail.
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

from generators import pod_plan as P

ROOT = Path(__file__).resolve().parent.parent
PODS = ("DC1-BORDER", "DC1-POD01")
NAMESPACE = "IpamNamespace:default"

# human-friendly ids from the schemas: each part walks relationships (by id) to an attribute
HFID = {
    "InterfacePhysical": [("device", "name"), ("name",)],
    "InterfaceVirtual": [("device", "name"), ("name",)],
    "IpamPrefix": [("ip_namespace", "name"), ("prefix",)],
    "IpamIPAddress": [("ip_namespace", "name"), ("address",)],
    "FabricAutonomousSystem": [("asn",)],
}


def data(pod: str) -> dict:
    return json.loads((ROOT / f"tests/fixtures/pod_site_{pod}.json").read_text(encoding="utf-8"))


class FakeAttr:
    def __init__(self, node, key):
        self.node, self.key = node, key

    @property
    def value(self):
        return self.node.data.get(self.key)

    @value.setter
    def value(self, v):
        self.node.data[self.key] = v
        self.node.mutated.add(self.key)

    @property
    def id(self):
        return self.node.data.get(self.key)


# uniqueness constraints from the schemas, enforced on save as the server does
UNIQUE = {"FabricAttachment": [("switch_pair", "vlan_id")], "FabricL2Vlan": [("switch_pair", "vlan_id")]}
MANY = {"members"}      # many-relationships read through a manager on a fetched node, as the SDK does


class PlainList(list):
    """A plain list assigned to a many-relationship: the SDK's save fails on it (live Infrahub)."""


class FakeRelManager:
    """SDK RelationshipManager: peer_ids, add, extend, remove; no method replaces the list."""

    def __init__(self, node, key):
        self.node, self.key = node, key

    @property
    def peer_ids(self):
        return list(self.node.data.get(self.key) or [])

    def add(self, peer):
        peer = getattr(peer, "id", peer)
        if peer not in self.peer_ids:
            self.node.data[self.key] = [*self.peer_ids, peer]

    def extend(self, peers):
        for p in peers:
            self.add(p)

    def remove(self, peer):
        peer = getattr(peer, "id", peer)
        self.node.data[self.key] = [p for p in self.peer_ids if p != peer]


class FakeNode:
    def __init__(self, client, kind, data, node_id=None):
        object.__setattr__(self, "_schema", FakeSchema(kind))
        object.__setattr__(self, "mutated", set())      # attributes assigned after construction
        object.__setattr__(self, "client", client)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "data", dict(data))
        object.__setattr__(self, "id", node_id)

    def __getattr__(self, key):
        if key in MANY and self.id is not None:
            return FakeRelManager(self, key)
        return FakeAttr(self, key)

    def __setattr__(self, key, value):
        if key in MANY and isinstance(value, list):
            value = PlainList(value)
        self.data[key] = getattr(value, "id", value)

    async def delete(self):
        c = self.client
        c.deleted.append((self.id, c.nodes.pop(self.id)))
        c.changes += 1

    async def save(self, allow_upsert=False):
        c = self.client
        c.in_flight += 1
        c.peak = max(c.peak, c.in_flight)
        c.log.append(("start", self.kind, self.data.get("prefix") or self.data.get("address")))
        c.saves.append(self.kind)
        try:
            await asyncio.sleep(0)       # a save is a server round trip: other batch tasks run meanwhile
            self._save(c, allow_upsert)
        finally:
            c.in_flight -= 1
            c.log.append(("end", self.kind, self.data.get("prefix") or self.data.get("address")))

    def _save(self, c, allow_upsert):
        if self.id is not None and any(isinstance(v, PlainList) for v in self.data.values()):
            raise AttributeError("'list' object has no attribute 'initialized'")   # SDK 1.23.2, live Infrahub
        if self.id is None:
            key = c.hfid(self.kind, self.data)
            found = c.find(self.kind, key)
            if found is not None and not allow_upsert:
                raise ValueError(f"{self.kind} {key} exists")
            object.__setattr__(self, "id", found)
        if self.id is None:
            object.__setattr__(self, "id", f"{self.kind}#{len(c.nodes)}#{c.changes}")
            c.nodes[self.id] = {"kind": self.kind, "data": {}}
        stored = c.nodes[self.id]["data"]
        # infrahub-sdk 1.23.2 node/attribute.py: None goes into the mutation only when assigned after construction
        sent = {k: v for k, v in self.data.items() if v is not None or k in self.mutated}
        merged = {**stored, **sent}
        c.check_save(self.kind, self.id, merged)
        if merged != stored:
            c.changes += 1
            c.store(self.id, merged)
        c.group_context.saved.add(self.id)     # SDK: a save is tracked


class FakeGroupContext:
    def __init__(self):
        self.saved: set[str] = set()      # the run's group members

    async def add_related_nodes(self, ids, update_group_context=None):
        self.saved.update(ids)      # infrahub-sdk 1.23.2: async; joins the group in tracking mode


# relationship fields of the kinds the generator writes (schemas/ and the Infrahub builtins); the rest are attributes
REL_ONE = {"device", "ip_namespace", "parent", "location", "asn", "pod", "site", "hall", "primary_address",
           "device_type", "platform", "template", "vrf", "prefix", "prefix_v6", "switch_pair", "peer_address",
           "peer_address_v6", "peer_asn", "gateway_address", "gateway_address_v6", "stretch_approval"}
REL_MANY = {"ip_addresses", "connected_endpoints", "members", "peer_devices", "gateway_devices", "stretched_pods"}
ATTRS = {"name", "description", "status", "role", "address", "prefix_value", "member_type", "asn_value", "rack_role",
         "rack_face", "position", "vlan_id", "l2_vni", "stretched"}


class FakeSchema:
    def __init__(self, kind):
        attrs = set(ATTRS)
        if kind == "IpamPrefix":
            attrs |= {"prefix"}
        if kind == "FabricAutonomousSystem":
            attrs |= {"asn"}
        self.attribute_names = sorted(attrs)
        self.relationship_names = sorted((REL_ONE | REL_MANY) - attrs)
        ip = {"IpamPrefix": "prefix", "IpamIPAddress": "address"}.get(kind)
        self.attributes = [types.SimpleNamespace(name=a, kind="IPNetwork" if a == ip and kind == "IpamPrefix" else
                                                 "IPHost" if a == ip else "Text") for a in self.attribute_names]

    def get_relationship(self, name):
        return types.SimpleNamespace(cardinality="many" if name in REL_MANY else "one")


class FakeSchemaApi:
    async def get(self, kind):
        return FakeSchema(kind)


QUERY = re.compile(r"query \{ (\w+)\((\w+): (\[.*?\])((?:, \w+: \[.*?\])*), limit: (\d+), offset: (\d+)\) "
                   r"\{ count edges \{ node \{ id (.*) \} \} \} \}$")

def sdk_batch():
    """The SDK's InfrahubBatch when installed; else a copy of its execute() semantics (infrahub-sdk v1.23.2
    infrahub_sdk/batch.py: one asyncio task per added task, a semaphore of max_concurrent_execution, results yielded
    as completed with the task's node, exceptions returned when return_exceptions)."""
    try:
        from infrahub_sdk.batch import InfrahubBatch
        return InfrahubBatch
    except ImportError:
        pass

    class Batch:
        def __init__(self, max_concurrent_execution=5, return_exceptions=False):
            self._tasks = []
            self.semaphore = asyncio.Semaphore(value=max_concurrent_execution)
            self.return_exceptions = return_exceptions

        def add(self, *args, task, node=None, **kwargs):
            self._tasks.append((task, node, args, kwargs))

        async def _one(self, task, node, args, kwargs):
            async with self.semaphore:
                try:
                    return node, await task(*args, **kwargs)
                except Exception as exc:
                    if self.return_exceptions:
                        return node, exc
                    raise

        async def execute(self):
            tasks = [asyncio.create_task(self._one(*t)) for t in self._tasks]
            for completed in asyncio.as_completed(tasks):
                node, result = await completed
                if isinstance(result, Exception) and not self.return_exceptions:
                    raise result
                yield node, result

    return Batch


Batch = sdk_batch()
BATCH_SOURCE = "infrahub-sdk" if Batch.__module__.startswith("infrahub_sdk") else "fallback copy"


class FakeClient:
    max_concurrent_execution = 5        # SDK Config default, replaced by the generator
    pagination_size = 7                 # small, so the generator's chunking and paging run in every test

    async def create_batch(self, return_exceptions=False):
        self.batches.append(self.max_concurrent_execution)
        return Batch(max_concurrent_execution=self.max_concurrent_execution, return_exceptions=return_exceptions)

    def __init__(self):
        self.in_flight = self.peak = 0
        self.log: list[tuple[str, str, str | None]] = []      # save start/end events, in order
        self.batches: list[int] = []
        self.nodes: dict[str, dict] = {NAMESPACE: {"kind": "IpamNamespace", "data": {"name": "default"}}}
        for pod in ("DC1-BORDER", "DC1-POD01", "DC1-POD02", "DC2-BORDER", "DC2-POD01"):
            self.nodes[f"FabricPod:{pod}"] = {"kind": "FabricPod", "data": {"name": pod}}
        self.groups: dict[tuple[str, str], set[str]] = {}
        self.changes = 0
        self.deleted: list[tuple[str, dict]] = []
        self.group_context = FakeGroupContext()
        self.schema = FakeSchemaApi()
        self.saves: list[str] = []      # kind of every save, in order
        self.queries = 0

    def candidates(self, kind, field, values):
        """Ids of kind whose field value is in values, in id order."""
        return [i for i, n in sorted(self.nodes.items()) if n["kind"] == kind and n["data"].get(field) in values]

    async def execute_graphql(self, query):
        """The server's answer to the generator's read: list filters on a field value or a relationship id."""
        self.queries += 1
        if re.search(r"\bparent \{ node \{ id\b", query):      # live server: a hierarchical parent
            raise ValueError("Unable to identify the type of the instance.")      # needs __typename in its selection
        m = QUERY.match(query)
        assert m, query
        kind, filt, values, extra, limit, offset, selection = m.groups()
        conds = [(filt, json.loads(values))] + [(k, json.loads(v)) for k, v in re.findall(r", (\w+): (\[.*?\])", extra)]
        fields = re.findall(r"(\w+) \{ (value|node|count edges)", selection)
        first = conds[0][0].split("__")[0]
        hits = [(i, self.nodes[i]["data"]) for i in self.candidates(kind, first, conds[0][1])
                if all(self.nodes[i]["data"].get(f.split("__")[0]) in v for f, v in conds)]
        await asyncio.sleep(0)

        def shape(d, f, how):
            v = d.get(f)
            if how == "value":
                return {"value": v}
            if how == "node":
                return {"node": {"id": v}} if v is not None else None
            return {"count": len(v or []), "edges": [{"node": {"id": x}} for x in (v or [])]}

        page = hits[int(offset):int(offset) + int(limit)]
        return {kind: {"count": len(hits), "edges": [{"node": {"id": i, **{f: shape(d, f, h) for f, h in fields}}}
                                                     for i, d in page]}}

    def hfid(self, kind, d):
        key = []
        for path in HFID.get(kind, [("name",)]):
            value = d.get(path[0])
            for step in path[1:]:
                value = self.nodes[value]["data"].get(step) if value in self.nodes else None
            key.append(value)
        return tuple(key)

    def check_save(self, kind, node_id, merged):
        """Server-side refusals: a second cable on an interface; a uniqueness constraint."""
        if kind == "DcimCable":       # one cable per interface, as Infrahub refuses a second connector
            for i, n in self.nodes.items():
                if i != node_id and n["kind"] == "DcimCable" and \
                        set(n["data"].get("connected_endpoints") or []) & set(merged.get("connected_endpoints") or []):
                    raise ValueError(f"interface already cabled by {n['data'].get('name')}")
        for fields in UNIQUE.get(kind, []):
            key = tuple(merged.get(f) for f in fields)
            clash = [i for i, n in self.nodes.items() if i != node_id and n["kind"] == kind
                     and tuple(n["data"].get(f) for f in fields) == key]
            if clash:
                raise ValueError(f"{kind} uniqueness {fields}={key} held by {clash[0]}")

    def store(self, node_id, merged):
        self.nodes[node_id]["data"] = merged

    def find(self, kind, key):
        return next((i for i, n in self.nodes.items() if n["kind"] == kind and self.hfid(kind, n["data"]) == key),
                    None)

    async def create(self, kind, data):
        return FakeNode(self, kind, data)

    async def get(self, kind, id=None, raise_when_missing=True, include=None, **filters):
        for node_id, n in self.nodes.items():
            if n["kind"] != kind:
                continue
            ok = node_id == id if id is not None else all(
                (n["data"].get(f.split("__")[0]) in v) if f.endswith("__ids") else n["data"].get(f.split("__")[0]) == v
                for f, v in filters.items())
            if ok:
                return FakeNode(self, kind, n["data"], node_id)
        if raise_when_missing:
            raise KeyError((kind, id, filters))
        return None

    async def filters(self, kind, **filters):
        out = []
        for node_id, n in self.nodes.items():
            if n["kind"] == kind and all(n["data"].get(f.split("__")[0]) in v for f, v in filters.items()):
                out.append(FakeNode(self, kind, n["data"], node_id))
        return out

    def run(self, cls, pod: str, query: dict | None = None):
        """One generator run with tracking: members not touched again are deleted at the end."""
        definition = "pod_central" if pod.endswith("BORDER") else "pod_site"
        self.group_context = FakeGroupContext()
        gen = cls.__new__(cls)
        gen.client = self
        asyncio.run(gen.generate(query or data(pod)))
        new = self.group_context.saved
        for node_id in self.groups.get((definition, pod), set()) - new:
            if node_id in self.nodes:
                self.deleted.append((node_id, self.nodes.pop(node_id)))
                self.changes += 1
        self.groups[(definition, pod)] = set(new)

    def of_kind(self, kind):
        return {self.hfid(kind, n["data"]): n["data"] for n in self.nodes.values() if n["kind"] == kind}


def shell():
    if "infrahub_sdk.generator" not in sys.modules:
        try:
            import infrahub_sdk.generator  # noqa: F401
        except ImportError:
            gen = types.ModuleType("infrahub_sdk.generator")

            class InfrahubGenerator:
                def __init__(self, client):
                    self.client = client

            gen.InfrahubGenerator = InfrahubGenerator
            sys.modules.setdefault("infrahub_sdk", types.ModuleType("infrahub_sdk"))
            sys.modules["infrahub_sdk.generator"] = gen
    spec = importlib.util.spec_from_file_location("pod_site_under_test", ROOT / "generators/pod_site.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.PodSiteGenerator


Gen = shell()


class _Context:
    """Group context stand-in for one stage: saves still join the group; add_related_nodes is replaced."""

    def __init__(self, real, add):
        self.real, self.saved, self._add = real, real.saved, add

    async def add_related_nodes(self, ids, update_group_context=None):
        await self._add(self.real, ids)


class SkipsWithoutGroup(Gen):
    """Broken speed-up: an object stored as planned is skipped and never put in the run's group."""

    async def save_all(self, pod, stage, items):
        async def nothing(real, ids):
            return None
        real, self.client.group_context = self.client.group_context, _Context(self.client.group_context, nothing)
        try:
            return await super().save_all(pod, stage, items)
        finally:
            self.client.group_context = real


class NotAwaited(Gen):
    """The commit a293997 bug: the async add_related_nodes called without await, so it never runs."""

    async def save_all(self, pod, stage, items):
        async def unawaited(real, ids):
            coro = real.add_related_nodes(ids)
            coro.close()      # what an un-awaited coroutine amounts to: it never runs
        real, self.client.group_context = self.client.group_context, _Context(self.client.group_context, unawaited)
        try:
            return await super().save_all(pod, stage, items)
        finally:
            self.client.group_context = real


class SavesAll(Gen):
    """Old behaviour: every planned object is saved on every run, changed or not."""

    async def existing(self, unique):
        return {}


class NeverResaves(Gen):
    """Broken: any stored object counts as unchanged, so a changed value is never written back."""

    def unchanged(self, body, record, types):
        return True


class OldCreateOnly(Gen):
    """Old behaviour (commit a293997): the border run creates the pod-pool super-spine ports of planned pods when
    absent, and when they exist only adds them to its group (add_related_nodes) without saving them."""

    async def generate(self, data):
        await super().generate(data)
        plan = P.build(P.parse(data))
        if not plan.pod.endswith("BORDER"):
            return
        ctx = P.Ctx(P.parse(data))
        model = P.device_type(ctx.design["super_spine_model"], "ss")
        owned = P.owned_pod_ports(ctx, model)
        for name, _plane, _box in P.super_spines(ctx):
            device = await self.client.get(kind="DcimDevice", name__value=name)
            for port in sorted(owned):
                found = await self.client.get(kind="InterfacePhysical", device__ids=[device.id], name__value=port,
                                              raise_when_missing=False)
                if found is None:
                    await self.upsert("InterfacePhysical", {"name": port, "device": device.id, "description": "",
                                                            "status": "free", "role": None})
                else:
                    self.client.group_context.add_related_nodes(ids=[found.id])


class RoleKeptWhenFree(Gen):
    """Old behaviour: a free port is written without a role, so its old role stays."""

    async def upsert(self, kind, data):
        if kind.startswith("Interface") and data.get("role") is None:
            data = {k: v for k, v in data.items() if k != "role"}
        return await super().upsert(kind, data)


def rerun_problems(cls) -> list[str]:
    """Build both pods, rerun both: a rerun must change and delete nothing."""
    c = FakeClient()
    for pod in PODS:
        c.run(cls, pod)
    first, counts = c.changes, {k: len(c.of_kind(k)) for k in ("IpamPrefix", "InterfacePhysical", "DcimCable")}
    try:
        for pod in PODS:
            c.run(cls, pod)
    except ValueError as exc:      # a run stopped by what the rerun before it deleted
        return [f"rerun failed: {exc}"[:200]]
    problems = [f"deleted {n['kind']} {n['data'].get('prefix') or n['data'].get('name')}" for _i, n in c.deleted]
    problems += [f"{k}: {v} -> {len(c.of_kind(k))}" for k, v in counts.items() if len(c.of_kind(k)) != v]
    if c.changes != first + len(c.deleted):
        problems.append(f"{c.changes - first} changes on the rerun")
    return problems


def test_rerun_changes_and_deletes_nothing():
    assert rerun_problems(Gen) == []


@pytest.mark.parametrize("old", [SkipsWithoutGroup, NotAwaited, OldCreateOnly], ids=lambda c: c.__name__)
def test_rerun_negative_controls(old):
    assert rerun_problems(old), f"{old.__name__}: the rerun check did not see the tracking loss"


def test_objects_written():
    c = FakeClient()
    for pod in PODS:
        c.run(Gen, pod)
    devices = c.of_kind("DcimDevice")
    assert len(devices) == 18 + 12 + 12     # + 10 firewall units, 2 ISP routers
    plans = [P.build(P.parse(data(p))) for p in PODS]
    cables = c.of_kind("DcimCable")
    assert len(cables) == sum(len(p.links) for p in plans) == 48 + 40 + 64
    intf_by_id = {i: n["data"] for i, n in c.nodes.items() if n["kind"] == "InterfacePhysical"}
    for p in plans:
        for lk in p.links:
            ends = cables[(P.cable_name(lk),)]["connected_endpoints"]
            got = {(c.nodes[intf_by_id[e]["device"]]["data"]["name"], intf_by_id[e]["name"]) for e in ends}
            assert got == {(lk.a_device, lk.a_interface), (lk.b_device, lk.b_interface)}
    for dv in devices.values():
        primary = c.nodes[dv["primary_address"]]["data"]
        mgmt = "eth0" if dv["role"] in ("firewall", "isp_router") else "Management1"     # stand-ins
        assert primary["description"] == f"{dv['name']} {mgmt}"
        assert dv["site"] == "LocationSite:DC1" and dv["pod"].startswith("FabricPod:")
        assert dv["hall"] == ("LocationHall:DC1-CENTRAL" if dv["pod"] == "FabricPod:DC1-BORDER"
                              else "LocationHall:DC1-H1")


def rerun_signature(cls) -> tuple[int, int, int]:
    """(interfaces removed, interfaces added, cables whose endpoints changed) over a rerun of both pods."""
    c = FakeClient()
    for pod in PODS:
        c.run(cls, pod)
    before = {i for i, n in c.nodes.items() if n["kind"] == "InterfacePhysical"}
    cables = {k: v["connected_endpoints"] for k, v in c.of_kind("DcimCable").items()}
    for pod in PODS:
        c.run(cls, pod)
    after = {i for i, n in c.nodes.items() if n["kind"] == "InterfacePhysical"}
    moved = sum(1 for k, v in c.of_kind("DcimCable").items() if cables.get(k) != v["connected_endpoints"])
    return len(before - after), len(after - before), moved


def test_rerun_signature_matches_live_failure_only_for_old_code():
    assert rerun_signature(Gen) == (0, 0, 0)
    assert rerun_signature(OldCreateOnly) == (64, 32, 32)      # the rerun: removed 64, added 32, 32 cables


def test_border_run_never_writes_pod_ports_and_reports_stale(capsys):
    c = FakeClient()
    for pod in PODS:
        c.run(Gen, pod)
    port = c.of_kind("InterfacePhysical")[("DC1-SS1A", "Ethernet1/1")]
    assert port["role"] == "fabric" and port["description"] == "DC1-POD01-S1 Ethernet49/1"
    assert ("DC1-SS1A", "Ethernet5/1") not in c.of_kind("InterfacePhysical")    # DC1-POD02 not built: no port
    border = data("DC1-BORDER")
    pods = border["FabricPod"]["edges"][0]["node"]["site"]["node"]["pods"]["edges"]
    pods[:] = [e for e in pods if e["node"]["name"]["value"] != "DC1-POD01"]
    changes = c.changes
    capsys.readouterr()
    c.run(Gen, "DC1-BORDER", border)
    assert c.changes == changes and c.of_kind("InterfacePhysical")[("DC1-SS1A", "Ethernet1/1")] == port
    out = capsys.readouterr().out
    assert "32 still described" in out and "DC1-SS1A Ethernet1/1" in out


def free_port_problems(cls) -> list[str]:
    """A leaf server port that the design no longer uses is written free with no role and no description."""
    c = FakeClient()
    for pod in PODS:
        c.run(cls, pod)
    pod = data("DC1-POD01")
    design = pod["FabricDesign"]["edges"][0]["node"]
    design["leaf_server_ports"]["value"] = design["leaf_server_ports"]["value"][:-1]
    design["servers_per_rack"]["value"] -= 1
    c.run(cls, "DC1-POD01", pod)
    port = c.of_kind("InterfacePhysical")[("DC1-POD01-L1", "Ethernet32")]
    return [] if (port["status"], port["description"], port["role"]) == ("free", "", None) else [str(port)]


def test_free_port_loses_role():
    assert free_port_problems(Gen) == []


def test_free_port_negative_control():
    assert free_port_problems(RoleKeptWhenFree), "a stale role was not seen"


def test_pod_before_border_stops():
    c = FakeClient()
    with pytest.raises(ValueError, match="run the border pod"):
        c.run(Gen, "DC1-POD01")


def test_retyped_pod_releases_slice():
    border = data("DC1-BORDER")
    plan = P.build(P.parse(border))
    assert ("DC1-SS1A", "Ethernet1/1") not in plan.released
    for e in border["FabricPod"]["edges"][0]["node"]["site"]["node"]["pods"]["edges"]:
        if e["node"]["name"]["value"] == "DC1-POD01":
            e["node"]["pod_type"]["node"]["uplink_pattern"]["value"] = "direct_to_all_super_spines"
    assert ("DC1-SS1A", "Ethernet1/1") in P.build(P.parse(border)).released


def test_pod_types_must_share_links_per_super_spine():
    d = data("DC1-POD01")
    P.build(P.parse(d))
    bad = copy.deepcopy(d)
    for e in bad["FabricPod"]["edges"][0]["node"]["site"]["node"]["pods"]["edges"]:
        if e["node"]["name"]["value"] == "DC1-POD02":
            e["node"]["pod_type"]["node"]["links_per_super_spine"]["value"] = 2
    with pytest.raises(P.PlanError, match="links_per_super_spine"):
        P.build(P.parse(bad))


PLANNED_KINDS = ("IpamPrefix", "IpamIPAddress", "FabricAutonomousSystem", "LocationRack", "DcimDevice",
                 "InterfacePhysical", "InterfaceVirtual", "DcimCable", "FabricEsiPair", "FabricSegment",
                 "FabricAttachment", "FabricL2Vlan")


def rerun_saves(cls) -> list[str]:
    """Kinds saved by a rerun of both pods over what the first runs wrote."""
    c = FakeClient()
    for pod in PODS:
        c.run(cls, pod)
    c.saves.clear()
    for pod in PODS:
        c.run(cls, pod)
    return [k for k in c.saves if k in PLANNED_KINDS]


def test_rerun_saves_no_unchanged_object():
    assert rerun_saves(Gen) == []


def test_rerun_saves_negative_control():
    assert len(rerun_saves(SavesAll)) > 1000, "a rerun that saves every object was not seen"


def changed_problems(cls) -> list[str]:
    """A value changed in Infrahub outside the run is written back by the rerun, and only that object is saved."""
    c = FakeClient()
    for pod in PODS:
        c.run(cls, pod)
    port = next(i for i, n in c.nodes.items() if n["kind"] == "InterfacePhysical"
                and c.hfid("InterfacePhysical", n["data"]) == ("DC1-POD01-L1", "Ethernet49/1"))
    planned = c.nodes[port]["data"]["description"]
    c.nodes[port]["data"]["description"] = "edited by hand"
    c.saves.clear()
    c.run(cls, "DC1-POD01")
    problems = [] if c.nodes[port]["data"]["description"] == planned else ["description not restored"]
    saved = [k for k in c.saves if k in PLANNED_KINDS]
    return problems + ([] if saved == ["InterfacePhysical"] else [f"saved {saved[:5]}"])


def test_changed_object_is_saved_alone():
    assert changed_problems(Gen) == []


def test_changed_object_negative_control():
    assert changed_problems(NeverResaves), "a changed value left as is was not seen"


def test_reads_page_through_results():
    c = FakeClient()
    for pod in PODS:
        c.run(Gen, pod)
    q = c.queries
    c.run(Gen, "DC1-POD01")
    interfaces = len(P.build(P.parse(data("DC1-POD01"))).interfaces)
    size = data("DC1-POD01")["FabricDesign"]["edges"][0]["node"]["generator_read_page_size"]["value"]
    assert c.queries - q > interfaces // size      # chunked and paged, never one unbounded query


def stored(c, kind, key):
    return next(i for i, n in c.nodes.items() if n["kind"] == kind and c.hfid(kind, n["data"]) == key)


def resave_problems(cls, kind, key, field, value) -> list[str]:
    """A relationship changed in Infrahub outside the run (one peer or a peer set) is written back by the rerun, and
    only that object is saved."""
    c = FakeClient()
    for pod in PODS:
        c.run(cls, pod)
    node = stored(c, kind, key)
    planned = copy.deepcopy(c.nodes[node]["data"][field])
    c.nodes[node]["data"][field] = value(c, planned)
    c.saves.clear()
    c.run(cls, "DC1-POD01")
    problems = [] if c.nodes[node]["data"][field] == planned else [f"{field} not restored"]
    saved = [k for k in c.saves if k in PLANNED_KINDS]
    return problems + ([] if saved == [kind] else [f"saved {saved[:5]}"])


RESAVES = {
    "one": ("DcimDevice", ("DC1-POD01-L1",), "location", lambda c, v: stored(c, "LocationRack", ("DC1-POD01-R2",))),
    "many": ("InterfacePhysical", ("DC1-POD01-L1", "Management1"), "ip_addresses", lambda c, v: []),
    "cable": ("DcimCable", None, "connected_endpoints", lambda c, v: list(reversed(v))[:1]),
}


@pytest.mark.parametrize("case", sorted(RESAVES))
def test_changed_relationship_is_saved_alone(case):
    kind, key, field, value = RESAVES[case]
    if key is None:
        c = FakeClient()
        for pod in PODS:
            c.run(Gen, pod)
        key = next(c.hfid(kind, n["data"]) for n in c.nodes.values() if n["kind"] == kind
                   and n["data"].get("pod") == "FabricPod:DC1-POD01")
    assert resave_problems(Gen, kind, key, field, value) == []


@pytest.mark.parametrize("case", sorted(RESAVES))
def test_changed_relationship_negative_control(case):
    kind, key, field, value = RESAVES[case]
    if key is None:
        c = FakeClient()
        for pod in PODS:
            c.run(NeverResaves, pod)
        key = next(c.hfid(kind, n["data"]) for n in c.nodes.values() if n["kind"] == kind
                   and n["data"].get("pod") == "FabricPod:DC1-POD01")
    assert resave_problems(NeverResaves, kind, key, field, value), "a changed relationship left as is was not seen"


def test_key_matched_by_two_records_is_saved():
    """Two stored records answer one planned key: the run cannot tell which is its object, so it saves."""
    c = FakeClient()
    for pod in PODS:
        c.run(Gen, pod)
    rack = stored(c, "LocationRack", ("DC1-POD01-R1",))
    c.nodes["LocationRack#twin"] = {"kind": "LocationRack", "data": dict(c.nodes[rack]["data"])}
    c.saves.clear()
    c.run(Gen, "DC1-POD01")
    assert "LocationRack" in c.saves




def test_ip_notation_compares_equal_only_on_ip_fields():
    """Another notation of the same address is equal on an IPHost/IPNetwork field, never on a text field."""
    same = Gen.unchanged.__globals__["same"]
    rec = {"f": {"value": "2001:0db8:0::1/64"}}
    assert same({"f": "2001:db8::1/64"}, rec, {"f": "ip"})
    assert not same({"f": "2001:db8::1/64"}, rec, {"f": "attribute"})
    assert not same({"f": "2001:db8::2/64"}, rec, {"f": "ip"})


def test_many_relationship_with_fewer_edges_than_count_is_not_equal():
    """A peer list cut short (count above the edges returned) never compares equal."""
    same = Gen.unchanged.__globals__["same"]
    rec = {"m": {"count": 2, "edges": [{"node": {"id": "a"}}]}}
    assert not same({"m": ["a"]}, rec, {"m": "many"})
    assert same({"m": ["a"]}, {"m": {"count": 1, "edges": [{"node": {"id": "a"}}]}}, {"m": "many"})


# ---------------------------------------------------------------- read page size from the design
class QueryLog(FakeClient):
    """FakeClient that keeps every read query text, to check the limit and the filter chunk of each."""

    def __init__(self):
        super().__init__()
        self.texts: list[str] = []

    async def execute_graphql(self, query):
        self.texts.append(query)
        return await super().execute_graphql(query)


def with_read_size(pod: str, size) -> dict:
    d = copy.deepcopy(data(pod))
    node = d["FabricDesign"]["edges"][0]["node"]
    if size is ...:
        del node["generator_read_page_size"]
    else:
        node["generator_read_page_size"]["value"] = size
    return d


def read_size_problems(size: int, client_size: int, cls=Gen) -> list[str]:
    """Rerun with FabricDesign.generator_read_page_size = size and the client's own pagination_size = client_size:
    every read is paged by the design value and every filter chunk holds at most that many values."""
    c = QueryLog()
    c.pagination_size = client_size
    for pod in PODS:
        c.run(cls, pod, with_read_size(pod, size))
    c.texts.clear()
    before = c.changes
    c.run(cls, "DC1-POD01", with_read_size("DC1-POD01", size))
    problems, full = [], False
    for text in c.texts:
        kind, _f, values, _x, limit, offset, _s = QUERY.match(text).groups()
        if int(limit) != size:
            problems.append(f"{kind}: limit {limit}, want {size}")
        if int(offset) % size:
            problems.append(f"{kind}: offset {offset} not a page of {size}")
        n = len(json.loads(values))
        if kind not in Gen.read.__globals__["INTERFACE_KINDS"]:
            if n > size:
                problems.append(f"{kind}: filter chunk of {n} values, more than {size}")
            full = full or n == size
    if not full:
        problems.append(f"no filter chunk filled to {size}: chunks not split by the design value")
    if c.changes - before:
        problems.append(f"rerun changed {c.changes - before} objects")
    return problems


@pytest.mark.parametrize("size", [3, 11])
def test_read_page_size_comes_from_the_design(size):
    assert read_size_problems(size, client_size=7) == []


class ClientSize(Gen):
    """The old read: paged by the client's own pagination size, not the design value."""

    def set_concurrency(self, design):
        super().set_concurrency(design)
        self.read_page_size = self.client.pagination_size


def test_read_page_size_negative_control():
    assert read_size_problems(3, client_size=7, cls=ClientSize), "a read paged by the client size was not seen"


@pytest.mark.parametrize("bad", [..., None, 0, -1, 2.5, "50"])
def test_read_page_size_required_and_whole(bad):
    c = FakeClient()
    with pytest.raises(ValueError, match="generator_read_page_size"):
        c.run(Gen, PODS[0], with_read_size(PODS[0], bad))
    assert c.changes == 0
