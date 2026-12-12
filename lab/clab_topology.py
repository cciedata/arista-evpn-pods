"""Write the containerlab topology and the cEOS interface-mapping files from a lab topology input document.

The input shape and the failure rules are in lab/contracts/lab_topology_input.md. Every name, address, image,
model and port in the output comes from the input document; this module adds no design value.

Run: python3 lab/clab_topology.py <input.json> <out_dir>
Writes: <out_dir>/<lab_name>.clab.yml and <out_dir>/intf-mapping/<model>.json (one cEOS mapping file per model).
Paths inside the topology are relative to the topology file (containerlab resolves them from its folder).
Nothing is written when the input fails validation.
"""
from __future__ import annotations

import ipaddress
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

CEOS_KIND = "arista_ceos"                      # containerlab kind name for cEOS
MAPPING_DIR = "intf-mapping"
MAPPING_TARGET = "/mnt/flash/EosIntfMapping.json"   # file cEOS reads its interface mapping from
SAFE_NAME = re.compile(r"[A-Za-z0-9._-]+")      # lab_name and model names become file names
MGMT_EOS_NAME = "Management1"                  # eth0 -> Management1 (EOS fixed name)


class TopologyInputError(ValueError):
    """The input document breaks a rule of the contract; the message lists every problem found."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("invalid lab topology input:\n- " + "\n- ".join(problems))


def mapping_file(model: str) -> str:
    return f"{MAPPING_DIR}/{model}.json"


def mapping(model_interfaces: list[str]) -> dict[str, Any]:
    """cEOS EosIntfMapping.json: eth0 -> Management1, eth(N+1) -> entry N of the model's interface list."""
    return {
        "ManagementIntf": {"eth0": MGMT_EOS_NAME},
        "EthernetIntf": {f"eth{i + 1}": name for i, name in enumerate(model_interfaces)},
    }


def _is_str(v: Any) -> bool:
    return isinstance(v, str) and v != ""


def _host_addr(value: Any, subnet: ipaddress.IPv4Network, what: str, problems: list[str]) -> ipaddress.IPv4Address | None:
    """The address if it is a usable host of the subnet (not network or broadcast); otherwise a problem is added."""
    try:
        ip = ipaddress.IPv4Address(value)
    except (ValueError, TypeError):
        problems.append(f"{what} '{value}' is not an IPv4 address")
        return None
    if ip not in subnet:
        problems.append(f"{what} {ip} is outside mgmt.ipv4_subnet {subnet}")
        return None
    if subnet.prefixlen < 31 and ip in (subnet.network_address, subnet.broadcast_address):
        problems.append(f"{what} {ip} is not a usable host of mgmt.ipv4_subnet {subnet} (network or broadcast address)")
        return None
    return ip


def _validate_structure(doc: dict[str, Any]) -> list[str]:
    """Required fields and file-name rules; the rest of validation runs only when this list is empty."""
    p: list[str] = []
    for key in ("lab_name", "mgmt", "kinds", "models", "nodes", "links"):
        if key not in doc:
            p.append(f"missing top-level key '{key}'")
    if p:
        return p
    name = doc["lab_name"]
    if not (isinstance(name, str) and SAFE_NAME.fullmatch(name)) or name in (".", ".."):
        p.append(f"lab_name '{name}' must match [A-Za-z0-9._-]+ (it becomes a file name)")
    mgmt = doc["mgmt"]
    for key in ("network", "ipv4_subnet", "ipv4_gateway"):
        if not isinstance(mgmt, dict) or not _is_str(mgmt.get(key)):
            p.append(f"missing mgmt.{key}")
    if not isinstance(doc["kinds"], dict):
        p.append("kinds must be an object")
    if not isinstance(doc["models"], dict):
        p.append("models must be an object")
    else:
        for m, v in doc["models"].items():
            if not SAFE_NAME.fullmatch(str(m)) or str(m) in (".", ".."):
                p.append(f"model name '{m}' must match [A-Za-z0-9._-]+ (it becomes a file name)")
            ifs = v.get("interfaces") if isinstance(v, dict) else None
            if not isinstance(ifs, list) or not ifs or not all(_is_str(i) for i in ifs):
                p.append(f"model '{m}': missing interfaces list")
            elif len(set(ifs)) != len(ifs):
                dupes = sorted({i for i in ifs if ifs.count(i) > 1})
                p.append(f"model '{m}': duplicate interfaces {dupes}")
    if not isinstance(doc["nodes"], list):
        p.append("nodes must be a list")
    else:
        for i, node in enumerate(doc["nodes"], start=1):
            if not isinstance(node, dict) or not _is_str(node.get("name")):
                p.append(f"node {i}: missing name")
            elif not _is_str(node.get("kind")):
                p.append(f"node '{node['name']}': missing kind")
            elif node["kind"] == CEOS_KIND and not _is_str(node.get("model")):
                p.append(f"node '{node['name']}': cEOS node has no model")
    if not isinstance(doc["links"], list):
        p.append("links must be a list")
    else:
        for n, link in enumerate(doc["links"], start=1):
            for side in ("a", "b"):
                end = link.get(side) if isinstance(link, dict) else None
                if not isinstance(end, dict) or not _is_str(end.get("node")) or not _is_str(end.get("interface")):
                    p.append(f"link {n}: end '{side}' needs node and interface")
    return p


