"""scripts/lab_design.py: the lab design file holds every FabricDesign attribute, so every key a lab tool reads."""
import importlib.util
import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("lab_design", ROOT / "scripts/lab_design.py")
ld = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ld)


def test_schema_attributes_cover_every_key_the_lab_tools_read():
    names = set(ld.schema_attributes(ROOT / "schemas/design.yml"))
    fo = yaml.safe_load((ROOT / "lab/fullab/failover_lab.yml").read_text())
    need = set(fo["limit_keys"].values()) | {"access_lacp_rate", "vxlan_encap_overhead", "failover_max_loss_ms"}
    from monitoring.design import SHAPES
    from scripts.ci_day2_plan import DESIGN_KEYS
    need |= set(SHAPES) | set(DESIGN_KEYS)
    assert need <= names, sorted(need - names)


class _Attr:
    def __init__(self, v):
        self.value = v


class _Node:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, _Attr(v))


def test_design_dict_takes_every_attribute(tmp_path):
    d = ld.design_dict(["b", "a", "name"], _Node(a=1, b={"x": 2}, name="global"))
    assert d == {"a": 1, "b": {"x": 2}, "name": "global"} and list(d) == ["a", "b", "name"]
    out = tmp_path / "design.json"
    ld.write(d, out)
    assert json.loads(out.read_text()) == d


def test_missing_attribute_fails():  # negative control
    import pytest
    with pytest.raises(ld.LabDesignError, match="c"):
        ld.design_dict(["a", "c"], _Node(a=1))


class _Schema:
    attribute_names = ["a", "b", "name"]


class _Client:
    class schema:  # noqa: N801 - mimics client.schema.get
        @staticmethod
        def get(kind, branch, refresh):
            assert kind == "FabricDesign" and branch == "main" and refresh
            return _Schema()

    @staticmethod
    def get(kind, name__value, branch):
        assert (kind, name__value, branch) == ("FabricDesign", "global", "main")
        return _Node(a=1, b=None, name="global")


def test_main_writes_the_file_and_warns_on_unset_values(tmp_path, monkeypatch, capsys):
    from monitoring import targets
    monkeypatch.setattr(targets, "sdk_client", lambda address, token_env: _Client())
    out = tmp_path / "design.json"
    rc = ld.main(["--address", "http://x", "--token-env", "T", "--branch", "main", "--design", "global", "--out", str(out)])
    assert rc == 0 and json.loads(out.read_text()) == {"a": 1, "b": None, "name": "global"}
    assert "WARNING: 1 attribute(s) not set in Infrahub: ['b']" in capsys.readouterr().err
