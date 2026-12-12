"""Cabled fabric links per device, from Infrahub (DcimCable -> connected_endpoints), for the intent cross-check.

parse_cables is pure and tested on a recorded-shape reply; fetch_cable_links does the paged GraphQL call through the
infrahub-sdk (the query shape follows queries/*_config.gql; it has not been run against a live Infrahub here).
"""
from __future__ import annotations

import os

PAGE = 500
QUERY = """
query cables($limit: Int!, $offset: Int!) {
  DcimCable(limit: $limit, offset: $offset) {
    count
    edges { node { connected_endpoints { edges { node {
      ... on InterfacePhysical { name { value } device { node { name { value } } } }
    } } } } }
  }
}
"""


def parse_cables(reply: dict, devices: set[str]) -> dict:
    """{device: {'links': [interface, ...]}} for cable ends on `devices` (a cable with an end on another device,
    e.g. a server, is not a fabric link and is ignored). A reply without DcimCable.edges raises ValueError."""
    edges = ((reply or {}).get("DcimCable") or {}).get("edges") if isinstance(reply, dict) else None
    if not isinstance(edges, list):
        raise ValueError("cable reply has no DcimCable.edges list")
    out: dict[str, dict] = {}
    for e in edges:
        ends = (((e or {}).get("node") or {}).get("connected_endpoints") or {}).get("edges")
        if not isinstance(ends, list):
            raise ValueError("cable without connected_endpoints.edges")
        parsed = []
        if len(ends) != 2:
            raise ValueError(f"cable with {len(ends)} endpoints (want 2)")
        for end in ends:
            n = (end or {}).get("node") or {}
            dev = (((n.get("device") or {}).get("node") or {}).get("name") or {}).get("value")
            name = (n.get("name") or {}).get("value")
            if not dev or not name:  # empty node = fragment/path does not match the live schema (e.g. not InterfacePhysical)
                raise ValueError(f"cable endpoint without device name or interface name: {end!r}"[:200])
            parsed.append((dev, name))
        if all(dev in devices for dev, name in parsed):  # fabric link: every end is a fabric device
            for dev, name in parsed:
                out.setdefault(dev, {"links": []})["links"].append(name)
    if not out:
        raise ValueError(f"no fabric cable links found among {len(edges)} cable(s) for {len(devices)} device(s)")
    for v in out.values():
        v["links"].sort()
    return out


def fetch_cable_links(a, devices: set[str]) -> dict:
    """Page through all DcimCable on the branch and return parse_cables of the combined edges."""
    from infrahub_sdk import Config, InfrahubClientSync

    client = InfrahubClientSync(address=a.inventory_url, config=Config(api_token=os.environ[a.token_env]))
    edges, offset, count = [], 0, None
    while True:
        r = client.execute_graphql(query=QUERY, variables={"limit": PAGE, "offset": offset}, branch_name=a.branch)
        page = (r.get("DcimCable") or {}).get("edges")
        if not isinstance(page, list):
            raise ValueError("cable reply has no DcimCable.edges list")
        count = (r.get("DcimCable") or {}).get("count")
        edges += page
        offset += PAGE
        if len(page) < PAGE:
            break
    if count != len(edges):  # no stable order is requested, so a short or repeated page shows up as a count mismatch
        raise ValueError(f"cable paging returned {len(edges)} cables but DcimCable.count is {count}")
    return parse_cables({"DcimCable": {"edges": edges}}, devices)
