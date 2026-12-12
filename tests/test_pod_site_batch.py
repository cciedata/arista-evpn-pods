"""Batched saves in the generator shell: the result equals the serial
one object for object, whatever order the batch tasks complete in; a rerun changes nothing; a failing save stops the
run with the failed object named. Each check has a negative control: a broken copy, in a subclass, makes the same
check fail. The concurrency value reaches the shell through the pod_site query; the pod fixtures are rebuilt with
scripts/build_pod_fixture.py.
"""
from __future__ import annotations

import copy
import ipaddress
import random

import pytest

from generators import pod_plan as P
from tests.test_pod_site_shell import BATCH_SOURCE, PODS, Batch, FakeClient, Gen, SkipsWithoutGroup, data

ALL = ("DC1-BORDER", "DC1-POD01", "DC2-BORDER", "DC2-POD01")     # run order: border pods first


class Serial(Gen):
    """Reference: every save awaited one after the other, in plan order."""

    async def save_all(self, pod, stage, items):
        out = {}
        for key, kind, body in items:
            out[key] = await self.upsert(kind, body)
        return out


class ShuffledClient(FakeClient):
    """Batch tasks start in a seeded random order, so they also complete out of plan order."""

    def __init__(self, seed=0):
        super().__init__()
        self.rng = random.Random(seed)

    async def create_batch(self, return_exceptions=False):
        batch = await super().create_batch(return_exceptions)
        execute = batch.execute

        async def shuffled():
            self.rng.shuffle(batch._tasks)
            async for item in execute():
                yield item

        batch.execute = shuffled
        return batch


class ByPosition(Gen):
    """Broken: results mapped to keys by completion order instead of by the key the batch returns."""

    async def execute(self, pod, stage, tasks):
        done = await super().execute(pod, stage, tasks)
        return dict(zip(tasks, done.values(), strict=True))


class Swallows(Gen):
    """Broken: failed saves of a stage are dropped and the run goes on."""

    async def execute(self, pod, stage, tasks):
        batch = await self.client.create_batch(return_exceptions=True)
        for key, (task, kwargs, _label) in tasks.items():
            batch.add(task=task, node=key, **kwargs)
        return {k: r async for k, r in batch.execute() if not isinstance(r, BaseException)}


def canonical(c: FakeClient) -> dict:
    """Every node by (kind, human-friendly id), with every reference to another node written as that node's key."""
    ref = {i: (n["kind"], c.hfid(n["kind"], n["data"])) for i, n in c.nodes.items()}
    assert len(set(ref.values())) == len(ref), "two nodes share one human-friendly id"

    def conv(v):
        if isinstance(v, list):
            return [conv(x) for x in v]
        return ref.get(v, v) if isinstance(v, str) else v

    return {ref[i]: {k: conv(v) for k, v in n["data"].items()} for i, n in c.nodes.items()}


def build(cls, client, pods=ALL) -> FakeClient:
    for pod in pods:
        client.run(cls, pod)
    return client


def equal_problems(cls) -> list[str]:
    serial = canonical(build(Serial, FakeClient()))
    problems = []
    for seed in range(3):
        try:
            got = canonical(build(cls, ShuffledClient(seed)))
        except Exception as exc:       # a broken copy may fail outright; that is a difference too
            problems.append(f"seed {seed}: {exc!r}"[:200])
            continue
        problems += [f"seed {seed}: {k} differs" for k in sorted(set(serial) | set(got), key=str)
                     if serial.get(k) != got.get(k)][:5]
    return problems


def test_batched_equals_serial():
    assert equal_problems(Gen) == []


def test_batched_equals_serial_negative_control():
    assert equal_problems(ByPosition), "results mapped by completion order were not seen"


def rerun_problems(cls) -> list[str]:
    c = build(cls, ShuffledClient(1))
    ids, nodes, changes = set(c.nodes), canonical(c), c.changes
    try:
        build(cls, c)
    except Exception as exc:       # a run stopped by what the previous rerun deleted
        return [f"rerun failed: {exc!r}"[:200]]
    problems = [f"deleted {n['kind']} {n['data'].get('name') or n['data'].get('address')}" for _i, n in c.deleted][:5]
    if c.changes != changes + len(c.deleted):
        problems.append(f"{c.changes - changes} changes on the rerun")
    if set(c.nodes) != ids or canonical(c) != nodes:
        problems.append("node ids or data changed on the rerun")
    return problems


def test_batched_rerun_changes_nothing():
    assert rerun_problems(Gen) == []


def test_batched_rerun_negative_control():
    assert rerun_problems(SkipsWithoutGroup), "objects skipped and left out of the group were not seen"


class FailOne(FakeClient):
    """The server refuses one interface save."""

    target = ("InterfacePhysical", ("DC1-POD01-L1", "Ethernet1"))

    def check_save(self, kind, node_id, merged):
        if (kind, self.hfid(kind, merged)) == self.target:
            raise ValueError("refused by the server")
        super().check_save(kind, node_id, merged)


def failure_problems(cls) -> list[str]:
    c = build(Gen, FailOne(), PODS[:1])
    try:
        c.run(cls, "DC1-POD01")
    except Exception as exc:
        msg = str(exc)
        problems = [] if "1 of" in msg and "InterfacePhysical DC1-POD01-L1 Ethernet1" in msg and \
            "refused by the server" in msg else [f"unclear message: {msg[:200]}"]
    else:
        return ["the run succeeded with a failed save"]
    plan = P.build(P.parse(data("DC1-POD01")))
    ports = set(c.of_kind("InterfacePhysical"))       # a refused create leaves an empty node: not a planned key
    physical = {(i.device, i.name) for i in plan.interfaces if not i.virtual}
    if physical - ports != {FailOne.target[1]}:
        problems.append(f"{len(physical - ports)} planned ports not saved: the stage did not finish")
    if any(n["pod"] == "FabricPod:DC1-POD01" for n in c.of_kind("DcimCable").values()):
        problems.append("a later stage ran after the failure")
    return problems


