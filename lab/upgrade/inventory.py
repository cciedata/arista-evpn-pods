"""Ansible inventory of ansible/eos-upgrade.yml and ansible/drain.yml, built from Infrahub.

Hosts: every DcimDevice on FabricDesign.platform (other platforms, e.g. firewall stand-ins, are left out), with
  ansible_host   management address (primary_address)
  eos_pod        pod name; the site name for a switch outside a pod (super-spines), so the spine cap is per site
  eos_role       DcimDevice role
  eos_pair       FabricSwitchPair name ('' when unpaired); a pair must have >= 2 members in the inventory
  eos_drain_asn  the switch's FabricAutonomousSystem
  eos_drain_own_prefixes  every prefix the switch originates: the network of each of its interface addresses in
                          Infrahub (Loopback0, the Loopback1 VTEP, routed links, SVIs). Its neighbours may keep
                          reaching these only through it; the traffic-left check looks at transit prefixes only.
  eos_drain_neighbours    {neighbour: [neighbour's interfaces cabled to this switch]} (the lab FAIL-2 traffic check)
  eos_upgrade_prometheus_url  Prometheus of the switch's site (monitoring OOB address rule + prometheus_listen_port)
Group vars: FabricDesign values (upgrade_*, drain_*, day2_session_prefix), the target release
(DcimPlatform.os_version of FabricDesign.platform) and the alert device label (monitoring.metrics.SOURCE).
A missing design value, ASN, management address, neighbour or pair partner stops the build.

  python3 -m lab.upgrade.inventory --address URL --token-env VAR --branch B --design global --out inventory.upgrade.yml
"""
from __future__ import annotations

import argparse
import ipaddress
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from monitoring.metrics import SOURCE  # noqa: E402

QUERY_FILE = ROOT / "queries" / "upgrade_devices.gql"
PAGE = 500
DESIGN_VARS = {  # inventory variable: FabricDesign attribute
    "eos_upgrade_image_name": "upgrade_image_name",
    "eos_upgrade_reload_timeout_s": "upgrade_reload_timeout_s",
    "eos_upgrade_verify_timeout_s": "upgrade_verify_timeout_s",
    "eos_upgrade_poll_s": "upgrade_poll_s",
    "eos_upgrade_role_order": "upgrade_role_order",
    "eos_drain_session_prefix": "day2_session_prefix",
    "eos_drain_timeout_s": "upgrade_drain_timeout_s",
    "eos_drain_traffic_timeout_s": "upgrade_traffic_timeout_s",
    "eos_drain_poll_s": "upgrade_poll_s",
    "eos_drain_max_spines": "upgrade_max_drained_spines",
    "eos_drain_profile_name": "drain_profile_name",
    "eos_drain_prepend_count": "drain_as_path_prepend_count",
}


class InventoryError(Exception):
    pass


def sort_prefixes(prefixes) -> list[str]:
    """Own prefixes in a stable order across address families (IPv4 first, then IPv6; numeric inside each)."""
    return sorted(prefixes, key=lambda x: (ipaddress.ip_network(x).version, ipaddress.ip_network(x)))


def _val(node, *path):
    """Value at a path of a GraphQL node; relationship hops ({"node": ...}) are entered; None when empty."""
    cur = node
    for p in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
        if isinstance(cur, dict) and "node" in cur and p != "node":
            cur = cur["node"]
    return cur.get("value") if isinstance(cur, dict) and "value" in cur else cur


def prometheus_urls(design: dict, sites) -> dict[str, str]:
    """{site: http://<prometheus monitoring address>:<prometheus_listen_port>} (monitoring.design rule)."""
    from monitoring.design import monitoring_addresses
    return {s: f"http://{monitoring_addresses(design, s)['prometheus']}:{design['prometheus_listen_port']}"
            for s in sites}