def validate(doc: dict[str, Any]) -> list[str]:
    """All contract violations in the document, as messages (empty list = valid)."""
    problems = _validate_structure(doc)
    if problems:
        return problems
    try:
        subnet = ipaddress.IPv4Network(doc["mgmt"]["ipv4_subnet"], strict=True)
    except ValueError as exc:
        return [f"mgmt.ipv4_subnet is not a valid IPv4 network: {exc}"]
    gateway = _host_addr(doc["mgmt"]["ipv4_gateway"], subnet, "mgmt.ipv4_gateway", problems)

    nodes: dict[str, dict[str, Any]] = {}
    addresses: dict[str, str] = {}
    for node in doc["nodes"]:
        name = node["name"]
        if name in nodes:
            problems.append(f"duplicate node name '{name}'")
        nodes[name] = node
        if node["kind"] not in doc["kinds"]:
            problems.append(f"node '{name}': kind '{node['kind']}' is not in kinds")
        if node["kind"] == CEOS_KIND and node["model"] not in doc["models"]:
            problems.append(f"node '{name}': model '{node['model']}' is not in models")
        addr = node.get("mgmt_ipv4")
        if addr is None:
            continue
        before = len(problems)
        ip = _host_addr(addr, subnet, f"node '{name}': mgmt_ipv4", problems)
        if ip is not None and gateway is not None and ip == gateway:
            problems.append(f"node '{name}': mgmt_ipv4 {addr} is the management gateway")
        if len(problems) == before:
            if addr in addresses:
                problems.append(f"duplicate management address {addr} on '{addresses[addr]}' and '{name}'")
            addresses.setdefault(addr, name)

    used: dict[tuple[str, str], int] = {}
    for n, link in enumerate(doc["links"], start=1):
        for end in (link["a"], link["b"]):
            node_name, intf = end["node"], end["interface"]
            node = nodes.get(node_name)
            if node is None:
                problems.append(f"link {n}: unknown node '{node_name}'")
                continue
            if node["kind"] == CEOS_KIND:
                if node["model"] in doc["models"] and intf not in doc["models"][node["model"]]["interfaces"]:
                    problems.append(f"link {n}: unknown interface '{intf}' on '{node_name}' (model {node['model']})")
                    continue
            elif intf == "eth0":
                problems.append(f"link {n}: '{node_name}' uses eth0, which is the management interface")
                continue
            key = (node_name, intf)
            if key in used:
                problems.append(f"link {n}: interface '{intf}' on '{node_name}' is already used by link {used[key]}")
            used.setdefault(key, n)
    return problems


def clab_interface(doc: dict[str, Any], node: dict[str, Any], interface: str) -> str:
    """The containerlab interface name: ethN through the model's list for cEOS, as written for other kinds."""
    if node["kind"] == CEOS_KIND:
        return f"eth{doc['models'][node['model']]['interfaces'].index(interface) + 1}"
    return interface


