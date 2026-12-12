"""Generator config_targets: sets each artifact target group's members to exactly the devices of its role.

Target: the single FabricDesign object (group config-sync-targets); ONE run writes the members of all three config
groups, so this generator is their only writer. Groups cannot be members of other groups, so the
groups themselves are not targets. Device upserts in pod_site never set member_of_groups: that relationship also
carries the generator tracking-group membership, and a full-list upsert there would strip it on every run.
Each group is fetched with its fields, its member set made exact with the relationship manager, and saved (no
upsert from partial data, which could send the description as null), so a rerun with the same devices changes nothing.
"""
from __future__ import annotations

from infrahub_sdk.generator import InfrahubGenerator

# Schema names, not design values: device role dropdown value -> artifact target group
ROLE_GROUP = {
    "leaf": "leaf-config-targets",
    "pod_spine": "pod-spine-config-targets",
    "super_spine": "super-spine-config-targets",
    "border_leaf": "border-leaf-config-targets",     # border pod roles
    "service_leaf": "service-leaf-config-targets",
    "dci": "dci-config-targets",
    "edge": "edge-config-targets",
    "dmz": "dmz-config-targets",                     # L2-only DMZ pair
}


def wanted_members(data: dict) -> dict[str, tuple[str, list[str]]]:
    """{group name: (group id, sorted device ids whose role maps to it)} from the query result."""
    if len(data["FabricDesign"]["edges"]) != 1:
        raise ValueError("query must return exactly one FabricDesign")
    groups = {e["node"]["name"]["value"]: e["node"]["id"] for e in data["CoreStandardGroup"]["edges"]}
    missing = sorted(set(ROLE_GROUP.values()) - set(groups))
    if missing:
        raise ValueError(f"config groups missing in Infrahub: {missing}")
    out = {name: (groups[name], []) for name in sorted(set(ROLE_GROUP.values()))}
    for e in data["DcimDevice"]["edges"]:
        name = ROLE_GROUP.get(e["node"]["role"]["value"])
        if name:
            out[name][1].append(e["node"]["id"])
    return {name: (gid, sorted(ids)) for name, (gid, ids) in out.items()}


class ConfigTargetsGenerator(InfrahubGenerator):
    async def generate(self, data: dict) -> None:
        data = data.get("data", data)
        for name, (group_id, devices) in wanted_members(data).items():
            group = await self.client.get(kind="CoreStandardGroup", id=group_id, include=["members"])
            await set_members(group, devices)
            await group.save()            # saved on every run: this run stays the groups' one writer
            print(f"{name}: {len(devices)} members")


async def set_members(group, device_ids: list[str]) -> None:
    """Make group.members exactly device_ids with the SDK RelationshipManager (add / remove; no method replaces
    the list and a plain list assignment breaks save):
    https://docs.infrahub.app/python-sdk/sdk_ref/infrahub_sdk/node/relationship"""
    current = set(group.members.peer_ids)
    wanted = set(device_ids)
    for peer in sorted(current - wanted):      # a device whose role changed leaves the group
        group.members.remove(peer)
    for peer in sorted(wanted - current):
        group.members.add(peer)
