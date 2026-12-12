"""Tests for lab/clab_topology.py: expected output for a valid fixture and a negative control per contract rule."""
from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "lab_topology_input.json"
EXPECTED = ROOT / "tests" / "expected-lab"

_spec = importlib.util.spec_from_file_location("clab_topology", ROOT / "lab" / "clab_topology.py")
clab = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(clab)


def load() -> dict:
    return json.loads(FIXTURE.read_text())


def test_valid_fixture_matches_expected_files(tmp_path: Path) -> None:
    clab.write(load(), tmp_path)
    produced = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file())
    expected = sorted(p.relative_to(EXPECTED).as_posix() for p in EXPECTED.rglob("*") if p.is_file())
    assert produced == expected == ["demolab.clab.yml", "intf-mapping/MODEL-A.json", "intf-mapping/MODEL-B.json"]
    for rel in produced:
        assert (tmp_path / rel).read_text() == (EXPECTED / rel).read_text(), rel


def test_mapping_maps_list_position_to_eth_number() -> None:
    m = clab.mapping(["Ethernet1", "Ethernet2", "Ethernet3/1"])
    assert m["ManagementIntf"] == {"eth0": "Management1"}
    assert m["EthernetIntf"] == {"eth1": "Ethernet1", "eth2": "Ethernet2", "eth3": "Ethernet3/1"}


def test_links_use_model_list_for_ceos_and_name_as_is_for_linux() -> None:
    links = clab.topology(load())["topology"]["links"]
    assert links[0]["endpoints"] == ["N-LEAF1:eth3", "N-SPINE1:eth1"]
    assert links[1]["endpoints"] == ["N-LEAF1:eth1", "N-HOST1:eth1"]


def test_ceos_node_binds_its_models_mapping_file_read_only() -> None:
    nodes = clab.topology(load())["topology"]["nodes"]
    assert nodes["N-SPINE1"]["binds"] == ["intf-mapping/MODEL-B.json:/mnt/flash/EosIntfMapping.json:ro"]
    assert nodes["N-HOST1"]["binds"] == ["configs/N-HOST1.sh:/init.sh:ro"]


def test_output_values_come_only_from_the_input() -> None:
    doc = load()
    doc["lab_name"] = "other"
    doc["kinds"]["arista_ceos"]["image"] = "ceos:1.2.3F"
    topo = clab.topology(doc)
    assert topo["name"] == "other" and topo["topology"]["kinds"]["arista_ceos"]["image"] == "ceos:1.2.3F"


def mutate_unknown_node(d: dict) -> None:
    d["links"][0]["b"]["node"] = "NOPE"


def mutate_unknown_interface(d: dict) -> None:
    d["links"][0]["a"]["interface"] = "Ethernet99"


def mutate_interface_used_twice(d: dict) -> None:
    d["links"][1]["a"]["interface"] = "Ethernet3/1"


def mutate_duplicate_mgmt(d: dict) -> None:
    d["nodes"][1]["mgmt_ipv4"] = d["nodes"][0]["mgmt_ipv4"]


def mutate_outside_subnet(d: dict) -> None:
    d["nodes"][2]["mgmt_ipv4"] = "198.51.100.5"


def mutate_unknown_model(d: dict) -> None:
    d["nodes"][0]["model"] = "NO-SUCH-MODEL"


def mutate_unknown_kind(d: dict) -> None:
    d["nodes"][2]["kind"] = "no-such-kind"


def mutate_gateway_used_by_node(d: dict) -> None:
    d["nodes"][0]["mgmt_ipv4"] = d["mgmt"]["ipv4_gateway"]


def mutate_network_address(d: dict) -> None:
    d["nodes"][0]["mgmt_ipv4"] = "192.0.2.0"


def mutate_broadcast_address(d: dict) -> None:
    d["nodes"][0]["mgmt_ipv4"] = "192.0.2.255"


def mutate_gateway_outside_subnet(d: dict) -> None:
    d["mgmt"]["ipv4_gateway"] = "198.51.100.1"


def mutate_missing_gateway(d: dict) -> None:
    del d["mgmt"]["ipv4_gateway"]


def mutate_missing_network(d: dict) -> None:
    del d["mgmt"]["network"]


def mutate_missing_link_b(d: dict) -> None:
    del d["links"][0]["b"]


def mutate_missing_interfaces(d: dict) -> None:
    del d["models"]["MODEL-A"]["interfaces"]


