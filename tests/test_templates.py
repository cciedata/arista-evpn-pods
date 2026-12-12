"""EOS config templates: offline renders against reviewed baselines.

1. the config fixtures are what scripts/build_config_fixtures.py builds now (generator plans + objects/), and their
   field set is the query's selection set;
2. every fixture renders and equals its checked-in baseline (tests/expected-configs/<device>.cfg);
3. strict rendering: removing any single value (every leaf path of one leaf and one super-spine fixture) or nulling
   a value fails the render;
4. no literal design values in the templates (scan, with its own negative control);
5. EOS syntax smoke: every line is a known command for its indentation depth (light check, with negative control).
Regenerate baselines after a reviewed change: python3 tests/test_templates.py --write-baselines
"""
from __future__ import annotations

import copy
import json
import re
import sys
from pathlib import Path

import jinja2
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import render_harness as H  # noqa: E402

from scripts import build_config_fixtures as B  # noqa: E402

FIXTURES = sorted((ROOT / "tests" / "fixtures").glob("config_*.json"))
BASELINES = ROOT / "tests" / "expected-configs"
TEMPLATES = sorted((ROOT / "templates").glob("*_config.j2"))
VAULT_MARKER = "__VAULT_INCLUDE_AAA_SECRETS__"
POD_BOUNDARY = re.compile(r"\{# -{64} pod boundary.*?\{# end pod boundary #\}\n", re.S)
BORDER_BOUNDARY = re.compile(r"\{# -{64} border boundary.*?\{# end border boundary #\}\n", re.S)   #


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def device(path: Path) -> str:
    return path.stem.removeprefix("config_")


# ---------------------------------------------------------------- 1. fixtures
def test_fixture_set():
    roles = [load(f)["transform"] for f in FIXTURES]
    # 8 leaves + the two-server TACACS+ variant of L1, 4 pod spines, 8 super-spines
    # and the stretched-segment variant of S1
    assert (roles.count("leaf_config"), roles.count("pod_spine_config"), roles.count("super_spine_config")) == (9, 5, 8)
    # border pod: switch 1 of each role in both DCs
    assert [roles.count(f"{r}_config") for r in B.BORDER_ROLES] == [2, 2, 2, 2, 2]
    assert B.BORDER_ROLES == ("border_leaf", "service_leaf", "dci", "edge", "dmz")


def test_fixtures_up_to_date():
    built = B.build_all()
    assert sorted(built) == sorted(device(f) for f in FIXTURES)
    assert B.TACACS_VARIANT[1] in built and B.STRETCHED_VARIANT[1] in built
    for f in FIXTURES:
        assert B.dump(built[device(f)]) == f.read_text(encoding="utf-8"), f"{f.name} is stale"


@pytest.mark.parametrize("path", FIXTURES, ids=device)
def test_fixture_shape_is_query_shape(path):
    fx = load(path)
    role = fx["data"]["DcimDevice"]["edges"][0]["node"]["role"]["value"]
    gql = (ROOT / "queries" / f"{B.QUERY[role]}.gql").read_text(encoding="utf-8")
    assert B.shape_errors(fx["data"], B.selection(gql)) == []


def test_fixture_shape_negative_control():
    fx = load(ROOT / "tests" / "fixtures" / "config_DC1-POD01-L1.json")
    gql = (ROOT / "queries" / f"{fx['transform']}.gql").read_text(encoding="utf-8")
    bad = copy.deepcopy(fx["data"])
    bad["DcimDevice"]["edges"][0]["node"]["serial"] = {"value": "x"}
    del bad["DcimDevice"]["edges"][0]["node"]["name"]
    errs = B.shape_errors(bad, B.selection(gql))
    assert any("serial: not in the query" in e for e in errs) and any("name: missing" in e for e in errs)


# ---------------------------------------------------------------- 2. baselines
@pytest.mark.parametrize("path", FIXTURES, ids=device)
def test_render_equals_baseline(path):
    fx = load(path)
    out = H.render(fx["transform"], fx["data"])
    assert out == (BASELINES / f"{device(path)}.cfg").read_text(encoding="utf-8")
    assert re.search(r"^management api http-commands$", out, re.M)       # the Day-2 engine needs it


def test_baseline_negative_control():
    """A changed design value changes the render, so the baseline comparison would catch it."""
    path = ROOT / "tests" / "fixtures" / "config_DC1-POD01-L1.json"
    fx = load(path)
    fx["data"]["FabricDesign"]["edges"][0]["node"]["anycast_gateway_mac"]["value"] = "0200.0000.00bb"
    assert H.render(fx["transform"], fx["data"]) != (BASELINES / "DC1-POD01-L1.cfg").read_text(encoding="utf-8")
    assert B.dump(fx) != path.read_text(encoding="utf-8")


def has_final_newline(text: str) -> bool:
    return text.endswith("\n")


def test_no_final_newline_like_the_server_render():
    """infrahubctl render returns the artifact without a final newline."""
    assert [p.name for p in sorted(BASELINES.glob("*.cfg")) if has_final_newline(p.read_text(encoding="utf-8"))] == []
    assert has_final_newline("end\n")          # negative control: the old baselines would fail


def maximum_paths(text: str) -> tuple:
    return re.search(r"^   maximum-paths (\d+) ecmp (\d+)$", text, re.M).groups()


def test_ecmp_from_cabled_links():
    """Most fabric links sharing one peer ASN: leaf 4 pod spines, pod spine 8 super-spine links, super-spine 4 links
    to each pod's spine."""
    got = {n: maximum_paths((BASELINES / f"{n}.cfg").read_text(encoding="utf-8"))
           for n in ("DC1-POD01-L1", "DC1-POD01-S1", "DC1-SS1A")}
    assert got == {"DC1-POD01-L1": ("4", "4"), "DC1-POD01-S1": ("8", "8"), "DC1-SS1A": ("4", "4")}


def test_ecmp_negative_control():
    fx = load(ROOT / "tests" / "fixtures" / "config_DC1-POD01-L1.json")
    for e in fx["data"]["DcimDevice"]["edges"][0]["node"]["interfaces"]["edges"]:
        if e["node"]["name"]["value"] == "Ethernet49/1":
            for ep in e["node"]["connector"]["node"]["connected_endpoints"]["edges"]:
                if ep["node"]["device"]["node"]["name"]["value"] != "DC1-POD01-L1":
                    ep["node"]["device"]["node"]["asn"]["node"]["asn"]["value"] += 1
    assert maximum_paths(H.render(fx["transform"], fx["data"])) == ("3", "3")


def test_svi_mtu_fits_after_vxlan_negative_control():
    """svi_mtu + VXLAN overhead above fabric_link_mtu stops the render."""
    fx = load(ROOT / "tests" / "fixtures" / "config_DC1-POD01-L1.json")
    d = fx["data"]["FabricDesign"]["edges"][0]["node"]
    assert d["svi_mtu"]["value"] + d["vxlan_encap_overhead"]["value"] <= d["fabric_link_mtu"]["value"]
    d["svi_mtu"]["value"] = d["fabric_link_mtu"]["value"]
    assert not renders(fx["transform"], fx["data"])


# ---------------------------------------------------------------- 3. strict rendering
def leaf_paths(obj, path=()):
    """Paths to every value: a dict key holding a scalar, null or empty container, each element of a list of
    scalars, and the key of a non-empty list of scalars (the whole list)."""
    if isinstance(obj, dict):
        for k, val in obj.items():
            if is_scalar_list(val) and val:
                yield path + (k,)
                yield from leaf_paths(val, path + (k,))
            elif isinstance(val, (dict, list)) and val:
                yield from leaf_paths(val, path + (k,))
            else:
                yield path + (k,)
    elif isinstance(obj, list):
        for k, val in enumerate(obj):
            if isinstance(val, (dict, list)):
                yield from leaf_paths(val, path + (k,))
            else:
                yield path + (k,)


def is_scalar_list(val) -> bool:
    return isinstance(val, list) and all(not isinstance(x, (dict, list)) for x in val)


def renders(transform, data) -> bool:
    try:
        H.render(transform, data)
    except (jinja2.UndefinedError, TypeError, ValueError, AttributeError, IndexError, KeyError):
        return False
    return True


def renders_without(transform, data, path) -> bool:
    """Render with the value at path removed (in place, restored afterwards)."""
    node = data
    for p in path[:-1]:
        node = node[p]
    saved = node[path[-1]]
    del node[path[-1]]
    try:
        return renders(transform, data)
    finally:
        if isinstance(node, list):
            node.insert(path[-1], saved)
        else:
            node[path[-1]] = saved


