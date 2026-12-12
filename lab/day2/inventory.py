"""Inventory for the Day-2 runner: the nornir-infrahub InfrahubInventory plugin over DcimDevice, plus checks.

Plugin options (host_node, schema_mappings, group_mappings) per
https://docs.infrahub.app/nornir/references/plugins/infrahub_inventory. Paging: the infrahub-sdk paginates
transparently (https://docs.infrahub.app/python-sdk/guides/query_data); no paging code lives here.
Groups come from one-hop fields on DcimDevice: site.name, hall.name, pod.name, role. nornir-infrahub 1.x names a
group f"{first_attr}__{slugify(value)}", e.g. site__dc1, hall__h1, pod__dc1-pod01, role__pod-spine (slugify turns
_ into -), per nornir_infrahub/plugins/inventory/infrahub.py. A host without a hostname, or two hosts sharing one
hostname (a mapping value carried over from a previous host), make check_inventory raise.
"""
from __future__ import annotations

import difflib
import os
from collections.abc import Mapping
from dataclasses import dataclass, field

HOST_KIND = "DcimDevice"
SCHEMA_MAPPINGS = [
    {"name": "hostname", "mapping": "primary_address.address"},
    {"name": "platform", "mapping": "platform.name"},
]
GROUP_MAPPINGS = ["site.name", "hall.name", "pod.name", "role"]


class InventoryError(Exception):
    pass


@dataclass
class Inventory:
    hosts: dict[str, str] = field(default_factory=dict)  # host name -> management address
    groups: dict[str, list[str]] = field(default_factory=dict)  # group name -> sorted host names


def plugin_options(*, address: str, branch: str, token_env: str, defaults_file: str, group_file: str,
                   environ: Mapping[str, str] | None = None) -> dict:
    """InfrahubInventory options from explicit values; the token is read from the env var named by token_env."""
    env = os.environ if environ is None else environ
    if not address or not branch or not token_env or not defaults_file or not group_file:
        raise InventoryError("address, branch, token_env, defaults_file and group_file are all required")
    for f in (defaults_file, group_file):
        if not os.path.isfile(f):
            raise InventoryError(f"file not found: {f}")
    token = env.get(token_env)
    if not token:
        raise InventoryError(f"environment variable {token_env} is not set")
    return {"address": address, "branch": branch, "token": token,
            "defaults_file": defaults_file, "group_file": group_file,
            "host_node": {"kind": HOST_KIND},
            "schema_mappings": [dict(m) for m in SCHEMA_MAPPINGS], "group_mappings": list(GROUP_MAPPINGS)}


def check_inventory(nornir_inv) -> Inventory:
    """Duck-typed over a nornir Inventory. Raises when a host has no hostname or two hosts share one."""
    inv = Inventory()
    no_host = sorted(n for n, h in nornir_inv.hosts.items() if not getattr(h, "hostname", None))
    if no_host:
        raise InventoryError(f"{len(no_host)} host(s) without a hostname (primary_address): {no_host[:10]}")
    owner: dict[str, str] = {}
    for name, h in nornir_inv.hosts.items():
        if h.hostname in owner:
            raise InventoryError(f"hosts {owner[h.hostname]!r} and {name!r} share hostname {h.hostname!r}")
        owner[h.hostname] = name
        inv.hosts[name] = h.hostname
        for g in h.groups:
            inv.groups.setdefault(g.name, []).append(name)
    for g in inv.groups.values():
        g.sort()
    return inv


def load_inventory(options: dict) -> Inventory:
    """Load through Nornir with the InfrahubInventory plugin (needs nornir and nornir-infrahub)."""
    from nornir import InitNornir

    nr = InitNornir(runner={"plugin": "serial"}, logging={"enabled": False},
                    inventory={"plugin": "InfrahubInventory", "options": options})
    return check_inventory(nr.inventory)


def expand_waves(wave_exprs: list[list[str]], inv: Inventory) -> list[list[str]]:
    """Each wave = list of expressions; an expression is groups joined by '&' (intersection); a wave is the union.

    Unknown group, empty result, or a host in two waves raises InventoryError.
    """
    waves: list[list[str]] = []
    seen: dict[str, int] = {}
    for i, exprs in enumerate(wave_exprs):
        members: set[str] = set()
        for expr in exprs:
            sets = []
            for p in (x.strip() for x in expr.split("&")):
                if p not in inv.groups:
                    close = difflib.get_close_matches(p, inv.groups, n=5, cutoff=0.5)
                    raise InventoryError(f"wave {i}: unknown group {p!r} in {expr!r}; close matches: {close or 'none'}")
                sets.append(set(inv.groups[p]))
            hit = set.intersection(*sets)
            if not hit:
                raise InventoryError(f"wave {i}: expression {expr!r} matches no host")
            members |= hit
        dup = sorted(h for h in members if h in seen)
        if dup:
            raise InventoryError(f"wave {i}: hosts already in wave {seen[dup[0]]}: {dup[:5]}")
        seen.update({h: i for h in members})
        waves.append(sorted(members))
    return waves
