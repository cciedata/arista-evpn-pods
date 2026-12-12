"""Offline tests of lab/upgrade/inventory.py: the inventory of ansible/eos-upgrade.yml and ansible/drain.yml built from
Infrahub (DcimDevice with pod, role, pair, ASN, Loopback0 and cabled neighbours; FabricDesign; DcimPlatform)."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from lab.upgrade import inventory as I

ROOT = Path(__file__).resolve().parent.parent


def design_row() -> dict:
    for doc in yaml.safe_load_all((ROOT / "objects" / "07-design.yml").read_text()):
        for row in (doc or {}).get("spec", {}).get("data", []):
            if row.get("name") == "global":
                return row
    raise AssertionError


def v(x):
    return {"value": x}


def rel(name):
    return {"node": {"name": v(name)}} if name else {"node": None}


def dev(name, role, pod, pair, asn, addr, lo0, links, site="DC1", platform="Arista EOS"):
    """links: [(local iface, peer device)]"""
    return {"node": {
        "name": v(name), "role": v(role), "site": rel(site), "pod": rel(pod), "switch_pair": rel(pair),
        "platform": {"node": {"name": v(platform), "os_version": v("4.36.2F")}},
        "asn": {"node": {"asn": v(asn)}}, "primary_address": {"node": {"address": v(addr)}},
        "interfaces": {"edges": [{"node": {"__typename": "InterfaceVirtual", "name": v("Loopback0"),
                                           "ip_addresses": {"edges": [{"node": {"address": v(lo0)}}]}}}] + [{"node": {"name": v(i), "connector": {"node": {"connected_endpoints": {"edges": [
            {"node": {"name": v(i), "device": {"node": {"name": v(name)}}}},
            {"node": {"name": v("Ethernet9/1"), "device": {"node": {"name": v(p)}}}}]}}}}} for i, p in links]},
    }}


def edges():
    return [
        dev("dc1-pod01-l1", "leaf", "DC1-POD01", "DC1-POD01-LP1", 65101, "192.0.2.11/24", "10.0.0.11/32",
            [("Ethernet49/1", "dc1-pod01-s1")]),
        dev("dc1-pod01-l2", "leaf", "DC1-POD01", "DC1-POD01-LP1", 65102, "192.0.2.12/24", "10.0.0.12/32",
            [("Ethernet49/1", "dc1-pod01-s1")]),
        dev("dc1-pod01-s1", "pod_spine", "DC1-POD01", None, 65100, "192.0.2.21/24", "10.0.0.1/32",
            [("Ethernet1/1", "dc1-pod01-l1"), ("Ethernet2/1", "dc1-pod01-l2"), ("Ethernet49/1", "dc1-ss1a")]),
        dev("dc1-ss1a", "super_spine", None, None, 65000, "192.0.2.31/24", "10.0.1.1/32",
            [("Ethernet1/1", "dc1-pod01-s1")]),
        dev("fw1", "firewall", None, None, 65500, "192.0.2.41/24", "10.0.9.1/32", [], platform="Firewall"),
    ]


URLS = {"DC1": "http://192.0.2.30:9090"}


def test_prometheus_url_follows_the_monitoring_address_rule():
    from monitoring.design import monitoring_addresses
    d = dict(design_row(), site_oob_blocks={"DC1": "10.250.0.0/16"})
    want = f"http://{monitoring_addresses(d, 'DC1')['prometheus']}:{d['prometheus_listen_port']}"
    assert I.prometheus_urls(d, ["DC1"]) == {"DC1": want}


def test_alert_label_is_the_monitoring_source_label():
    from monitoring.metrics import SOURCE
    inv = I.build(edges(), design_row(), prometheus_urls=URLS)
    assert inv["all"]["children"]["switches"]["vars"]["eos_upgrade_alert_device_label"] == SOURCE


def test_build_names_every_input_from_infrahub():
    d = design_row()
    inv = I.build(edges(), d, prometheus_urls=URLS)
    sw = inv["all"]["children"]["switches"]
    v_ = sw["vars"]
    assert v_["eos_upgrade_image_name"] == d["upgrade_image_name"]
    assert v_["eos_drain_profile_name"] == d["drain_profile_name"]
    assert v_["eos_upgrade_target_version"] == "4.36.2F"
    assert v_["eos_upgrade_role_order"] == d["upgrade_role_order"]
    assert v_["eos_drain_max_spines"] == d["upgrade_max_drained_spines"]
    h = sw["hosts"]
    assert set(h) == {"dc1-pod01-l1", "dc1-pod01-l2", "dc1-pod01-s1", "dc1-ss1a"}       # firewall left out
    assert h["dc1-pod01-l1"] == {"ansible_host": "192.0.2.11", "eos_upgrade_prometheus_url": URLS["DC1"], "eos_pod": "DC1-POD01", "eos_role": "leaf",
                                 "eos_pair": "DC1-POD01-LP1", "eos_drain_asn": 65101,
                                 "eos_drain_own_prefixes": ["10.0.0.11/32"],
                                 "eos_drain_neighbours": {"dc1-pod01-s1": ["Ethernet9/1"]}}
    assert h["dc1-ss1a"]["eos_pod"] == "DC1" and h["dc1-ss1a"]["eos_pair"] == ""        # site as pod outside a pod
    assert h["dc1-pod01-s1"]["eos_drain_neighbours"] == {"dc1-pod01-l1": ["Ethernet9/1"],
                                                         "dc1-pod01-l2": ["Ethernet9/1"],
                                                         "dc1-ss1a": ["Ethernet9/1"]}


def test_build_refuses_missing_design_values():
    d = design_row()
    for k in ("upgrade_image_name", "drain_profile_name", "upgrade_role_order", "upgrade_max_drained_spines",
              "day2_session_prefix", "upgrade_traffic_timeout_s", "drain_as_path_prepend_count"):
        bad = dict(d)
        bad.pop(k, None)
        with pytest.raises(I.InventoryError, match=k):
            I.build(edges(), bad, prometheus_urls=URLS)


def test_build_refuses_unset_sha512_by_leaving_the_play_to_refuse():
    d = design_row()
    inv = I.build(edges(), d, prometheus_urls=URLS)
    assert inv["all"]["children"]["switches"]["vars"]["eos_upgrade_image_sha512"] == (d.get("upgrade_image_sha512") or "")


def test_build_refuses_bad_devices():
    d = design_row()
    e = edges()
    e[0]["node"]["asn"] = {"node": None}
    with pytest.raises(I.InventoryError, match="ASN"):
        I.build(e, d, prometheus_urls=URLS)
    e = edges()
    e[1]["node"]["switch_pair"] = rel(None)                         # partner of l1 missing from its pair
    with pytest.raises(I.InventoryError, match="pair"):
        I.build(e, d, prometheus_urls=URLS)
    e = edges()
    e[2]["node"]["interfaces"] = {"edges": []}
    with pytest.raises(I.InventoryError, match="neighbour"):
        I.build(e, d, prometheus_urls=URLS)
    e = edges()
    e[3]["node"]["primary_address"] = {"node": None}
    with pytest.raises(I.InventoryError, match="management"):
        I.build(e, d, prometheus_urls=URLS)
    with pytest.raises(I.InventoryError, match="Prometheus"):
        I.build(edges(), d, prometheus_urls={})


def test_fetch_pages_and_checks_the_count():
    class C:
        def __init__(self, es, count=None):
            self.es, self.count = es, count
        def execute_graphql(self, query, variables, branch_name):
            o, n = variables["offset"], variables["limit"]
            return {"DcimDevice": {"count": len(self.es) if self.count is None else self.count,
                                   "edges": self.es[o:o + n]}}
    es = edges() * 3
    assert len(I.fetch_devices(C(es), "main", page=2)) == len(es)
    with pytest.raises(I.InventoryError, match="count"):
        I.fetch_devices(C(es, count=99), "main", page=2)


def test_query_asks_for_every_field_the_builder_reads():
    q = I.QUERY_FILE.read_text()
    for f in ("switch_pair", "asn", "primary_address", "os_version", "ip_addresses", "connected_endpoints", "pod", "site"):
        assert f in q, f


# ---------------------------------------------------------------- own prefixes = every prefix it originates
def with_ifaces(e, extra):
    """Add interfaces with addresses to a device edge: extra = [(typename, name, address)]."""
    for typ, name, addr in extra:
        e["node"]["interfaces"]["edges"].append({"node": {"__typename": typ, "name": v(name),
                                                          "ip_addresses": {"edges": [{"node": {"address": v(addr)}}]}}})
    return e


def test_own_prefixes_hold_every_loopback_and_local_subnet_of_the_switch():
    es = edges()
    with_ifaces(es[0], [("InterfaceVirtual", "Loopback1", "10.1.0.11/32"),
                        ("InterfacePhysical", "Ethernet49/1", "10.2.0.1/31")])
    inv = I.build(es, design_row(), prometheus_urls=URLS)
    own = inv["all"]["children"]["switches"]["hosts"]["dc1-pod01-l1"]["eos_drain_own_prefixes"]
    assert own == ["10.0.0.11/32", "10.1.0.11/32", "10.2.0.0/31"]


def test_r4_probe_a_drained_leaf_whose_vtep_is_reachable_only_through_it_counts_as_left():
    """R4: spine routes {lo0 via Et1/1, vtep via Et1/1, other via Et2/1}, avoid [Et1/1]: traffic has left once the
    switch's own prefixes (from the inventory) are excluded; a transit prefix still via Et1/1 is not left."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "eos_drain_r4", ROOT / "ansible/roles/eos_drain/filter_plugins/eos_drain.py")
    dr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dr)
    es = edges()
    with_ifaces(es[0], [("InterfaceVirtual", "Loopback1", "10.1.0.11/32")])
    own = I.build(es, design_row(), prometheus_urls=URLS)["all"]["children"]["switches"]["hosts"][
        "dc1-pod01-l1"]["eos_drain_own_prefixes"]
    def routes(extra=None):
        r = {"10.0.0.11/32": ("eBGP", ["Ethernet1/1"]), "10.1.0.11/32": ("eBGP", ["Ethernet1/1"]),
             "10.0.0.12/32": ("eBGP", ["Ethernet2/1"])}
        r.update(extra or {})
        return {"vrfs": {"default": {"routes": {p: {"routeType": t, "vias": [{"interface": i} for i in ifs]}
                                                for p, (t, ifs) in r.items()}}}}
    assert dr.traffic_left(routes(), ["Ethernet1/1"], own) == []
    assert dr.traffic_left(routes({"10.1.0.99/32": ("eBGP", ["Ethernet1/1"])}), ["Ethernet1/1"], own)


def test_own_prefixes_sort_with_ipv4_and_ipv6():
    """A switch with IPv4 and IPv6 interface addresses (IPv6 /127 border-edge links) must not crash the build
    (sorted(key=ip_network) raised TypeError on mixed families)."""
    got = I.sort_prefixes(["2001:db8::/127", "10.0.0.1/32", "10.0.0.0/31"])
    assert got == ["10.0.0.0/31", "10.0.0.1/32", "2001:db8::/127"]