@pytest.mark.parametrize("name", ["DC1-POD01-L1", "DC1-POD01-S1", "DC1-POD01-S1-STRETCHED", "DC1-SS1A",
                                  "DC1-BORDER-SL1", "DC2-BORDER-DCI1", "DC1-BORDER-EDGE1", "DC1-BORDER-BL1",
                                  "DC1-BORDER-DMZ1"])
def test_removing_any_value_fails(name):
    fx = load(ROOT / "tests" / "fixtures" / f"config_{name}.json")
    render = transform_render(fx["transform"])
    survivors = drop_survivors(render, fx["data"])
    # a bogon element is used by the production guard; with the lab flag set its drop changes nothing, so each such
    # survivor must pass the guard probe instead
    probed = {p for p in survivors if p[-3:-1] == ("bogon_prefixes", "value") and guard_probe(fx, p[-1])}
    assert survivors - probed == expected_list_exceptions(fx["data"])
    assert fx == load(ROOT / "tests" / "fixtures" / f"config_{name}.json")       # restored


def guard_probe(fx, index) -> bool:
    """With the lab flag off and an aggregate equal to bogon element <index>, the render stops; with that element
    dropped it renders: the element is what refuses the stand-in."""
    data = copy.deepcopy(fx["data"])
    site = data["DcimDevice"]["edges"][0]["node"]["site"]["node"]
    bogons = data["FabricDesign"]["edges"][0]["node"]["bogon_prefixes"]["value"]
    site["allow_documentation_aggregates"]["value"] = False
    # the aggregate of the element's family = the element; the other family gets a TEST-ONLY prefix outside every
    # bogon block, so only the probed element can refuse the render
    other = "100.128.0.0/22" if ":" in bogons[index] else "2a00:1::/48"
    site["internet_aggregates"]["value"] = [bogons[index], other]
    refused = not renders(fx["transform"], data)
    del bogons[index]
    return refused and renders(fx["transform"], data)


def prefix_in_template(x, g) -> bool:
    """The template's family-aware containment macro, rendered on its own."""
    text = (ROOT / "templates" / "edge_config.j2").read_text(encoding="utf-8")
    start = text.index("{# ---------------------------------------------------------------- strict helpers")
    macros = text[start:text.index("{# ---------------------------------------------------------------- values from")]
    body = text[text.index("{# IPv4 or IPv6 address/prefix"):text.index("{% macro in_prefix(")]
    return H.environment().from_string(macros + body + "{{ prefix_in(x, g) }}").render(x=x, g=g).strip() == "1"


def test_guard_is_ipv6_aware():
    assert prefix_in_template("2001:db8:1::/48", "2001:db8::/32")
    assert prefix_in_template("198.18.4.0/22", "198.18.0.0/15")
    assert not prefix_in_template("2001:db9::/48", "2001:db8::/32")          # negative controls
    assert not prefix_in_template("2001:db8:1::/48", "198.18.0.0/15")
    assert not prefix_in_template("2001:db8::/31", "2001:db8::/32")
    fx = border_fixture("DC1-BORDER-EDGE1")
    site = fx["data"]["DcimDevice"]["edges"][0]["node"]["site"]["node"]
    site["internet_aggregates"]["value"] = ["2001:db8:1::/48"]
    site["allow_documentation_aggregates"]["value"] = False
    assert not renders(fx["transform"], fx["data"])


def transform_render(transform):
    return lambda data: H.render(transform, data)


def try_render(render, data):
    try:
        return render(data)
    except (jinja2.UndefinedError, TypeError, ValueError, AttributeError, IndexError, KeyError):
        return None


def drop_survivors(render, data) -> set:
    """Paths whose removal neither fails the render nor (for a list element) changes the output."""
    base = render(data)
    paths = list(leaf_paths(data))
    assert len(paths) > 200
    out = set()
    for path in paths:
        node = data
        for part in path[:-1]:
            node = node[part]
        saved = node[path[-1]]
        del node[path[-1]]
        try:
            got = try_render(render, data)
        finally:
            if isinstance(node, list):
                node.insert(path[-1], saved)
            else:
                node[path[-1]] = saved
        if got is not None and (not isinstance(path[-1], int) or got == base):
            out.add(path)
    return out


def expected_list_exceptions(data) -> set:
    """The only allowed survivors, computed from the data: list elements naming a port the device has only as a
    free port, or not at all (e.g. firewall_switch_ports entries on a switch without firewalls)."""
    dev = data["DcimDevice"]["edges"][0]["node"]
    used = {i["node"]["name"]["value"] for i in dev["interfaces"]["edges"] if i["node"]["status"]["value"] != "free"}
    # internet policy lists only matter on a switch cabled to an ISP router
    isp = any(e["node"]["device"]["node"].get("role", {}).get("value") == "isp_router"
              for i in dev["interfaces"]["edges"] if (i["node"].get("connector") or {}).get("node")
              for e in i["node"]["connector"]["node"]["connected_endpoints"]["edges"])
    ports = {i["node"]["name"]["value"] for i in dev["interfaces"]["edges"]}
    # firewall_switch_ports only matter on a switch with firewall attachments; the DMZ trunks are not attachments
    #
    me = dev["name"]["value"]
    attached = any(me in {m["node"]["name"]["value"] for m in a["node"]["switch_pair"]["node"]["members"]["edges"]}
                   for a in (data.get("FabricAttachment") or {}).get("edges", []))
    out = set()
    for path in leaf_paths(data):
        node = data
        for part in path:
            node = node[part]
        if isinstance(path[-1], int) and isinstance(node, str) and (node in ports or node.startswith("Ethernet")) \
                and node not in used:
            out.add(path)
        elif isinstance(path[-1], int) and not isp and path[-3] in ("internet_aggregates", "bogon_prefixes",
                                                                          "isp_local_preference"):   #
            out.add(path)
        elif isinstance(path[-1], int) and not attached and path[-3] == "firewall_switch_ports":
            out.add(path)

    return out


def test_element_drop_negative_control():
    """A planted template that ignores the data's last leaf_server_ports element (hardcodes it) is caught."""
    fx = load(ROOT / "tests" / "fixtures" / "config_DC1-POD01-L1.json")
    text = (ROOT / "templates" / "leaf_config.j2").read_text(encoding="utf-8")
    old = "{% set server_ports = d.leaf_server_ports.value %}"
    assert old in text
    planted = text.replace(old, '{% set server_ports = (d.leaf_server_ports.value + ["Ethernet32"]) | unique | list %}')
    tpl = H.environment().from_string(planted)
    survivors = drop_survivors(lambda data: tpl.render(data=data), fx["data"])
    extra = survivors - expected_list_exceptions(fx["data"])
    assert extra and all(p[-1] == len(fx["data"]["FabricDesign"]["edges"][0]["node"]["leaf_server_ports"]["value"]) - 1
                         for p in extra)


@pytest.mark.parametrize("name", ["DC1-POD01-L1", "DC1-POD01-S1", "DC1-POD01-S1-STRETCHED", "DC1-SS1A",
                                  "DC1-BORDER-SL1", "DC1-BORDER-EDGE1", "DC1-BORDER-BL1", "DC1-BORDER-DMZ1"])
def test_null_value_fails(name):
    fx = load(ROOT / "tests" / "fixtures" / f"config_{name}.json")
    design = fx["data"]["FabricDesign"]["edges"][0]["node"]
    survivors = []
    for field in design:
        bad = copy.deepcopy(fx["data"])
        bad["FabricDesign"]["edges"][0]["node"][field]["value"] = None
        if renders(fx["transform"], bad):
            survivors.append(field)
    bad = copy.deepcopy(fx["data"])
    bad["DcimDevice"]["edges"][0]["node"]["loopback0"]["edges"][0]["node"]["ip_addresses"]["edges"][0]["node"][
        "address"]["value"] = ""
    if renders(fx["transform"], bad):
        survivors.append("Loopback0 address")
    assert survivors == []


# ---------------------------------------------------------------- 4. no literal design values
LITERALS = [
    ("IPv4", re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?:/\d+)?\b")),
    ("IPv6", re.compile(r"\b[0-9a-fA-F]{1,4}::|::[0-9a-fA-F]{1,4}\b")),
    ("MAC", re.compile(r"\b[0-9a-fA-F]{4}\.[0-9a-fA-F]{4}\.[0-9a-fA-F]{4}\b|\b(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}\b")),
    ("number", re.compile(r"\b\d{2,}\b")),
]
ALLOWED = {"0.0.0.0/0", "::/0", "256", "32", "16", "128"}   # default route; IP arithmetic (octet, widths, hex base)
# Protocol defaults, not design values: each is one whole template line, matched exactly; the same number anywhere
# else (another line, another name, another value) is still a finding.
PROTOCOL_CONSTANT_LINES = {
    "{% set BGP_DEFAULT_LOCAL_PREF = 100 %}",   # EOS BGP default local-preference, ISP preference guard
}


