"""Proposed-change checks of one pod (Infrahub check_definitions, targets: the pod generator target groups).

PodValuesCheck   every FabricDesign / site / hall / pod type / device type / segment template / pod value the pod plan
                 needs is present and in range. The rules are the pod plan's own (generators/pod_plan.py parse + build,
                 PlanError), so the check and the generator cannot disagree; nothing is restated here.
PodCablingCheck  every DcimCable the pod owns joins two existing InterfacePhysical ends, is one planned link of the pod,
                 and each end has the interface role the plan gives that port; every planned link has a cable of its
                 name (a broken cable is reported once, as broken, not also as missing).
Both read queries/pod_checks.gql: the pod_site query (what the generator reads) plus the pod's cables. No design value
is held here: counts, ports, roles and ranges all come from the query result through the plan.
"""
from __future__ import annotations

import hashlib
import importlib.util
import sys
from pathlib import Path

from infrahub_sdk.checks import InfrahubCheck


def _load_plan():
    """Import generators/pod_plan.py by path, keyed by the file path (as generators/pod_site.py does)."""
    path = Path(__file__).resolve().parent.parent / "generators" / "pod_plan.py"
    name = f"pod_plan_{hashlib.sha1(str(path).encode()).hexdigest()}"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


P = _load_plan()
QUERY = "pod_checks"
POD_KIND, CABLE_KIND, IFACE_KIND = "FabricPod", "DcimCable", "InterfacePhysical"


def _val(node: dict, key: str):
    return ((node or {}).get(key) or {}).get("value")


def _plan(data: dict, pod: str):
    """(plan, None) or (None, PlanError text)."""
    try:
        return P.build(P.parse(data, pod)), None
    except P.PlanError as e:
        return None, str(e)


def _end(edge: dict) -> tuple[str, str, str | None] | None:
    """(device, interface, role) of a cable end that is an existing InterfacePhysical with a device, else None."""
    n = (edge or {}).get("node") or {}
    dev = _val(((n.get("device") or {}).get("node") or {}), "name")
    name = _val(n, "name")
    if n.get("__typename") != IFACE_KIND or not dev or not name:
        return None
    return dev, name, _val(n, "role")


def cabling_errors(data: dict, plan) -> list[tuple[str, str | None]]:
    """[(message, cable id)] of the pod's cables against the plan."""
    cables = (data or {}).get(CABLE_KIND) or {}
    edges = cables.get("edges")
    if not isinstance(edges, list):
        return [("query reply has no DcimCable.edges", None)]
    if cables.get("count") is not None and cables["count"] != len(edges):
        return [(f"reply truncated: DcimCable count is {cables['count']}, {len(edges)} cable(s) read; no cabling "
                 "verdict on a partial cable set", None)]
    planned = {frozenset({(lk.a_device, lk.a_interface), (lk.b_device, lk.b_interface)}): P.cable_name(lk)
               for lk in plan.links}
    roles = {(i.device, i.name): i.role for i in plan.interfaces}
    out, names = [], set()
    used: dict[tuple[str, str], str] = {}               # interface -> the first cable that holds it
    for e in edges:
        c = (e or {}).get("node") or {}
        cname, cid = _val(c, "name") or c.get("id"), c.get("id")
        names.add(_val(c, "name"))
        ends = ((c.get("connected_endpoints") or {}).get("edges")) or []
        if len(ends) != 2:
            out.append((f"cable {cname}: {len(ends)} end(s), a cable joins two interfaces", cid))
            continue
        parsed = [_end(x) for x in ends]
        if None in parsed:
            out.append((f"cable {cname}: an end is not an existing InterfacePhysical of a device", cid))
            continue
        taken = [(d, i, used[(d, i)]) for d, i, _r in parsed if (d, i) in used]
        for d, i, _r in parsed:
            used.setdefault((d, i), cname)
        if taken:                                         # a port holds one cable
            out += [(f"cable {cname}: {d} {i} is already in cable {other}", cid) for d, i, other in taken]
            continue
        key = frozenset((d, i) for d, i, _r in parsed)
        if key not in planned:
            out.append((f"cable {cname}: {' <-> '.join(f'{d} {i}' for d, i, _r in parsed)} is not a planned link "
                        f"of the pod", cid))
            continue
        for d, i, r in parsed:
            if r != roles.get((d, i)):
                out.append((f"cable {cname}: {d} {i} has interface role {r!r}, the plan gives {roles.get((d, i))!r}",
                            cid))
    for name in sorted(set(planned.values()) - names):      # a cable is named after its link (pod_plan.cable_name)
        out.append((f"planned link {name}: no cable of that name in the pod", None))
    return out


