"""config_targets generator against the tracking fake SDK of test_pod_site_shell: one run (target FabricDesign)
sets all three config groups; exact members by role, a rerun changes nothing, a device whose role changes leaves
its old group; negative control: an add-only member update."""
from __future__ import annotations

import asyncio
import importlib.util

import pytest

from tests.test_pod_site_shell import PODS, ROOT, FakeClient, FakeGroupContext, Gen

GROUPS = ("leaf-config-targets", "pod-spine-config-targets", "super-spine-config-targets",
          "border-leaf-config-targets", "service-leaf-config-targets", "dci-config-targets", "edge-config-targets",
          "dmz-config-targets")


def _module():
    spec = importlib.util.spec_from_file_location("config_targets_under_test", ROOT / "generators/config_targets.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CT = _module()


class AddOnly(CT.ConfigTargetsGenerator):
    """Old-style update: new members are added, members whose role changed are never removed."""

    async def generate(self, data):
        for _name, (group_id, devices) in CT.wanted_members(data).items():
            group = await self.client.get(kind="CoreStandardGroup", id=group_id, include=["members"])
            group.members.extend(devices)
            await group.save()


class PlainAssign(CT.ConfigTargetsGenerator):
    """Code of 9a225a0: a plain list assigned to group.members (crashed save on the live server)."""

    async def generate(self, data):
        for _name, (group_id, devices) in CT.wanted_members(data).items():
            group = await self.client.get(kind="CoreStandardGroup", id=group_id, include=["members"])
            group.members = devices
            await group.save()


def test_plain_list_assignment_fails_like_the_sdk():
    with pytest.raises(AttributeError, match="initialized"):
        run_config(built(), PlainAssign)


def built() -> FakeClient:
    c = FakeClient()
    for pod in PODS:
        c.run(Gen, pod)
    for g in (*GROUPS, "pod-central-targets"):
        c.nodes[f"CoreStandardGroup:{g}"] = {"kind": "CoreStandardGroup", "data": {"name": g, "description": g}}
    return c


def query(c: FakeClient) -> dict:
    devices = [{"node": {"id": i, "name": {"value": n["data"]["name"]}, "role": {"value": n["data"]["role"]}}}
               for i, n in sorted(c.nodes.items()) if n["kind"] == "DcimDevice"]
    groups = [{"node": {"id": i, "name": {"value": n["data"]["name"]}}}
              for i, n in sorted(c.nodes.items()) if n["kind"] == "CoreStandardGroup"]
    return {"FabricDesign": {"edges": [{"node": {"id": "FabricDesign:global", "name": {"value": "global"}}}]},
            "CoreStandardGroup": {"edges": groups}, "DcimDevice": {"edges": devices}}


def run_config(c: FakeClient, cls) -> None:
    c.group_context = FakeGroupContext()
    gen = cls.__new__(cls)
    gen.client = c
    asyncio.run(gen.generate(query(c)))
    new = c.group_context.saved
    for node_id in c.groups.get(("config_targets", "global"), set()) - new:
        c.nodes.pop(node_id, None)
        c.changes += 1
    c.groups[("config_targets", "global")] = set(new)


def members(c: FakeClient, group: str) -> set[str]:
    return {c.nodes[i]["data"]["name"] for i in c.nodes[f"CoreStandardGroup:{group}"]["data"].get("members", [])}


def by_role(c: FakeClient, roles) -> set[str]:
    return {n["data"]["name"] for n in c.nodes.values() if n["kind"] == "DcimDevice" and n["data"]["role"] in roles}


def test_members_exact_and_rerun_unchanged():
    c = built()
    run_config(c, CT.ConfigTargetsGenerator)
    for g in GROUPS:
        assert members(c, g) == by_role(c, {r for r, t in CT.ROLE_GROUP.items() if t == g})
    assert [len(members(c, g)) for g in GROUPS] == [8, 4, 8, 2, 2, 2, 2, 2]   # 30 startup-configs
    assert members(c, "pod-central-targets") == set()             # other groups untouched
    assert c.nodes["CoreStandardGroup:leaf-config-targets"]["data"]["description"] == "leaf-config-targets"
    changes = c.changes
    run_config(c, CT.ConfigTargetsGenerator)
    assert c.changes == changes and all(f"CoreStandardGroup:{g}" in c.nodes for g in GROUPS)


def role_change_problems(cls) -> list[str]:
    c = built()
    run_config(c, cls)
    assert "DC1-POD01-L1" in members(c, "leaf-config-targets")
    device = next(n for n in c.nodes.values() if n["kind"] == "DcimDevice" and n["data"]["name"] == "DC1-POD01-L1")
    device["data"]["role"] = "pod_spine"
    run_config(c, cls)
    problems = []
    if "DC1-POD01-L1" in members(c, "leaf-config-targets"):
        problems.append("DC1-POD01-L1 still a leaf config target")
    if "DC1-POD01-L1" not in members(c, "pod-spine-config-targets"):
        problems.append("DC1-POD01-L1 not a pod spine config target")
    return problems


def test_role_change_leaves_old_group():
    assert role_change_problems(CT.ConfigTargetsGenerator) == []


def test_role_change_negative_control():
    assert role_change_problems(AddOnly) == ["DC1-POD01-L1 still a leaf config target"]


def test_missing_config_group_refused():
    c = built()
    del c.nodes["CoreStandardGroup:pod-spine-config-targets"]
    with pytest.raises(ValueError, match="config groups missing"):
        CT.wanted_members(query(c))