def mutate_missing_node_name(d: dict) -> None:
    del d["nodes"][1]["name"]


def mutate_missing_node_kind(d: dict) -> None:
    del d["nodes"][1]["kind"]


def mutate_ceos_without_model(d: dict) -> None:
    del d["nodes"][0]["model"]


def mutate_lab_name_escape(d: dict) -> None:
    d["lab_name"] = "../escape"


def mutate_model_name_escape(d: dict) -> None:
    d["models"]["../MODEL-A"] = d["models"].pop("MODEL-A")


def mutate_duplicate_model_interface(d: dict) -> None:
    d["models"]["MODEL-A"]["interfaces"].append("Ethernet1")


def mutate_linux_eth0(d: dict) -> None:
    d["links"][1]["b"]["interface"] = "eth0"


CASES = [
    (mutate_gateway_used_by_node, "management gateway"),
    (mutate_network_address, "not a usable host"),
    (mutate_broadcast_address, "not a usable host"),
    (mutate_gateway_outside_subnet, "mgmt.ipv4_gateway .* outside"),
    (mutate_missing_gateway, "missing mgmt.ipv4_gateway"),
    (mutate_missing_network, "missing mgmt.network"),
    (mutate_missing_link_b, "end 'b' needs node and interface"),
    (mutate_missing_interfaces, "missing interfaces list"),
    (mutate_missing_node_name, "missing name"),
    (mutate_missing_node_kind, "missing kind"),
    (mutate_ceos_without_model, "has no model"),
    (mutate_lab_name_escape, "lab_name"),
    (mutate_model_name_escape, "model name"),
    (mutate_duplicate_model_interface, "duplicate interfaces"),
    (mutate_linux_eth0, "management interface"),
    (mutate_unknown_node, "unknown node 'NOPE'"),
    (mutate_unknown_interface, "unknown interface 'Ethernet99'"),
    (mutate_interface_used_twice, "already used"),
    (mutate_duplicate_mgmt, "duplicate management address"),
    (mutate_outside_subnet, "outside mgmt.ipv4_subnet"),
    (mutate_unknown_model, "not in models"),
    (mutate_unknown_kind, "not in kinds"),
]


@pytest.mark.parametrize("mutate,message", CASES, ids=[c[0].__name__ for c in CASES])
def test_contract_failure_rules_fail_with_message_and_write_nothing(mutate, message, tmp_path: Path) -> None:
    doc = copy.deepcopy(load())
    assert clab.validate(doc) == []                      # the unmodified fixture is valid
    mutate(doc)
    with pytest.raises(clab.TopologyInputError, match=message):
        clab.write(doc, tmp_path)
    assert list(tmp_path.iterdir()) == []                # no partial output
    assert clab.main([str(_dump(doc, tmp_path / "in"))  , str(tmp_path / "o")]) == 1     # message, not a traceback


def _dump(doc: dict, base: Path) -> Path:
    base.mkdir(exist_ok=True)
    f = base / "in.json"
    f.write_text(json.dumps(doc))
    return f


def test_gateway_is_written_to_the_topology() -> None:
    assert clab.topology(load())["mgmt"]["ipv4-gw"] == "192.0.2.1"


def test_failure_during_move_leaves_out_dir_unchanged(tmp_path: Path, monkeypatch) -> None:
    calls = {"n": 0}
    real = clab.shutil.move

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        return real(src, dst)

    out = tmp_path / "o"
    out.mkdir()
    (out / "keep.txt").write_text("x")
    monkeypatch.setattr(clab.shutil, "move", flaky)
    with pytest.raises(OSError):
        clab.write(load(), out)
    assert [p.name for p in out.iterdir()] == ["keep.txt"]


def test_cli_writes_files_and_returns_1_on_invalid_input(tmp_path: Path) -> None:
    out = tmp_path / "ok"
    out.mkdir()
    assert clab.main([str(FIXTURE), str(out)]) == 0
    assert (out / "demolab.clab.yml").exists()
    bad = copy.deepcopy(load())
    mutate_unknown_node(bad)
    bad_file = tmp_path / "bad.json"
    bad_file.write_text(json.dumps(bad))
    out2 = tmp_path / "bad"
    out2.mkdir()
    assert clab.main([str(bad_file), str(out2)]) == 1
    assert list(out2.iterdir()) == []