def literal_findings(text: str) -> list[str]:
    text = "\n".join("" if ln.strip() in PROTOCOL_CONSTANT_LINES else ln for ln in text.splitlines())
    text = re.sub(r"\[(?:decision):[^\]]*\]", "", text)
    text = re.sub(r"\bRFC \d+", "RFC", text)
    found = []
    for kind, rx in LITERALS:
        found += [f"{kind} {m.group(0)}" for m in rx.finditer(text) if m.group(0) not in ALLOWED]
    return found


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.name)
def test_no_literal_design_values(path):
    assert literal_findings(path.read_text(encoding="utf-8")) == []


def test_literal_scan_negative_control():
    planted = ("storm-control broadcast level pps 5000\nrouter bgp 4201001000\n ip address 10.64.0.1/24\n"
               " mtu 9214\n mac 0200.0000.00aa\n ::1 x")
    kinds = {f.split()[0] for f in literal_findings(planted)}
    assert kinds == {"IPv4", "IPv6", "MAC", "number"}


def test_literal_scan_protocol_constant_is_exact():
    """Only the exact declared line is exempt: the same value used inline, under another name or with another value is
    still a finding."""
    assert literal_findings("{% set BGP_DEFAULT_LOCAL_PREF = 100 %}\n") == []
    for planted in ("   set local-preference 100\n", "{% set BGP_DEFAULT_LOCAL_PREF = 150 %}\n",
                    "{% set OTHER = 100 %}\n", "{% set BGP_DEFAULT_LOCAL_PREF = 100 %} x 100\n"):
        assert literal_findings(planted), planted


# ---------------------------------------------------------------- 5. EOS syntax smoke
EOS = {
    0: ("hostname ", "ip tacacs vrf ", "tacacs-server host ", "ip prefix-list ", "route-map ", "router general",
        "ip extcommunity-list ",
        "ip as-path access-list ", "ipv6 prefix-list ", "ipv6 route ",
        "service routing protocols model ",
        "spanning-tree mode ", "spanning-tree mst ",
        "aaa group server tacacs+ ", "aaa authentication login ", "aaa authorization exec ", "ntp server ",
        "ip name-server ", "logging vrf ", "vlan ", "vrf instance ", "interface ", "ip virtual-router mac-address ",
        "ip routing", "no ip routing vrf ", "ipv6 unicast-routing", "ip route vrf ", "ip route ", "router bfd",
        "router bgp ", "maintenance",
        "management api http-commands", "management api gnmi", "management security", "end"),
    1: ("name ", "server ", "description ", "switchport mode trunk", "switchport trunk allowed vlan ",
        "spanning-tree portfast", "spanning-tree bpduguard enable", "storm-control ", "evpn ethernet-segment",
        "lacp system-id ", "lacp timer ",
        "no shutdown", "shutdown", "channel-group ", "mtu ", "no switchport", "ipv6 enable", "vrf ", "ip address ",
        "ip address virtual ", "vxlan source-interface ", "vxlan udp-port ", "vxlan vlan ", "vxlan vrf ",
        "multihop interval ", "router-id ", "seq ", "match ip address prefix-list ", "set community no-export",
        "set local-preference ",
        "match as-path ", "ipv6 address ", "match ipv6 address prefix-list ", "address-family ipv6",
        "control-functions", "bgp bestpath as-path multipath-relax", "no bgp default ipv4-unicast", "maximum-paths ",
        "bgp convergence time ", "bgp convergence slow-peer time ", "update wait-for-convergence", "update wait-install",
        "set as-path prepend ", "profile bgp ", "profile unit ",
        "neighbor ", "vlan ",
        "address-family evpn", "address-family ipv4", "protocol ", "transport grpc ", "ssl profile "),
    2: ("identifier ", "route-target import ", "route-target export evpn ", "route-target import evpn ",
        "route-target both ", "rd ", "redistribute learned", "redistribute connected", "host-flap detection ",
        "neighbor ", "network ", "router-id ", "no shutdown", "vrf ", "maximum-paths ", "address-family ipv4",
        "code", "bgp bestpath as-path multipath-relax", "address-family ipv6", "initiator route-map ", "on-boot duration ", "certificate "),
    3: ("neighbor ", "function ", "}", "EOF", "redistribute connected"),
    4: ("return ", "if ", "}"),
    5: ("return ",),
}


