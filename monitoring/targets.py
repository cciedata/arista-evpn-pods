"""gNMIc target entries from the DcimDevice list of Infrahub.

One entry per device whose platform is FabricDesign.monitoring_platform (firewall and ISP stand-ins have none): key <management address>:<gNMI port>, name = device name, event-tags = the labels named by
FabricDesign.monitoring_target_labels (label name -> dotted field path of the device, e.g. site.name). A device
without a usable management address, a duplicate name or a duplicate address stops the run. A relationship that is
empty on a device (e.g. no pod) gives no label for that device; a missing field in the reply is an error.
Paging follows lab/checks/infrahub_links.py (limit/offset, count check).
"""
from __future__ import annotations

import ipaddress
import os
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PAGE = 500
DEVICES_QUERY_FILE = REPO / "queries" / "monitoring_devices.gql"
DESIGN_QUERY_FILE = REPO / "queries" / "monitoring_design.gql"


class TargetsError(Exception):
    pass


def _walk(node: dict, path: str, device: str):
    """Value at a dotted path of a device node; None when a relationship on the way is empty."""
    cur = node
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            raise TargetsError(f"{device}: field {path!r} not in the reply (part {part!r})")
        cur = cur[part]
        if isinstance(cur, dict) and "node" in cur:
            cur = cur["node"]
            if cur is None:
                return None
        elif isinstance(cur, dict) and "value" in cur:
            return cur["value"]
        elif cur is None:
            return None
    raise TargetsError(f"{device}: field {path!r} does not end on a value")


def management_address(node: dict, device: str) -> str:
    raw = _walk(node, "primary_address.address", device)
    if not raw:
        raise TargetsError(f"{device}: no management address (primary_address)")
    try:
        return str(ipaddress.ip_interface(raw).ip)
    except ValueError:
        raise TargetsError(f"{device}: management address {raw!r} is not an IP address") from None


def hostport(address: str, port: int) -> str:
    return f"[{address}]:{port}" if ":" in address else f"{address}:{port}"


def monitored_devices(edges: list[dict], design: dict, site: str | None = None,
                      device_set: dict[str, str] | None = None) -> list[tuple[str, str, dict]]:
    """(name, management address, {label: value}) of every monitored device (of one site when given), in reply
    order. The gNMIc targets and the blackbox probe targets are both built from this list.
    device_set {name: address}: only these devices, reached at these addresses (a lab that readdresses Management1,
    e.g. the lab from its lab topology input); a name of the set that Infrahub does not monitor fails."""
    labels = design["monitoring_target_labels"]
    out: list[tuple[str, str, dict]] = []
    names: set[str] = set()
    addrs: dict[str, str] = {}
    platform: set[str] = set()
    for edge in edges:
        node = edge["node"]
        name = (node.get("name") or {}).get("value")
        if not name:
            raise TargetsError("device without a name in the reply")
        if _walk(node, "platform.name", name) != design["monitoring_platform"]:
            continue
        platform.add(name)
        if site is not None and _walk(node, "site.name", name) != site:
            continue
        if device_set is not None and name not in device_set:
            continue
        addr = device_set[name] if device_set is not None else management_address(node, name)
        if addr in addrs:
            raise TargetsError(f"devices {addrs[addr]!r} and {name!r} share management address {addr}")
        if name in names:
            raise TargetsError(f"device name {name!r} appears twice")
        names.add(name)
        addrs[addr] = name
        tags = {}
        for label, path in labels.items():
            v = _walk(node, path, name)
            if v not in (None, ""):
                tags[label] = str(v)
        out.append((name, addr, tags))
    if not out:
        raise TargetsError("no monitored device matched" + (f" site {site!r}" if site else ""))
    if device_set is not None and set(device_set) - platform:
        raise TargetsError(f"device set names not monitored in Infrahub: {sorted(set(device_set) - platform)[:10]}")
    return out


def lab_device_set(topology: dict) -> dict[str, str]:
    """{cEOS node: lab management address} of a lab topology input (lab/contracts/lab_topology_input.md)."""
    return {n["name"]: n["mgmt_ipv4"] for n in topology["nodes"] if n["kind"] == "arista_ceos"}


def build_targets(edges: list[dict], design: dict, site: str | None = None,
                  device_set: dict[str, str] | None = None) -> dict:
    """{ "<addr>:<port>": {"name": ..., "event-tags": {label: value}} } for every device (of one site when given)."""
    return {hostport(addr, design["gnmi_port"]): {"name": name, "event-tags": tags}
            for name, addr, tags in monitored_devices(edges, design, site, device_set)}


def fetch_devices(client, branch: str, query_file: Path = DEVICES_QUERY_FILE) -> list[dict]:
    """All DcimDevice edges. client has execute_graphql(query, variables, branch_name) like InfrahubClientSync.
    query_file: a paged query with the same $limit / $offset and DcimDevice fields (the drift report adds the groups)."""
    query = Path(query_file).read_text(encoding="utf-8")
    edges: list[dict] = []
    offset = 0
    count = None
    while True:
        r = client.execute_graphql(query=query, variables={"limit": PAGE, "offset": offset}, branch_name=branch)
        block = r.get("DcimDevice") or {}
        page = block.get("edges")
        if not isinstance(page, list):
            raise TargetsError("device reply has no DcimDevice.edges list")
        count = block.get("count")
        edges += page
        offset += PAGE
        if len(page) < PAGE:
            break
    if count != len(edges):
        raise TargetsError(f"device count {count} does not match the {len(edges)} devices read")
    return edges


def fetch_design_reply(client, branch: str, design_name: str) -> dict:
    query = DESIGN_QUERY_FILE.read_text(encoding="utf-8")
    return client.execute_graphql(query=query, variables={"design": design_name}, branch_name=branch)


def sdk_client(address: str, token_env: str):
    """InfrahubClientSync (needs infrahub-sdk); the token is read from the environment variable named token_env."""
    from infrahub_sdk import Config, InfrahubClientSync

    token = os.environ.get(token_env)
    if not token:
        raise TargetsError(f"environment variable {token_env} is not set")
    return InfrahubClientSync(address=address, config=Config(api_token=token))