class _PodCheck(InfrahubCheck):
    """The branch is fixed at construction, so no path reads the local git HEAD.
    infrahub-sdk v1.23.2 infrahub_sdk/checks.py: branch_name returns self.branch, else GitRepoManager(root_directory)
    .active_branch (dulwich porcelain.active_branch, IndexError on a detached HEAD); log_error -> _write_log_entry and
    collect_data both read branch_name. infrahubctl check passes branch= (ctl/check.py run_check), which may be None;
    then the client's default_branch (client.py: config.default_infrahub_branch) is the branch the query runs on.
    Neither given = refused here rather than guessed from the checkout."""
    query = QUERY

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if not self.branch:
            self.branch = getattr(self._client, "default_branch", None) if self._client else None
        if not self.branch:
            raise ValueError(f"{type(self).__name__}: no branch given and no client default_branch; "
                             "the check does not read the branch from the local git checkout")

    def _pod(self) -> str | None:
        return (getattr(self, "params", None) or {}).get("pod")

    def _error(self, message: str, object_id=None, object_type: str = POD_KIND) -> None:
        pod = self._pod()
        text = message if message.startswith(f"{pod}:") else f"{pod}: {message}"
        self.log_error(message=text, object_id=object_id or self._pod(), object_type=object_type)


class PodValuesCheck(_PodCheck):
    """Every value the pod plan needs is present and in range (the pod plan's PlanError)."""

    def validate(self, data: dict) -> None:
        _plan_ok, err = _plan(data.get("data", data), self._pod())
        if err:
            self._error(err)


# The pod's cables, page by page: the DcimCable block of queries/pod_checks.gql with offset/limit variables.
CABLE_PAGE_QUERY = """query pod_cables($pod: String!, $offset: Int!, $limit: Int!) {
  DcimCable(pod__name__value: $pod, offset: $offset, limit: $limit) {
    count
    edges { node { id name { value } connected_endpoints { edges { node {
      __typename
      ... on InterfacePhysical { id name { value } role { value } device { node { name { value } } } }
    } } } } }
  }
}"""


async def read_all_cables(client, branch: str, pod: str, cables: dict) -> dict:
    """{count, edges} with every cable of the pod. The check's own reply (one GraphQL call, infrahub-sdk 1.23.2
    ctl/utils.py execute_graphql_query / client.py query_gql_query: no paging) may hold fewer edges than count when the
    server caps a list; the rest is read with offset/limit pages of client.pagination_size (as client.py L1280-1338
    pages node lists), until count is reached. A short page or a changing count raises."""
    edges, count = list(cables.get("edges") or []), cables.get("count")
    size = int(getattr(client, "pagination_size", 0) or 0) or len(edges) or 1
    while count is not None and len(edges) < count:
        r = await client.execute_graphql(query=CABLE_PAGE_QUERY, branch_name=branch,
                                         variables={"pod": pod, "offset": len(edges), "limit": size})
        page = ((r.get("data", r) or {}).get(CABLE_KIND) or {})
        if page.get("count") != count or not page.get("edges"):
            raise ValueError(f"cable page at offset {len(edges)}: count {page.get('count')} (was {count}), "
                             f"{len(page.get('edges') or [])} cable(s)")
        edges += page["edges"]
    return {"count": count, "edges": edges}


class PodCablingCheck(_PodCheck):
    """Every cable of the pod joins two existing interfaces of the planned roles, as one planned link, and no
    interface is in two cables. A truncated reply is completed page by page through the check's client; with no
    client it fails as 'reply truncated', never as a cabling error."""

    async def validate(self, data: dict) -> None:
        data = data.get("data", data)
        plan, err = _plan(data, self._pod())
        if err:
            self._error(f"cabling not checked, the pod plan fails: {err}")
            return
        cables = data.get(CABLE_KIND) or {}
        if self._client is not None and isinstance(cables.get("edges"), list) \
                and cables.get("count") is not None and len(cables["edges"]) < cables["count"]:
            try:
                data = {**data, CABLE_KIND: await read_all_cables(self._client, self.branch, self._pod(), cables)}
            except Exception as e:  # noqa: BLE001 - reported as the check's cause
                self._error(f"reply truncated and the remaining cable pages could not be read: {e}"[:400])
                return
        for message, cid in cabling_errors(data, plan):
            self._error(message, cid, CABLE_KIND if cid else POD_KIND)
