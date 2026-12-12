"""Paged reads of queries/diagrams_*.gql through the infrahub-sdk, and the SVG render through Graphviz `dot`.

Paging follows monitoring/targets.py (limit/offset, then the reply's count must match the rows read). The page size is
FabricDesign.generator_read_page_size. limit/offset with no order can repeat one row and skip another
with the total unchanged, so every row id must also be unique: unique ids plus the count mean nothing was skipped.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DESIGN_QUERY = REPO / "queries" / "diagrams_design.gql"
QUERIES = {"DcimDevice": REPO / "queries" / "diagrams_devices.gql",
           "DcimCable": REPO / "queries" / "diagrams_cables.gql",
           "FabricPod": REPO / "queries" / "diagrams_pods.gql"}
VIEW_QUERIES = {"IpamIPAddress": REPO / "queries" / "diagrams_addresses.gql",     # the logical views only
                "FabricVRF": REPO / "queries" / "diagrams_vrfs.gql",
                "FabricSegment": REPO / "queries" / "diagrams_segments.gql",
                "FabricEsiPair": REPO / "queries" / "diagrams_pairs.gql",
                "FabricAttachment": REPO / "queries" / "diagrams_attachments.gql",
                "FabricL2Vlan": REPO / "queries" / "diagrams_l2vlans.gql",
                "InterfacePhysical": REPO / "queries" / "diagrams_access.gql"}
ADDRESS_ENV, TOKEN_ENV = "INFRAHUB_ADDRESS", "INFRAHUB_API_TOKEN"


class FetchError(Exception):
    pass


def design_node(client, branch: str | None, design: str) -> dict:
    """The FabricDesign node of the named design as queries/diagrams_design.gql reads it."""
    r = client.execute_graphql(query=DESIGN_QUERY.read_text(encoding="utf-8"), variables={"design": design},
                               branch_name=branch)
    edges = ((r or {}).get("FabricDesign") or {}).get("edges") or []
    if len(edges) != 1:
        raise FetchError(f"want exactly 1 FabricDesign named {design!r}, got {len(edges)}")
    return edges[0]["node"] or {}


def page_size(client, branch: str | None, design: str, node: dict | None = None) -> int:
    """FabricDesign.generator_read_page_size of the named design."""
    node = design_node(client, branch, design) if node is None else node
    size = (node.get("generator_read_page_size") or {}).get("value")
    if not isinstance(size, int) or isinstance(size, bool) or size < 1:
        raise FetchError(f"FabricDesign.generator_read_page_size must be a whole number >= 1, got {size!r}")
    return size


def fetch_edges(client, kind: str, branch: str | None, size: int) -> list[dict]:
    """All edges of one kind. client has execute_graphql(query, variables, branch_name) like InfrahubClientSync."""
    query = {**QUERIES, **VIEW_QUERIES}[kind].read_text(encoding="utf-8")
    edges: list[dict] = []
    offset, count = 0, None
    while True:
        r = client.execute_graphql(query=query, variables={"limit": size, "offset": offset}, branch_name=branch)
        block = (r or {}).get(kind) or {}
        page = block.get("edges")
        if not isinstance(page, list):
            raise FetchError(f"{kind} reply has no edges list")
        count = block.get("count")
        edges += page
        offset += size
        if len(page) < size:
            break
    if count != len(edges):
        raise FetchError(f"{kind}: read {len(edges)} rows but count is {count}")
    ids = [(e.get("node") or {}).get("id") for e in edges]
    seen: set = set()
    rep = sorted({i for i in ids if i in seen or seen.add(i)}, key=str)
    if rep or None in seen:    # unordered limit/offset: a repeat with the count equal hides a skipped row
        raise FetchError(f"{kind}: repeated or missing row id(s) {rep[:5]} over {len(edges)} rows: read again")
    return edges


def fetch_all(client, branch: str | None, design: str) -> tuple[list, list, list]:
    size = page_size(client, branch, design)
    return tuple(fetch_edges(client, k, branch, size) for k in ("DcimDevice", "DcimCable", "FabricPod"))


def fetch_views(client, branch: str | None, design: str) -> tuple[tuple[list, list, list], dict, dict]:
    """(devices, cables, pods), {kind: edges} of VIEW_QUERIES and the design node: everything the views read."""
    node = design_node(client, branch, design)
    size = page_size(client, branch, design, node)
    base = tuple(fetch_edges(client, k, branch, size) for k in ("DcimDevice", "DcimCable", "FabricPod"))
    return base, {k: fetch_edges(client, k, branch, size) for k in VIEW_QUERIES}, node


def sdk_client():
    """InfrahubClientSync from INFRAHUB_ADDRESS and INFRAHUB_API_TOKEN."""
    address, token = os.environ.get(ADDRESS_ENV), os.environ.get(TOKEN_ENV)
    missing = [n for n, v in ((ADDRESS_ENV, address), (TOKEN_ENV, token)) if not v]
    if missing:
        raise FetchError(f"environment variable(s) not set: {', '.join(missing)}")
    from infrahub_sdk import Config, InfrahubClientSync

    return InfrahubClientSync(address=address, config=Config(api_token=token))


def dot_version(dot: str) -> str:
    exe = shutil.which(dot)
    if not exe:
        raise FetchError(f"Graphviz {dot!r} not found (install the graphviz package)")
    r = subprocess.run([exe, "-V"], capture_output=True, text=True, check=False)
    return (r.stderr or r.stdout).strip()


def render_svg(dot: str, src: Path, timeout: float) -> Path:
    out = src.with_suffix(".svg")
    r = subprocess.run([shutil.which(dot) or dot, "-Tsvg", str(src), "-o", str(out)], capture_output=True, text=True,
                       check=False, timeout=timeout)
    if r.returncode != 0 or not out.exists() or out.stat().st_size == 0:
        raise FetchError(f"{dot} failed on {src}: {r.stderr.strip()[:300]}")
    return out