def topology(doc: dict[str, Any]) -> dict[str, Any]:
    """The containerlab topology document. Raises TopologyInputError when the input breaks a contract rule."""
    problems = validate(doc)
    if problems:
        raise TopologyInputError(problems)
    by_name = {n["name"]: n for n in doc["nodes"]}
    nodes: dict[str, Any] = {}
    for src in doc["nodes"]:
        out: dict[str, Any] = {"kind": src["kind"]}
        if "mgmt_ipv4" in src:
            out["mgmt-ipv4"] = src["mgmt_ipv4"]
        if "startup_config" in src:
            out["startup-config"] = src["startup_config"]
        binds = list(src.get("binds", []))
        if src["kind"] == CEOS_KIND:
            binds.insert(0, f"{mapping_file(src['model'])}:{MAPPING_TARGET}:ro")
        if binds:
            out["binds"] = binds
        if "exec" in src:
            out["exec"] = list(src["exec"])
        if "groups" in src:
            out["labels"] = dict(src["groups"])
        nodes[src["name"]] = out
    links = [
        {"endpoints": [f"{e['node']}:{clab_interface(doc, by_name[e['node']], e['interface'])}"
                       for e in (link["a"], link["b"])]}
        for link in doc["links"]
    ]
    return {
        "name": doc["lab_name"],
        "mgmt": {"network": doc["mgmt"]["network"], "ipv4-subnet": doc["mgmt"]["ipv4_subnet"],
                 "ipv4-gw": doc["mgmt"]["ipv4_gateway"]},
        "topology": {"kinds": doc["kinds"], "nodes": nodes, "links": links},
    }


def render(doc: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """(topology YAML text, {mapping file path relative to the topology folder: JSON text}); validates first."""
    topo = topology(doc)
    header = (f"# {doc['lab_name']} cEOS lab (containerlab). Written by lab/clab_topology.py from the lab topology input; do not edit.\n"
              f"# Mapping files: {MAPPING_DIR}/<model>.json.\n")
    text = header + yaml.safe_dump(topo, sort_keys=False, width=200)
    maps = {mapping_file(m): json.dumps(mapping(v["interfaces"]), indent=2) + "\n" for m, v in doc["models"].items()}
    return text, maps


def write(doc: dict[str, Any], out_dir: Path) -> list[Path]:
    """Write the topology and the mapping files below out_dir. Files are written to a temporary folder inside
    out_dir and moved into place at the end, so a failure leaves out_dir unchanged."""
    text, maps = render(doc)
    topo_rel = f"{doc['lab_name']}.clab.yml"
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out_dir, prefix=".clab-tmp-") as tmp:
        stage = Path(tmp)
        (stage / MAPPING_DIR).mkdir()
        for rel, body in maps.items():
            (stage / rel).write_text(body, encoding="utf-8")
        (stage / topo_rel).write_text(text, encoding="utf-8")
        made_dir = not (out_dir / MAPPING_DIR).exists()
        (out_dir / MAPPING_DIR).mkdir(exist_ok=True)
        backup = Path(tmp) / ".backup"
        written: list[Path] = []
        moved: list[tuple[Path, Path | None]] = []        # (destination, backup of the file it replaced)
        try:
            for rel in [topo_rel, *maps]:
                dest = out_dir / rel
                saved = None
                if dest.exists():
                    saved = backup / rel
                    saved.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(dest, saved)
                moved.append((dest, saved))
                shutil.move(str(stage / rel), str(dest))
                written.append(dest)
        except OSError:
            for dest, saved in reversed(moved):         # roll back: restore replaced files, remove new ones
                if saved is not None:
                    shutil.copy2(saved, dest)
                else:
                    dest.unlink(missing_ok=True)
            if made_dir:
                (out_dir / MAPPING_DIR).rmdir()
            raise
    return written


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print("usage: clab_topology.py <input.json> <out_dir>", file=sys.stderr)
        return 2
    try:
        doc = json.loads(Path(args[0]).read_text(encoding="utf-8"))
        paths = write(doc, Path(args[1]))
    except (TopologyInputError, OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    for p in paths:
        print(p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