def test_failed_save_fails_the_run():
    assert failure_problems(Gen) == []


def test_failed_save_negative_control():
    assert failure_problems(Swallows), "a swallowed save failure was not seen"


def test_concurrency_comes_from_the_design():
    c = build(Gen, FakeClient(), PODS)
    limit = data(PODS[0])["FabricDesign"]["edges"][0]["node"]["generator_max_concurrent_saves"]["value"]
    assert set(c.batches) == {limit} and c.peak == limit      # saves really overlap, never more than the limit
    s = build(Serial, FakeClient(), PODS)
    assert s.peak == 1, "negative control: the serial shell overlapped saves"
    for bad in (None, 0):
        d = copy.deepcopy(data(PODS[0]))
        d["FabricDesign"]["edges"][0]["node"]["generator_max_concurrent_saves"]["value"] = bad
        c = FakeClient()
        with pytest.raises(ValueError, match="generator_max_concurrent_saves"):
            c.run(Gen, PODS[0], d)
        assert c.changes == 0


def test_fake_batch_semantics():
    """The batch used here yields every result with its node and returns exceptions only when asked."""
    import asyncio

    async def ok(x):
        return x

    async def bad():
        raise ValueError("x")

    async def collect(return_exceptions):
        b = Batch(max_concurrent_execution=2, return_exceptions=return_exceptions)
        b.add(task=ok, node="a", x=1)
        b.add(task=bad, node="b")
        return {n: r async for n, r in b.execute()}

    got = asyncio.run(collect(True))
    assert got["a"] == 1 and isinstance(got["b"], ValueError)
    with pytest.raises(ValueError):
        asyncio.run(collect(False))


def ipam_order_problems(client) -> list[str]:
    """No address save starts before every prefix save of the run has finished, and a prefix containing another is
    saved (finished) before the contained one starts."""
    log = client.log
    problems = []
    last_prefix_end = max((i for i, (ev, kind, _k) in enumerate(log) if ev == "end" and kind == "IpamPrefix"),
                          default=-1)
    early = [k for i, (ev, kind, k) in enumerate(log) if ev == "start" and kind == "IpamIPAddress"
             and i < last_prefix_end]
    if early:
        problems.append(f"{len(early)} address saves started before the last prefix save ended, first {early[0]}")
    end = {k: i for i, (ev, kind, k) in enumerate(log) if ev == "end" and kind == "IpamPrefix"}
    start = {k: i for i, (ev, kind, k) in enumerate(log) if ev == "start" and kind == "IpamPrefix"}
    nets = {k: ipaddress.ip_network(k) for k in start}
    for outer, a in nets.items():
        for inner, b in nets.items():
            if outer != inner and a.version == b.version and b.subnet_of(a) and end[outer] > start[inner]:
                problems.append(f"{inner} started before {outer}, which contains it, was saved")
    return problems[:5]


@pytest.mark.parametrize("pod", ALL)
def test_prefixes_before_addresses_and_parents_first(pod):
    c = build(Gen, ShuffledClient(2), ALL[:ALL.index(pod)])
    c.log.clear()
    c.run(Gen, pod)
    assert ipam_order_problems(c) == []


@pytest.mark.skipif(BATCH_SOURCE != "infrahub-sdk", reason="infrahub-sdk not installed: the batch tests ran on the "
                    "fallback copy of InfrahubBatch (tests/test_pod_site_shell.py sdk_batch)")
def test_batch_tests_ran_on_the_sdk_class():
    from infrahub_sdk.batch import InfrahubBatch
    print(f"batch tests ran on {BATCH_SOURCE}: {Batch.__module__}.{Batch.__name__}")
    assert Batch is InfrahubBatch


class FailPorts(FakeClient):
    """The server refuses every physical port save of DC1-POD01-L1."""

    def check_save(self, kind, node_id, merged):
        if kind == "InterfacePhysical" and self.hfid(kind, merged)[0] == "DC1-POD01-L1":
            raise ValueError("refused by the server")
        super().check_save(kind, node_id, merged)


def test_every_failed_save_is_listed_up_to_the_design_cap():
    """Every failed key is listed, one per line, up to FabricDesign.generator_save_errors_listed, then '+N more'."""
    d = data("DC1-POD01")
    cap = d["FabricDesign"]["edges"][0]["node"]["generator_save_errors_listed"]["value"]
    plan = P.build(P.parse(d))
    failing = sorted(i.name for i in plan.interfaces if i.device == "DC1-POD01-L1" and not i.virtual)
    assert len(failing) > cap
    c = build(Gen, FailPorts(), PODS[:1])
    with pytest.raises(Exception) as err:
        c.run(Gen, "DC1-POD01", d)
    lines = str(err.value).splitlines()
    listed = [ln for ln in lines if "InterfacePhysical DC1-POD01-L1 " in ln and "refused by the server" in ln]
    assert f"{len(failing)} of " in lines[0]
    assert len(listed) == cap and lines[-1].strip() == f"+{len(failing) - cap} more"