def build(edges: list[dict], design: dict, prometheus_urls: dict[str, str]) -> dict:
    missing = sorted({a for a in DESIGN_VARS.values() if design.get(a) in (None, "", [])})
    if missing:
        raise InventoryError(f"FabricDesign values not set: {missing}")
    if not prometheus_urls:
        raise InventoryError("no Prometheus URL for any site")
    platform = design.get("platform")
    platform_name = platform.get("name") if isinstance(platform, dict) else platform
    hosts: dict[str, dict] = {}
    release: set = set()
    cabled: dict[str, dict[str, list[str]]] = {}
    for e in edges:
        n = e["node"]
        name = _val(n, "name")
        if not name:
            raise InventoryError("device without a name")
        if platform_name and _val(n, "platform", "name") != platform_name:
            continue
        addr = _val(n, "primary_address", "address")
        if not addr:
            raise InventoryError(f"{name}: no management address")
        asn = _val(n, "asn", "asn")
        if not isinstance(asn, int) or isinstance(asn, bool):
            raise InventoryError(f"{name}: no ASN")
        site, pod = _val(n, "site", "name"), _val(n, "pod", "name")
        if not (pod or site):
            raise InventoryError(f"{name}: no pod and no site")
        if (site or "") not in prometheus_urls:
            raise InventoryError(f"{name}: no Prometheus URL for site {site!r}")
        release.add(_val(n, "platform", "os_version"))
        own = set()   # every prefix this switch originates: the network of each of its interface addresses
        for x in (n.get("interfaces") or {}).get("edges") or []:
            for a in (((x.get("node") or {}).get("ip_addresses") or {}).get("edges") or []):
                addr_i = _val(a, "node", "address")
                if addr_i:
                    own.add(str(ipaddress.ip_interface(addr_i).network))
        for x in (n.get("interfaces") or {}).get("edges") or []:
            ends = ((((x.get("node") or {}).get("connector") or {}).get("node") or {})
                    .get("connected_endpoints") or {}).get("edges") or []
            for end in ends:
                peer = _val(end.get("node") or {}, "device", "name")
                if peer and peer != name:   # the peer's end: the peer's interface toward this switch
                    cabled.setdefault(name, {}).setdefault(peer, []).append(_val(end["node"], "name"))
        hosts[name] = {"ansible_host": str(ipaddress.ip_interface(addr).ip),
                       "eos_upgrade_prometheus_url": prometheus_urls[site or ""],
                       "eos_pod": pod or site, "eos_role": _val(n, "role"),
                       "eos_pair": _val(n, "switch_pair", "name") or "", "eos_drain_asn": asn,
                       "eos_drain_own_prefixes": sort_prefixes(own)}
    if not hosts:
        raise InventoryError("no device on the design platform")
    for h, hv in hosts.items():
        nb = {p: sorted(i) for p, i in sorted(cabled.get(h, {}).items()) if p in hosts}
        if not nb:
            raise InventoryError(f"{h}: no cabled fabric neighbour (the traffic check needs one)")
        hv["eos_drain_neighbours"] = nb
        if hv["eos_pair"] and not [x for x, y in hosts.items() if x != h and y["eos_pair"] == hv["eos_pair"]]:
            raise InventoryError(f"{h}: pair {hv['eos_pair']} has no other member")
    release.discard(None)
    if len(release) != 1:
        raise InventoryError(f"want one platform os_version, got {sorted(release)}")
    gv = {"ansible_user": "{{ lookup('ansible.builtin.env', 'EOS_USER') }}",
          "ansible_password": "{{ lookup('ansible.builtin.env', 'EOS_PASSWORD') }}",
          "eos_upgrade_target_version": release.pop(),
          "eos_upgrade_image_sha512": design.get("upgrade_image_sha512") or "",
          "eos_upgrade_alert_device_label": SOURCE}
    gv |= {k: design[a] for k, a in DESIGN_VARS.items()}
    return {"all": {"children": {"switches": {"vars": gv, "hosts": hosts}}}}


def fetch_devices(client, branch: str, page: int = PAGE) -> list[dict]:
    """All DcimDevice edges (paging as monitoring/targets.py fetch_devices, count checked)."""
    query = QUERY_FILE.read_text(encoding="utf-8")
    out: list[dict] = []
    offset, count = 0, None
    while True:
        r = client.execute_graphql(query=query, variables={"limit": page, "offset": offset}, branch_name=branch)
        blk = r.get("DcimDevice") or {}
        es = blk.get("edges")
        if not isinstance(es, list):
            raise InventoryError("device reply has no DcimDevice.edges list")
        count = blk.get("count")
        out += es
        offset += page
        if len(es) < page:
            break
    if count != len(out):
        raise InventoryError(f"device count {count} does not match the {len(out)} devices read")
    return out


DESIGN_QUERY = ("query upgrade_design($design: String!) { FabricDesign(name__value: $design) { edges { node { "
                + " ".join(f"{x} {{ value }}" for x in sorted(set(DESIGN_VARS.values()) | {"upgrade_image_sha512"}))
                + " platform { node { name { value } } } } } } }")


def main(argv=None) -> int:
    from monitoring import targets
    from monitoring.design import DesignError, parse_design
    ap = argparse.ArgumentParser(prog="lab.upgrade.inventory", description=__doc__,
                                 formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--address", required=True, help="Infrahub URL")
    ap.add_argument("--token-env", required=True, help="environment variable that holds the Infrahub API token")
    ap.add_argument("--branch", required=True)
    ap.add_argument("--design", required=True, help="name of the FabricDesign object")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    try:
        client = targets.sdk_client(a.address, a.token_env)
        mon = parse_design(targets.fetch_design_reply(client, a.branch, a.design))
        reply = client.execute_graphql(query=DESIGN_QUERY, variables={"design": a.design}, branch_name=a.branch)
        es = (reply.get("FabricDesign") or {}).get("edges") or []
        if len(es) != 1:
            raise InventoryError(f"want exactly 1 FabricDesign {a.design!r}, got {len(es)}")
        node = es[0]["node"]
        design = mon | {k: _val(node, k) for k in node if k != "platform"}
        design["platform"] = _val(node, "platform", "name")
        edges = fetch_devices(client, a.branch)
        sites = sorted({_val(e["node"], "site", "name") for e in edges} - {None})
        inv = build(edges, design, prometheus_urls(design, sites))
    except (InventoryError, DesignError, targets.TargetsError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    Path(a.out).write_text(yaml.safe_dump(inv, sort_keys=False, width=float("inf")), encoding="utf-8")
    print(f"{len(inv['all']['children']['switches']['hosts'])} switches -> {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