def syntax_findings(text: str) -> list[str]:
    found, depth_prev = [], 0
    for n, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if stripped in ("!", VAULT_MARKER) and indent in (0, 3, 6):
            depth_prev = indent // 3
            continue
        if indent % 3 or indent // 3 not in EOS or indent // 3 > depth_prev + 1:
            found.append(f"{n}: indentation: {line!r}")
        elif not stripped.startswith(EOS[indent // 3]) and stripped not in EOS[indent // 3]:
            found.append(f"{n}: unknown command: {line!r}")
        depth_prev = indent // 3
    return found


@pytest.mark.parametrize("path", sorted(BASELINES.glob("*.cfg")), ids=lambda p: p.stem)
def test_eos_syntax_smoke(path):
    text = path.read_text(encoding="utf-8")
    assert syntax_findings(text) == []
    assert text.endswith("\nend")


def test_eos_syntax_smoke_negative_control():
    good = (BASELINES / "DC1-POD01-L1.cfg").read_text(encoding="utf-8")
    assert syntax_findings(good.replace("   no switchport\n", "   no swichport\n", 1))
    assert syntax_findings(good.replace("   no switchport\n", "  no switchport\n", 1))
    assert syntax_findings(good.replace("hostname ", "      hostname ", 1))


# ---------------------------------------------------------------- template structure
def test_border_templates_share_one_body():
    def body(name):
        text = (ROOT / "templates" / name).read_text(encoding="utf-8")
        return text[text.index("{# ---------------------------------------------------------------- strict helpers"):]
    bodies = {body(f"{r}_config.j2").split("{% if req(dev.role.value) !=")[1].split("\n", 1)[1]
              for r in ("border_leaf", "service_leaf", "dci", "edge", "dmz")}
    assert len(bodies) == 1


def border_shape_findings(text: str, role: str) -> list[str]:
    """Role shape of a border pod config: what each role must and must not carry."""
    found = []
    def has(rx):
        return re.search(rx, text, re.M) is not None
    vtep = role in ("border_leaf", "service_leaf", "dci")
    if has(r"^interface Vxlan1$") != vtep:
        found.append("VXLAN presence")
    if has(r"^   neighbor interface Ethernet") != vtep:
        found.append("unnumbered fabric presence")
    sl = role == "service_leaf"
    if has(r"^interface Port-Channel") != sl or has(r"^interface Vlan") != sl:
        found.append("firewall attachment presence")
    if has(r"^   neighbor \S+ peer group EVPN-OVERLAY-CORE$") != (role == "dci"):
        found.append("EVPN gateway presence")
    numbered = re.findall(r"^interface (\S+)\n((?:   .*\n)*?)   ip address (\S+/31)$", text, re.M)
    if bool(numbered) != (role in ("border_leaf", "dci", "edge")):
        found.append("numbered /31 links presence")
    if role == "border_leaf" and any("   vrf " not in block for _n, block, _a in numbered):
        found.append("border leaf edge port outside edge_link_vrf")
    if role == "edge":
        found += edge_policy_findings(text)
    if role == "dmz":
        found += dmz_findings(text)
    return found


def dmz_findings(text: str) -> list[str]:
    """L2-only DMZ: no routing protocol, no address but Loopback0 and management, at least
    one trunk, and every trunk carries exactly the VLANs the switch defines."""
    found = []
    if re.search(r"^router (bgp|bfd)", text, re.M):
        found.append("routing on the L2-only DMZ")
    blocks = re.findall(r"^interface (\S+)\n((?:   .*\n)*)", text, re.M)
    if [n for n, b in blocks if re.search(r"^   ipv6? address ", b, re.M)
            and not n.startswith(("Loopback0", "Management"))]:
        found.append("address on the L2-only DMZ")
    vlans = sorted(int(x) for x in re.findall(r"^vlan (\d+)$", text, re.M))
    trunks = [re.search(r"^   switchport trunk allowed vlan (\S+)$", b, re.M) for n, b in blocks
              if "   switchport mode trunk\n" in b]
    if not trunks or not vlans:
        found.append("no DMZ trunk or VLAN")
    if any(m is None or sorted(int(x) for x in m.group(1).split(",")) != vlans for m in trunks):
        found.append("DMZ trunk does not carry exactly the DMZ VLANs")
    return found


def edge_policy_findings(text: str) -> list[str]:
    """Edge policy: ISP neighbors up with in/out route-maps and a
    route limit; in = the default route only; out = the DC aggregates only; border leaves get only a default, and
    only while an ISP-learned default exists."""
    found = []
    lists = {n: re.findall(r"^   seq \d+ permit (.+)$", body, re.M)
             for n, body in re.findall(r"^ip prefix-list (\S+)\n((?:   .*\n)*)", text, re.M)}
    clauses = re.findall(r"^route-map (\S+) (permit|deny) (\d+)\n((?:   .*\n)*)", text, re.M)

    def matches(rm):
        return [(act, (re.search(r"match ip address prefix-list (\S+)", body) or [None, None])[1])
                for name, act, _seq, body in clauses if name == rm and "match ipv6 " not in body]
    isp = re.findall(r"^   neighbor ([\d.]+) description \S+-ISP\d+ ", text, re.M)       # IPv4 sessions
    bl = re.findall(r"^   neighbor ([\d.]+) description \S+-BL\d+ ", text, re.M)
    if not isp or not bl:
        return ["edge without ISP or border leaf neighbors"]
    for n in isp:
        if re.search(rf"^   neighbor {re.escape(n)} shutdown$", text, re.M):
            found.append("ISP neighbor shut down")
        rin = re.search(rf"^   neighbor {re.escape(n)} route-map (\S+) in$", text, re.M)
        rout = re.search(rf"^   neighbor {re.escape(n)} route-map (\S+) out$", text, re.M)
        limit = rf"^   neighbor {re.escape(n)} maximum-routes [1-9]\d*( warning-limit \d+ percent)?$"
        if not re.search(limit, text, re.M):
            found.append("ISP neighbor without a finite maximum-routes")
        if not rout or [a for a, _p in matches(rout.group(1))] != ["permit"]:
            found.append("ISP outbound is not a single permit clause")
        else:
            out = lists.get(matches(rout.group(1))[0][1], [])
            if not out or any(" " in x for x in out):
                found.append("ISP outbound permits more than the exact aggregates")
            if not all(re.search(rf"^      network {re.escape(x)}$", text, re.M) for x in out):
                found.append("aggregate not originated")
        if not rin:
            found.append("ISP inbound without route-map")
        else:
            m = matches(rin.group(1))
            if len(m) != 1 or m[0][0] != "permit" or lists.get(m[0][1]) != ["0.0.0.0/0"]:
                found.append("ISP inbound accepts more than the default route")
        if not re.search(rf"^   neighbor {re.escape(n)} maximum-routes \d+ warning-limit \d+ percent$", text, re.M):
            found.append("ISP neighbor without a warning limit")
        acc = re.search(rf"^   neighbor {re.escape(n)} maximum-accepted-routes (\d+)$", text, re.M)
        rec = re.search(rf"^   neighbor {re.escape(n)} maximum-routes (\d+)", text, re.M)
        if not acc or not rec or int(acc.group(1)) >= int(rec.group(1)):
            found.append("ISP accepted-route cap missing or not below the received limit")
    for n in bl:
        if re.search(rf"^   neighbor {re.escape(n)} default-originate", text, re.M):
            found.append("originated default to a border leaf")
        rout = re.search(rf"^   neighbor {re.escape(n)} route-map (\S+) out$", text, re.M)
        if rout:
            body = [b for name, _a, _s, b in clauses if name == rout.group(1) and "match ipv6 " not in b]
            al = re.search(r"match as-path (\S+)", "".join(body))
            peers = "|".join(map(re.escape, isp))
            isp_asns = set(re.findall(rf"^   neighbor (?:{peers}) remote-as (\d+)$", text, re.M))
            listed = set()
            if al:
                listed = set(re.findall(rf"^ip as-path access-list {re.escape(al.group(1))} permit \^(\d+)_$",
                                        text, re.M))
            if not al or listed != isp_asns or len(body) != 1:
                found.append("border leaves get a default not learned from the ISPs")
        if not rout or [lists.get(pl) for _a, pl in matches(rout.group(1))] != [["0.0.0.0/0"]]:
            found.append("border leaf gets more than a default route")
    return found


@pytest.mark.parametrize("path", sorted(BASELINES.glob("DC*-BORDER-*.cfg")), ids=lambda p: p.stem)
def test_border_shape(path):
    role = load(ROOT / "tests" / "fixtures" / f"config_{path.stem}.json")["transform"].removesuffix("_config")
    assert border_shape_findings(path.read_text(encoding="utf-8"), role) == []


DMZ_FIXTURES = ["DC1-BORDER-DMZ1", "DC2-BORDER-DMZ1"]


def dmz_vlans_of(data) -> list[int]:
    """DMZ VLAN ids of the device's switch pair, straight from the query reply."""
    me = data["DcimDevice"]["edges"][0]["node"]["name"]["value"]
    return sorted(e["node"]["vlan_id"]["value"] for e in data["FabricL2Vlan"]["edges"]
                  if me in [m["node"]["name"]["value"] for m in e["node"]["switch_pair"]["node"]["members"]["edges"]])


def firewall_ports_of(data) -> list[str]:
    dev = data["DcimDevice"]["edges"][0]["node"]
    return sorted(i["node"]["name"]["value"] for i in dev["interfaces"]["edges"]
                  if (i["node"].get("connector") or {}).get("node") and any(
                      e["node"]["device"]["node"]["role"]["value"] == "firewall"
                      for e in i["node"]["connector"]["node"]["connected_endpoints"]["edges"]))


@pytest.mark.parametrize("name", DMZ_FIXTURES)
def test_dmz_trunks_are_the_data(name):
    """Each firewall-facing port is a trunk of exactly the pair's FabricL2Vlan ids, and those are the only VLANs."""
    data = border_fixture(name)["data"]
    text = (BASELINES / f"{name}.cfg").read_text(encoding="utf-8")
    vlans, ports = dmz_vlans_of(data), firewall_ports_of(data)
    assert vlans and ports
    assert sorted(int(x) for x in re.findall(r"^vlan (\d+)$", text, re.M)) == vlans
    trunks = sorted(n for n, b in re.findall(r"^interface (\S+)\n((?:   .*\n)*)", text, re.M)
                    if "   switchport mode trunk\n" in b
                    and f"   switchport trunk allowed vlan {','.join(map(str, vlans))}\n" in b)
    assert trunks == ports


def test_dmz_negative_controls():
    dmz = (BASELINES / "DC1-BORDER-DMZ1.cfg").read_text(encoding="utf-8")
    edge = (BASELINES / "DC1-BORDER-EDGE1.cfg").read_text(encoding="utf-8")
    assert {"routing on the L2-only DMZ", "address on the L2-only DMZ"} <= set(dmz_findings(edge))
    first = re.search(r"^vlan (\d+)$", dmz, re.M).group(1)
    assert "DMZ trunk does not carry exactly the DMZ VLANs" in dmz_findings(
        re.sub(rf"^(   switchport trunk allowed vlan ){first},", r"\1", dmz, count=1, flags=re.M))
    fx = border_fixture("DC1-BORDER-DMZ1")          # a DMZ VLAN whose gateway is not a trunk peer stops the render
    fx["data"]["FabricL2Vlan"]["edges"][0]["node"]["gateway_devices"]["edges"].pop()
    assert not renders(fx["transform"], fx["data"])
    fx = border_fixture("DC1-BORDER-DMZ1")          # a DMZ pair without DMZ VLANs stops the render
    me = fx["data"]["DcimDevice"]["edges"][0]["node"]["name"]["value"]
    fx["data"]["FabricL2Vlan"]["edges"] = [e for e in fx["data"]["FabricL2Vlan"]["edges"] if me not in [
        m["node"]["name"]["value"] for m in e["node"]["switch_pair"]["node"]["members"]["edges"]]]
    assert not renders(fx["transform"], fx["data"])
    fx = border_fixture("DC1-BORDER-EDGE1")         # an L2-only VLAN on a routed switch's pair stops the render
    vlan = fx["data"]["FabricL2Vlan"]["edges"][0]["node"]
    vlan["switch_pair"]["node"]["members"]["edges"][0]["node"]["name"]["value"] = "DC1-BORDER-EDGE1"
    assert not renders(fx["transform"], fx["data"])


def test_border_shape_negative_control():
    bl = (BASELINES / "DC1-BORDER-BL1.cfg").read_text(encoding="utf-8")
    assert "border leaf edge port outside edge_link_vrf" in border_shape_findings(
        bl.replace("   vrf TRANSIT\n   ip address", "   ip address", 1), "border_leaf")
    edge = (BASELINES / "DC1-BORDER-EDGE1.cfg").read_text(encoding="utf-8")
    isp = re.search(r"^   neighbor (\S+) description \S+-ISP", edge, re.M).group(1)
    assert "ISP neighbor shut down" in border_shape_findings(
        edge.replace(f"   neighbor {isp} maximum-routes",
                     f"   neighbor {isp} shutdown\n   neighbor {isp} maximum-routes"),
        "edge")
    leak = "permit 0.0.0.0/0\n   seq 2 permit 10.0.0.0/8 le 32\n"
    assert edge_policy_findings(edge.replace("permit 0.0.0.0/0\n", leak))
    assert "ISP inbound accepts more than the default route" in edge_policy_findings(
        re.sub(r"^(route-map RM-ISP-IN-V4-\S+ permit 1\n)   match .*\n", r"\1", edge, flags=re.M))
    assert "border leaves get a default not learned from the ISPs" in edge_policy_findings(
        re.sub(r"^(route-map RM-EDGE-TO-BORDER-V4 permit 1\n(?:   .*\n)*?)   match as-path .*\n", r"\1", edge,
               flags=re.M))
    assert "ISP accepted-route cap missing or not below the received limit" in edge_policy_findings(
        re.sub(r"^   neighbor \S+ maximum-accepted-routes \d+\n", "", edge, count=1, flags=re.M))
    assert edge_policy_findings(re.sub(rf"^   neighbor {re.escape(isp)} maximum-routes .*\n", "", edge, flags=re.M))
    bl = re.search(r"^   neighbor (\S+) description \S+-BL\d+ ", edge, re.M).group(1)
    assert "originated default to a border leaf" in edge_policy_findings(
        edge.replace(f"   neighbor {bl} route-map",
                     f"   neighbor {bl} default-originate\n   neighbor {bl} route-map", 1))
    assert edge_policy_findings(re.sub(r" warning-limit \d+ percent$", "", edge, count=1, flags=re.M))
    assert edge_policy_findings(re.sub(r"^ip as-path access-list \S+ permit .*\n", "", edge, count=1, flags=re.M))
    fx = border_fixture("DC1-BORDER-EDGE1")         # documentation stand-ins refused without the lab flag
    fx["data"]["DcimDevice"]["edges"][0]["node"]["site"]["node"]["allow_documentation_aggregates"]["value"] = False
    assert not renders(fx["transform"], fx["data"])
    assert edge_policy_findings(edge.replace("   seq 1 permit 198.18.0.0/22\n",
                                             "   seq 1 permit 198.18.0.0/22 le 32\n", 1))
    assert "VXLAN presence" in border_shape_findings(edge, "dci")


def dci_filter_findings(text: str) -> list[str]:
    """B1: DCI circuits carry only DCI loopbacks; the EVPN gateway is type-5 only both ways."""
    found = []
    los = [re.search(rf"^interface {n}\n(?:   .*\n)*?   ip address (\S+)/32$", text, re.M)
           for n in ("Loopback0", "Loopback1")]
    own = sorted(m.group(1) for m in los if m)
    lists = {n: sorted(re.findall(r"^   seq \d+ permit (\S+)/32$", body, re.M))
             for n, body in re.findall(r"^ip prefix-list (\S+)\n((?:   .*\n)*)", text, re.M)}
    maps = {n: (body, act)
            for n, act, body in re.findall(r"^route-map (\S+) (permit|deny) \d+\n((?:   .*\n)*)", text, re.M)}
    circuits = re.findall(r"^   neighbor (\S+) description \S+-DCI\d+ ", text, re.M)
    peers = set(re.findall(r"^   neighbor \S+ description (\S+-DCI\d+) ", text, re.M))
    if not circuits:
        return ["no DCI circuit neighbors"]
    for direction in ("in", "out"):
        names = {re.search(rf"^   neighbor {re.escape(c)} route-map (\S+) {direction}$", text, re.M) for c in circuits}
        if None in names or len({m.group(1) for m in names}) != 1:
            found.append(f"circuit neighbor without route-map {direction}")
            continue
        body = maps.get(names.pop().group(1), ("", ""))[0]
        pl = re.search(r"match ip address prefix-list (\S+)", body)
        if not pl or pl.group(1) not in lists:
            found.append(f"route-map {direction} matches no prefix-list")
        elif direction == "out" and lists[pl.group(1)] != own:
            found.append("outbound prefix-list is not exactly the own Loopback0/Loopback1")
        elif direction == "in":
            remote = lists[pl.group(1)]
            if len(remote) != 2 * len(peers) or set(remote) & set(own):
                found.append("inbound prefix-list is not the remote DCI Loopback0/Loopback1 only")
            if "set community no-export" not in body:
                found.append("inbound filter does not keep remote loopbacks out of the fabric")
    for direction in ("in", "out"):
        if not re.search(rf"^      neighbor EVPN-OVERLAY-CORE rcf {direction} (\S+)\(\)$", text, re.M):
            found.append(f"EVPN gateway without rcf {direction}")
    # optional first clause: the explicit deny of stretched VLAN route-targets (no L2 between DCs)
    fn = re.search(r"^         function (\S+)\(\) \{\n"
                   r"(?:            if ext_community match ext_community_list \S+ \{\n               return false;\n"
                   r"            \}\n)?"
                   r"            return evpn\.route_type is EVPN_IP_PREFIX;\n         \}$",
                   text, re.M)
    if not fn:
        found.append("no type-5-only RCF function")
    if not re.search(r"^      neighbor EVPN-OVERLAY-CORE domain remote$", text, re.M):
        found.append("EVPN gateway peers not in the remote domain")
    if not re.search(r"^      neighbor default next-hop-self received-evpn-routes route-type ip-prefix inter-domain$",
                     text, re.M):
        found.append("no inter-domain next-hop-self for type-5 routes")
    return found


def test_dci_filters():
    for dc in ("DC1", "DC2"):
        assert dci_filter_findings((BASELINES / f"{dc}-BORDER-DCI1.cfg").read_text(encoding="utf-8")) == []


def test_dci_filters_negative_control():
    good = (BASELINES / "DC2-BORDER-DCI1.cfg").read_text(encoding="utf-8")
    assert dci_filter_findings(re.sub(r"^   neighbor \S+ route-map \S+ out\n", "", good, count=1, flags=re.M))
    assert dci_filter_findings(good.replace("   seq 2 permit", "   seq 3 permit 10.0.0.0/32\n   seq 2 permit", 1))
    assert dci_filter_findings(good.replace("      neighbor EVPN-OVERLAY-CORE rcf out", "      neighbor X rcf out"))
    assert dci_filter_findings(good.replace("   set community no-export\n", ""))
    assert dci_filter_findings(good.replace("      neighbor EVPN-OVERLAY-CORE domain remote\n", ""))
    assert dci_filter_findings(good.replace("ip-prefix inter-domain", "ip-prefix interdomain"))


def firewall_pairing_findings(dc) -> list[str]:
    """M2: each firewall unit is cabled to the same port on both members of its attach pair."""
    found = []
    for pair in dc.pairs.values():
        ports = {}
        for member in pair.members:
            for (dev, port), ln in dc.links.items():
                if dev != member:
                    continue
                far = ln.b_device if ln.a_device == member else ln.a_device
                if dc.devices[far].role == "firewall":
                    ports.setdefault(far, {}).setdefault(member, []).append(port)
        for unit, per_member in ports.items():
            got = [tuple(sorted(per_member.get(m, []))) for m in pair.members]
            if len(set(got)) != 1 or len(got[0]) != 1:
                found.append(f"{unit}: ports {got} on {pair.name}")
    return found


def test_firewall_units_on_the_same_port_of_both_members():
    dc = B.Dc(["DC1", "DC2"])
    assert any(d.role == "firewall" for d in dc.devices.values())
    assert firewall_pairing_findings(dc) == []


def test_firewall_pairing_negative_control():
    dc = B.Dc(["DC1", "DC2"])
    key = next(k for k, ln in dc.links.items() if k[0].endswith("-SL2") and
               dc.devices[ln.a_device if ln.b_device == k[0] else ln.b_device].role == "firewall")
    ln = dc.links.pop(key)
    moved = "Ethernet7/1"
    dc.links[(key[0], moved)] = ln
    assert firewall_pairing_findings(dc)


def border_fixture(name):
    return load(ROOT / "tests" / "fixtures" / f"config_{name}.json")


def set_port(fx, port, field, value):
    for e in fx["data"]["DcimDevice"]["edges"][0]["node"]["interfaces"]["edges"]:
        if e["node"]["name"]["value"] == port:
            if field in ("address", "address6"):
                for a in e["node"]["ip_addresses"]["edges"]:
                    if (":" in a["node"]["address"]["value"]) == (field == "address6"):
                        a["node"]["address"]["value"] = value
            else:
                e["node"][field]["value"] = value


def test_minor_checks_negative_controls():
    fx = border_fixture("DC1-BORDER-SL1")           # m1: SVI outside its attachment prefix
    set_port(fx, "Vlan3800", "address", "10.64.61.9/29")
    assert not renders(fx["transform"], fx["data"])
    fx = border_fixture("DC1-BORDER-SL1")           # m1: firewall address equal to the SVI
    att = fx["data"]["FabricAttachment"]["edges"][0]["node"]
    svi = [e for e in fx["data"]["DcimDevice"]["edges"][0]["node"]["interfaces"]["edges"]
           if e["node"]["name"]["value"] == f"Vlan{att['vlan_id']['value']}"][0]
    svi_address = svi["node"]["ip_addresses"]["edges"][0]["node"]["address"]["value"]
    att["peer_address"]["node"]["address"]["value"] = svi_address
    assert not renders(fx["transform"], fx["data"])
    fx = load(ROOT / "tests" / "fixtures" / "config_DC1-POD01-L1.json")   # m2: override below 1
    set_port(fx, "Ethernet1", "storm_control_multicast_pps", 0)
    assert not renders(fx["transform"], fx["data"])
    fx = border_fixture("DC1-BORDER-EDGE1")         # m2: override on a border port
    set_port(fx, "Ethernet25/1", "storm_control_multicast_pps", 20000)
    assert not renders(fx["transform"], fx["data"])


def port_mtu(text, port):
    return re.search(rf"^interface {re.escape(port)}\n(?:   .*\n)*?   mtu (\d+)$", text, re.M).group(1)


def test_external_mtu_and_gateway_limits():
    d = border_fixture("DC1-BORDER-EDGE1")["data"]["FabricDesign"]["edges"][0]["node"]
    edge = (BASELINES / "DC1-BORDER-EDGE1.cfg").read_text(encoding="utf-8")
    dci = (BASELINES / "DC2-BORDER-DCI1.cfg").read_text(encoding="utf-8")
    assert port_mtu(edge, "Ethernet29/1") == str(d["external_link_mtu"]["value"])          # m3: edge-ISP
    assert port_mtu(edge, "Ethernet25/1") == str(d["fabric_link_mtu"]["value"])           # edge-BL stays fabric
    assert port_mtu(dci, "Ethernet33/1") == str(d["dci_link_mtu"]["value"])                # m3: DCI circuit
    limit = d["evpn_gateway_max_routes"]["value"]
    assert re.search(rf"^   neighbor EVPN-OVERLAY-CORE maximum-routes {limit}$", dci, re.M)
    assert d["evpn_gateway_max_routes"]["value"] > 0                                       # m5: finite
    assert maximum_paths(edge) == ("4", "4") and "multipath-relax" in edge                 # m4: both BLs
    fx = border_fixture("DC1-BORDER-EDGE1")
    fx["data"]["FabricDesign"]["edges"][0]["node"]["external_multipath_relax"]["value"] = False
    out = H.render(fx["transform"], fx["data"])
    assert maximum_paths(out) == ("2", "2") and "multipath-relax" not in out              # negative control


def ipv6_findings(text: str, role: str) -> list[str]:
    """IPv6 scope: IPv6 only on the edge-ISP and BL-edge links (default VRF on the
    edge, TRANSIT on the
    BL) and on the TRANSIT attachment SVI; ISP IPv6 inbound = ::/0 only, outbound = the IPv6 aggregates; the edge
    sends the border leaves only the ISP-learned ::/0; every IPv6 neighbor is activated in an ipv6 address family."""
    found = []
    v6_ifs = re.findall(r"^interface (\S+)\n((?:   .*\n)*?)   ipv6 address (\S+)$", text, re.M)
    v6_neighbors = re.findall(r"^ +neighbor ([0-9a-f]*:[0-9a-f:]*) remote-as (\d+)$", text, re.M)
    activated = re.findall(r"^ +neighbor ([0-9a-f]*:[0-9a-f:]*) activate$", text, re.M)
    if sorted(n for n, _a in v6_neighbors) != sorted(activated):
        found.append("IPv6 neighbor not activated (or activated without a session)")
    if not re.search(r"^ +address-family ipv6$", text, re.M) and v6_neighbors:
        found.append("IPv6 neighbors without an ipv6 address family")
    for name, block, _a in v6_ifs:
        if role == "border_leaf" and "   vrf TRANSIT" not in block:
            found.append(f"IPv6 outside TRANSIT on {name}")
        if role == "service_leaf" and ("   vrf TRANSIT" not in block or not name.startswith("Vlan")):
            found.append(f"IPv6 outside the TRANSIT attachment on {name}")
    if role in ("border_leaf", "service_leaf", "edge") and not v6_ifs:
        found.append("no IPv6 where the IPv6 scope needs it")
    if role in ("dci",) and (v6_ifs or v6_neighbors):
        found.append("IPv6 on a DCI switch")
    if role == "edge":
        lists = {n: re.findall(r"^   seq \d+ permit (\S+)$", body, re.M)
                 for n, body in re.findall(r"^ipv6 prefix-list (\S+)\n((?:   .*\n)*)", text, re.M)}
        maps = {(n, s): b for n, _a, s, b in re.findall(r"^route-map (\S+) (permit|deny) (\d+)\n((?:   .*\n)*)",
                                                         text, re.M)}

        def v6_lists(rm):
            return [lists.get(m) for (n, _s), b in maps.items() if n == rm
                    for m in re.findall(r"match ipv6 address prefix-list (\S+)", b)]
        isp6 = re.findall(r"^   neighbor (\S*:\S*) description \S+-ISP\d+ ", text, re.M)
        bl6 = re.findall(r"^   neighbor (\S*:\S*) description \S+-BL\d+ ", text, re.M)
        if not isp6 or not bl6:
            found.append("edge without IPv6 ISP or border leaf sessions")
        for n in isp6:
            rin = re.search(rf"^   neighbor {re.escape(n)} route-map (\S+) in$", text, re.M)
            rout = re.search(rf"^   neighbor {re.escape(n)} route-map (\S+) out$", text, re.M)
            if not rin or v6_lists(rin.group(1)) != [["::/0"]]:
                found.append("ISP IPv6 inbound accepts more than ::/0")
            aggs = re.findall(r"^   ipv6 route (\S+) Null0$|^ipv6 route (\S+) Null0$", text, re.M)
            if not rout or v6_lists(rout.group(1)) != [[a or b for a, b in aggs]]:
                found.append("ISP IPv6 outbound is not exactly the IPv6 aggregates")
            if not re.search(rf"^   neighbor {re.escape(n)} maximum-accepted-routes \d+$", text, re.M):
                found.append("ISP IPv6 session without an accepted-route cap")
        for n in bl6:
            rout = re.search(rf"^   neighbor {re.escape(n)} route-map (\S+) out$", text, re.M)
            body = "".join(b for (nm, _s), b in maps.items() if rout and nm == rout.group(1)
                           and "match ipv6" in b)
            if not rout or v6_lists(rout.group(1)) != [["::/0"]] or "match as-path" not in body:
                found.append("border leaves get more than the ISP-learned ::/0")
    return found


@pytest.mark.parametrize("path", sorted(BASELINES.glob("DC*-BORDER-*.cfg")), ids=lambda p: p.stem)
def test_ipv6_shape(path):
    role = load(ROOT / "tests" / "fixtures" / f"config_{path.stem}.json")["transform"].removesuffix("_config")
    assert ipv6_findings(path.read_text(encoding="utf-8"), role) == []


def test_ipv6_shape_negative_control():
    edge = (BASELINES / "DC1-BORDER-EDGE1.cfg").read_text(encoding="utf-8")
    assert "ISP IPv6 inbound accepts more than ::/0" in ipv6_findings(
        edge.replace("   seq 1 permit ::/0\n", "   seq 1 permit ::/0\n   seq 2 permit 2000::/3\n", 1), "edge")
    assert "IPv6 neighbor not activated (or activated without a session)" in ipv6_findings(
        re.sub(r"^      neighbor \S*:\S* activate\n", "", edge, count=1, flags=re.M), "edge")
    assert "border leaves get more than the ISP-learned ::/0" in ipv6_findings(
        re.sub(r"^(route-map RM-EDGE-TO-BORDER-V6 permit 1\n(?:   .*\n)*?)   match as-path .*\n", r"\1", edge,
               flags=re.M), "edge")
    sl = (BASELINES / "DC1-BORDER-SL1.cfg").read_text(encoding="utf-8")
    no_v6 = re.sub(r"^   ipv6 address .*\n", "", sl, flags=re.M)
    assert "no IPv6 where the IPv6 scope needs it" in ipv6_findings(no_v6,
                                                           "service_leaf")
    fx = border_fixture("DC1-BORDER-SL1")          # an attachment IPv6 prefix on a non-IPv6 VRF stops the render
    att = [e["node"] for e in fx["data"]["FabricAttachment"]["edges"]
           if e["node"]["vrf"]["node"]["name"]["value"] == "PROD"]
    att[0]["prefix_v6"] = {"node": {"prefix": {"value": "2001:db8:1:100::/64"}}}
    att[0]["peer_address_v6"] = {"node": {"address": {"value": "2001:db8:1:100::3/64"}}}
    assert not renders(fx["transform"], fx["data"])
    fx = border_fixture("DC1-BORDER-SL1")          # SVI IPv6 outside the attachment prefix stops the render
    set_port(fx, "Vlan3804", "address6", "2001:db8:1:999::1/64")
    assert not renders(fx["transform"], fx["data"])


def family_findings(text: str) -> list[str]:
    """B1, M1, M3: networks only in their own address family; each route-map holds
    clauses of one family only; IPv6 ISP sessions use the IPv6 limits and route-maps."""
    found = []
    for af, body in re.findall(r"^   address-family (ipv4|ipv6)\n((?:      .*\n)*)", text, re.M):
        for net in re.findall(r"^      network (\S+)$", body, re.M):
            if (":" in net) != (af == "ipv6"):
                found.append(f"{net} under address-family {af}")
    fams = {}
    for name, body in re.findall(r"^route-map (\S+) (?:permit|deny) \d+\n((?:   .*\n)*)", text, re.M):
        for kind in re.findall(r"match (ip|ipv6) address", body):
            fams.setdefault(name, set()).add(kind)
    found += [f"route-map {n} mixes families" for n, f in fams.items() if len(f) > 1]
    for n in re.findall(r"^   neighbor (\S*:\S*) description \S+-ISP\d+ ", text, re.M):
        for rm in re.findall(rf"^   neighbor {re.escape(n)} route-map (\S+) (?:in|out)$", text, re.M):
            if fams.get(rm) != {"ipv6"}:
                found.append(f"IPv6 ISP session {n} uses route-map {rm}")
    return found


@pytest.mark.parametrize("path", sorted(BASELINES.glob("DC*-BORDER-*.cfg")), ids=lambda p: p.stem)
def test_address_families_kept_apart(path):
    assert family_findings(path.read_text(encoding="utf-8")) == []


def test_address_families_negative_control():
    edge = (BASELINES / "DC1-BORDER-EDGE1.cfg").read_text(encoding="utf-8")
    v6 = re.search(r"^      network (\S*:\S*)$", edge, re.M).group(1)
    assert family_findings(edge.replace("   address-family ipv4\n", f"   address-family ipv4\n      network {v6}\n", 1))
    assert family_findings(re.sub(r"^route-map RM-ISP-IN-V6-(\S+) permit 1$", r"route-map RM-ISP-IN-V4-\1 permit 2", edge,
                                   count=1, flags=re.M))
    limits = border_fixture("DC1-BORDER-EDGE1")["data"]["FabricDesign"]["edges"][0]["node"]
    isp6 = re.search(r"^   neighbor (\S*:\S*) description \S+-ISP", edge, re.M).group(1)
    received6 = limits["isp_max_routes_v6"]["value"]
    assert re.search(rf"^   neighbor {re.escape(isp6)} maximum-routes {received6} ", edge, re.M)
    assert re.search(rf"^   neighbor {re.escape(isp6)} maximum-accepted-routes "
                     rf"{limits['isp_max_accepted_routes_v6']['value']}$", edge, re.M)
    assert limits["isp_max_routes_v6"]["value"] != limits["isp_max_routes"]["value"]


def test_spine_templates_share_one_body():
    def body(name):
        text = (ROOT / "templates" / name).read_text(encoding="utf-8")
        return text[text.index("{# ---------------------------------------------------------------- common spine"):]
    pod = body("pod_spine_config.j2")
    shared = POD_BOUNDARY.sub("", pod)        # the pod boundary blocks are pod spine only
    ss = body("super_spine_config.j2")
    assert len(POD_BOUNDARY.findall(pod)) == 2 and len(BORDER_BOUNDARY.findall(ss)) == 2
    assert shared == BORDER_BOUNDARY.sub("", ss)       # the border boundary blocks are super-spine only
    assert pod != ss and shared != ss       # negative control: unstripped, the bodies differ


def test_vault_marker_and_no_secret_lines():
    for path in sorted(BASELINES.glob("*.cfg")):
        text = path.read_text(encoding="utf-8")
        assert text.count(VAULT_MARKER) == 1
        assert not re.search(r"^\s*(username|tacacs-server key|enable secret)\b|secret sha512|password ", text, re.M)


def tacacs_findings(text: str) -> list[str]:
    """Every server of the TACACS+ group has a host line in the same VRF, and a source interface exists for that VRF;
    no TACACS+ line at all when the group is not rendered."""
    group = re.findall(r"^aaa group server tacacs\+ \S+\n((?:   .*\n)*)", text, re.M)
    servers = re.findall(r"^   server (\S+) vrf (\S+)$", "".join(group), re.M)
    hosts = set(re.findall(r"^tacacs-server host (\S+) vrf (\S+)$", text, re.M))
    found = [f"no host line for {s} vrf {v}" for s, v in servers if (s, v) not in hosts]
    for vrf in {v for _s, v in servers}:
        if not re.search(rf"^ip tacacs vrf {re.escape(vrf)} source-interface \S+$", text, re.M):
            found.append(f"no source-interface for vrf {vrf}")
    if not servers and re.search(r"tacacs", text):
        found.append("TACACS+ lines without servers")
    if servers and not re.search(r"^aaa authentication login default group \S+ local$", text, re.M):
        found.append("login does not use the group")
    return found


@pytest.mark.parametrize("path", sorted(BASELINES.glob("*.cfg")), ids=lambda p: p.stem)
def test_tacacs_servers_have_host_lines(path):
    assert tacacs_findings(path.read_text(encoding="utf-8")) == []


def test_tacacs_variant_and_negative_control():
    text = (BASELINES / "DC1-POD01-L1-TACACS2.cfg").read_text(encoding="utf-8")
    assert len(re.findall(r"^tacacs-server host ", text, re.M)) == len(B.TACACS_VARIANT[2])
    assert tacacs_findings(text.replace("tacacs-server host 192.0.2.11 vrf MGMT\n", "", 1))
    assert tacacs_findings(re.sub(r"^ip tacacs vrf .*\n", "", text, flags=re.M))
    empty = (BASELINES / "DC1-POD01-L1.cfg").read_text(encoding="utf-8")
    assert "tacacs" not in empty and VAULT_MARKER in empty
    planted = "tacacs-server host 192.0.2.10 vrf MGMT\naaa authentication"
    assert tacacs_findings(empty.replace("aaa authentication", planted, 1))


def storm_lines(text: str, port: str) -> list[str]:
    block = re.search(rf"^interface {re.escape(port)}\n((?:   .*\n)*)", text, re.M).group(1)
    return re.findall(r"^   storm-control (\S+) level pps (\d+)$", block, re.M)


def test_storm_control_on_every_server_port():
    """Storm control: broadcast, multicast and unknown-unicast storm control on every server port."""
    design = load(ROOT / "tests" / "fixtures" / "config_DC1-POD01-L1.json")["data"]["FabricDesign"]["edges"][0]["node"]
    want = [(t, str(design[f"storm_control_{t.replace('-', '_')}_pps"]["value"]))
            for t in ("broadcast", "multicast", "unknown-unicast")]
    for path in sorted(BASELINES.glob("DC1-POD01-L*.cfg")):
        text = path.read_text(encoding="utf-8")
        ports = re.findall(r"^interface (Ethernet\d+)\n(?:   .*\n)*?   channel-group ", text, re.M)
        assert len(ports) == len(design["leaf_server_ports"]["value"])
        assert all(storm_lines(text, p) == want for p in ports), path.name
        assert "storm-control" not in re.sub(r"^interface Ethernet\d+\n(?:   .*\n)*", "", text, flags=re.M)


def test_storm_control_override_and_negative_control():
    """The per-port multicast override replaces the design level on that port only."""
    fx = load(ROOT / "tests" / "fixtures" / "config_DC1-POD01-L1.json")
    for e in fx["data"]["DcimDevice"]["edges"][0]["node"]["interfaces"]["edges"]:
        if e["node"]["name"]["value"] == "Ethernet1":
            e["node"]["storm_control_multicast_pps"]["value"] = 20000
    out = H.render(fx["transform"], fx["data"])
    assert ("multicast", "20000") in storm_lines(out, "Ethernet1")
    assert ("multicast", "20000") not in storm_lines(out, "Ethernet2")
    base = (BASELINES / "DC1-POD01-L1.cfg").read_text(encoding="utf-8") + "\n"
    assert storm_lines(base.replace("   storm-control multicast level pps", "   storm-control multicast level", 1),
                       "Ethernet1") != storm_lines(base, "Ethernet1")
    for e in fx["data"]["DcimDevice"]["edges"][0]["node"]["interfaces"]["edges"]:
        if e["node"]["name"]["value"] == "Ethernet49/1":
            e["node"]["storm_control_multicast_pps"]["value"] = 20000
    assert not renders(fx["transform"], fx["data"])      # override on a fabric port stops the render


def write_baselines() -> None:
    BASELINES.mkdir(exist_ok=True)
    for f in FIXTURES:
        fx = load(f)
        (BASELINES / f"{device(f)}.cfg").write_text(H.render(fx["transform"], fx["data"]), encoding="utf-8")


# ---------------------------------------------------------------- pod boundary
def stretched_fixture(stretched=True, vlan_offset=0):
    """TEST DATA ONLY: DC1-POD01-S1 with one planted segment in the stretch range, its L2 VNI on the stretch
    scheme."""
    fx = load(ROOT / "tests" / "fixtures" / "config_DC1-POD01-S1.json")
    d = fx["data"]["FabricDesign"]["edges"][0]["node"]
    dc = fx["data"]["DcimDevice"]["edges"][0]["node"]["site"]["node"]["dc_index"]["value"]
    vlan = d["stretch_vlan_first"]["value"] + vlan_offset
    vni = dc * d["l2_vni_dc_stride"]["value"] + d["stretch_vni_offset"]["value"] + vlan
    pod = fx["data"]["DcimDevice"]["edges"][0]["node"]["pod"]["node"]["name"]["value"]
    fx["data"]["FabricSegment"]["edges"] = [{"node": {       # in place of the lab set's own
        "name": {"value": f"TEST-STRETCH-{vlan}"}, "vlan_id": {"value": vlan}, "l2_vni": {"value": vni},
        "stretched": {"value": stretched}, "site": {"node": {"dc_index": {"value": dc}}},
        "stretched_pods": {"edges": [{"node": {"name": {"value": p}}} for p in sorted(B.STRETCHED_PODS | {pod})]}}}]
    return fx, f"{vlan}:{vni}"


def boundary_findings(text: str, rts: list[str]) -> list[str]:
    d = load(ROOT / "tests" / "fixtures" / "config_DC1-POD01-S1.json")["data"]["FabricDesign"]["edges"][0]["node"]
    rcf, lst = d["pod_boundary_evpn_rcf"]["value"], d["pod_stretched_rt_list"]["value"]
    found = []
    got = re.findall(rf"^ip extcommunity-list {re.escape(lst)} permit rt (\S+)$", text, re.M)
    if got != rts:
        found.append(f"stretched RTs {got} != {rts}")
    clause = f"            if ext_community match ext_community_list {lst} {{\n"
    if (clause in text) != bool(rts):
        found.append("stretched clause present without RTs or missing with RTs")
    if not re.search(rf"^         function {re.escape(rcf)}\(\) {{\n"
                     rf"            if evpn\.route_type is EVPN_IP_PREFIX {{\n"
                     rf"               return true;\n            }}\n", text, re.M):
        found.append("no type-5 permit")
    if not re.search(r"^            return false;\n         \}\n         EOF$", text, re.M):
        found.append("no final deny")
    for direction in ("in", "out"):
        if len(re.findall(rf"^      neighbor \S+ rcf {direction} {re.escape(rcf)}\(\)$", text, re.M)) < 1:
            found.append(f"no rcf {direction}")
    return found


def test_pod_boundary_baseline_no_stretched_vlan():
    """The S1 baseline carries the lab set's stretched RT (DC1-POD01 is spanned); with no
    stretched segment the list and its clause are not rendered."""
    text = (BASELINES / "DC1-POD01-S1.cfg").read_text(encoding="utf-8")
    fx = load(ROOT / "tests" / "fixtures" / "config_DC1-POD01-S1.json")
    rts = [f"{s['node']['vlan_id']['value']}:{s['node']['l2_vni']['value']}" for s in fx["data"]["FabricSegment"]["edges"]]
    assert len(rts) == 1 and boundary_findings(text, rts) == []
    fx["data"]["FabricSegment"]["edges"] = []
    empty = H.render(fx["transform"], fx["data"])
    assert boundary_findings(empty, []) == [] and boundary_findings(empty, rts)
    assert syntax_findings(text) == [] and syntax_findings(empty) == []


def test_pod_boundary_rcf_only_on_super_spine_peers():
    fx = load(ROOT / "tests" / "fixtures" / "config_DC1-POD01-S1.json")
    text = H.render(fx["transform"], fx["data"])
    rcf_peers = set(re.findall(r"^      neighbor (\S+) rcf in ", text, re.M))
    peers = {}
    for i in fx["data"]["DcimDevice"]["edges"][0]["node"]["interfaces"]["edges"]:
        for e in ((i["node"].get("connector") or {}).get("node") or {}).get("connected_endpoints", {}).get("edges", []):
            dn = e["node"]["device"]["node"]
            lo = dn["loopback0"]["edges"][0]["node"]["ip_addresses"]["edges"][0]["node"]["address"]["value"]
            peers[lo.split("/")[0]] = dn["role"]["value"]
    assert rcf_peers and rcf_peers == {ip for ip, r in peers.items() if r == "super_spine"}
    assert not rcf_peers & {ip for ip, r in peers.items() if r == "leaf"}


def test_pod_boundary_stretched_vlan_rt_permitted():
    fx, rt = stretched_fixture()
    text = H.render(fx["transform"], fx["data"])
    assert boundary_findings(text, [rt]) == []
    assert syntax_findings(text) == []
    assert boundary_findings(text, [])          # negative control: the empty form is not what renders


def test_pod_boundary_not_stretched_negative_control():
    """A segment flagged not stretched gives no RT; a broken template copy that ignores the flag is caught."""
    fx, rt = stretched_fixture(stretched=False)
    text = H.render(fx["transform"], fx["data"])
    assert boundary_findings(text, []) == [] and rt not in text
    src = (ROOT / "templates" / "pod_spine_config.j2").read_text(encoding="utf-8")
    old = "{% if flag(s.stretched.value) and "
    assert src.count(old) == 1
    broken = H.environment().from_string(src.replace(old, "{% if flag(s.stretched.value) or true and "))
    assert boundary_findings(broken.render(data=fx["data"]), []) != []


def test_pod_boundary_stretched_out_of_range_or_off_scheme_fails():
    d = load(ROOT / "tests" / "fixtures" / "config_DC1-POD01-S1.json")["data"]["FabricDesign"]["edges"][0]["node"]
    fx, _ = stretched_fixture(vlan_offset=d["stretch_vlan_last"]["value"] - d["stretch_vlan_first"]["value"] + 1)
    assert not renders(fx["transform"], fx["data"])
    fx, _ = stretched_fixture()
    fx["data"]["FabricSegment"]["edges"][0]["node"]["l2_vni"]["value"] += 1
    assert not renders(fx["transform"], fx["data"])
    fx, _ = stretched_fixture()
    assert renders(fx["transform"], fx["data"])                  # control: the planted segment itself renders


if __name__ == "__main__":
    if sys.argv[1:] == ["--write-baselines"]:
        write_baselines()


def test_stretched_variant_baseline():
    """The checked-in stretched render: both planted RTs in the permit list, in VLAN order."""
    fx = load(ROOT / "tests" / "fixtures" / "config_DC1-POD01-S1-STRETCHED.json")
    rts = [f"{s['node']['vlan_id']['value']}:{s['node']['l2_vni']['value']}"
           for s in fx["data"]["FabricSegment"]["edges"]]
    text = (BASELINES / "DC1-POD01-S1-STRETCHED.cfg").read_text(encoding="utf-8")
    assert len(rts) == 2 and boundary_findings(text, rts) == []
    base = (BASELINES / "DC1-POD01-S1.cfg").read_text(encoding="utf-8")
    assert boundary_findings(base, rts)               # negative control: the plain S1 render lacks them
